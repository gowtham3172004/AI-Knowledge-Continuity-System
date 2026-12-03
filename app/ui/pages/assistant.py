"""AI knowledge assistant: a real conversation — memory, guided suggestions, streaming, citations, feedback."""
from __future__ import annotations

import time

from nicegui import background_tasks, ui

from app.rag.citations import normalize_citations
from app.retrieval.hybrid import RetrievalFilters
from app.services.qa import QAService
from app.ui.state import acall, call, current_principal, fmt_dt, svc
from app.ui.theme import empty_state, frame, ktype_chip, page_title

EVIDENCE_HELP = {"partial": "Only part of your question is covered by the documents. The answer says what is and isn't covered."}


async def open_source(chunk_id: str) -> None:
    p = current_principal()
    data = await call(QAService.of(svc()).inspect_chunk, p, chunk_id, 1)
    if not data:
        return
    doc = data["document"]
    with ui.dialog() as dialog, ui.card().classes("w-[760px] max-w-full"):
        with ui.row().classes("items-center justify-between w-full"):
            with ui.column().classes("gap-0"):
                ui.label(doc["name"]).classes("text-lg font-semibold")
                ui.label(f"Version {doc['version']} · uploaded {fmt_dt(doc['uploaded_at'])}"
                         + (f" · page {data['chunk']['page']}" if data["chunk"]["page"] else "")
                         + (f" · section “{data['chunk']['section']}”" if data["chunk"]["section"] else "")).classes(
                    "text-xs text-slate-500")
            ktype_chip(doc["knowledge_type"])
        if doc["injection_flags"]:
            ui.label("⚠ This document contains instruction-like text. It is only ever treated as data.").classes(
                "text-xs text-amber-600")
        with ui.scroll_area().classes("h-96 w-full"):
            for pas in data["passages"]:
                cls = "bg-yellow-100 dark:bg-yellow-900/40 rounded p-2" if pas["is_target"] else "p-2 opacity-70"
                with ui.element("div").classes(cls + " mb-2"):
                    ui.label(pas["text"]).classes("whitespace-pre-wrap text-sm")
        ui.button("Close", on_click=dialog.close).props("flat no-caps")
    dialog.open()


def render_citations(citations: list[dict]) -> None:
    if not citations:
        return
    with ui.row().classes("gap-1 mt-2 items-center"):
        ui.label("Sources:").classes("text-xs text-slate-500")
        for c in citations:
            chip = ui.chip(f"{c['label']} · {c['document_name']}", icon="article", color="indigo-1",
                           text_color="indigo-9").props("dense clickable").classes("aikcs-cite text-xs")
            chip.on("click", lambda _, cid=c["chunk_id"]: open_source(cid))
            chip.tooltip((c.get("section") or "") + " — click to inspect the passage in context")


def render_evidence(meta: dict) -> None:
    sig = meta.get("signals") or {}
    with ui.expansion("How this answer was built", icon="fact_check").classes("w-full text-xs mt-1").props(
            "dense expand-icon-toggle"):
        rows = [
            ("Question type", meta.get("query_class")),
            ("Search query", meta.get("standalone_query")),
            ("Evidence", sig.get("evidence_level")),
            ("Passages retrieved", sig.get("retrieved_chunks")),
            ("Distinct documents", sig.get("distinct_documents")),
            ("Best query-term coverage", sig.get("best_term_coverage")),
            ("Best semantic similarity", sig.get("best_dense_similarity")),
            ("Citation coverage (sentences with a valid citation)", sig.get("citation_coverage")),
            ("Citation support (cited text overlaps its source)", sig.get("citation_support_rate")),
        ]
        for k, v in rows:
            if v is not None:
                with ui.row().classes("gap-2 text-xs"):
                    ui.label(k + ":").classes("text-slate-500")
                    ui.label(str(v))
        llm = meta.get("llm") or {}
        if llm.get("model"):
            ui.label(f"Model: {llm.get('provider')} / {llm['model']}"
                     + (f" · {llm['prompt_tokens']}+{llm['completion_tokens']} tokens" if llm.get("prompt_tokens") else "")
                     ).classes("text-xs text-slate-500")
        ui.label("Pipeline: " + " → ".join(f"{t['node']} ({t['ms']:.0f} ms)" for t in meta.get("trace", []))).classes(
            "text-xs text-slate-400")


def render_feedback(message_id: str, existing: dict | None, on_feedback) -> None:
    """Thumbs up/down. A thumbs-down also shows up on the knowledge-gap dashboard for the team."""
    row = ui.row().classes("items-center gap-1 mt-1")

    async def rate(rating: str, comment: str = "") -> None:
        if await on_feedback(message_id, rating, comment):
            row.clear()
            with row:
                ui.label("Thanks — noted for your team." if rating == "down" else "Thanks for the feedback!").classes(
                    "text-xs text-slate-500")

    def ask_comment() -> None:
        with ui.dialog() as dlg, ui.card().classes("w-[420px] max-w-full"):
            ui.label("What was wrong?").classes("font-semibold")
            ui.label("Optional — it helps your team fix the underlying knowledge.").classes("text-xs text-slate-500")
            box = ui.textarea(placeholder="e.g. outdated, wrong document, missing detail").props("outlined autogrow").classes("w-full")

            async def send() -> None:
                dlg.close()
                await rate("down", box.value or "")
            with ui.row().classes("justify-end w-full"):
                ui.button("Cancel", on_click=dlg.close).props("flat no-caps")
                ui.button("Send", on_click=send).props("unelevated no-caps color=primary")
        dlg.open()

    with row:
        if existing:
            ui.label("You marked this " + ("helpful" if existing.get("rating") == "up" else "unhelpful")).classes(
                "text-xs text-slate-400")
        else:
            ui.label("Was this helpful?").classes("text-xs text-slate-400")
            ui.button(icon="thumb_up_off_alt", on_click=lambda: rate("up")).props("flat round dense size=sm color=grey").tooltip("Helpful")
            ui.button(icon="thumb_down_off_alt", on_click=ask_comment).props("flat round dense size=sm color=grey").tooltip("Not helpful")


async def fill_suggestions(slot, principal, message_id: str, meta: dict, on_suggest) -> None:
    """Show next-question chips under an answer (loaded from the message if already computed, else asked of the service)."""
    items = meta.get("suggestions") or await acall(QAService.of(svc()).suggest(principal, message_id))
    if not items or getattr(slot, "is_deleted", False):
        return
    label = "You could ask next:" if meta.get("signals") else "Ideas to explore:"
    with slot:
        ui.label(label).classes("text-xs text-slate-500")
        for text in items:
            chip = ui.chip(text, icon="subdirectory_arrow_right", color="indigo-1", text_color="indigo-9").props(
                "clickable dense").classes("text-xs")
            chip.on("click", lambda _, t=text: on_suggest(t))


def render_message(container, role: str, content: str, meta: dict | None = None, *, message_id: str | None = None,
                   on_feedback=None, with_suggestions: bool = False):
    """Render one chat bubble. Returns (markdown element, empty suggestions slot) for assistant messages.

    The slot is filled afterwards by ``fill_suggestions`` — suggestions are computed after the answer is already visible."""
    meta = meta or {}
    with container:
        if role == "user":
            with ui.row().classes("w-full justify-end"):
                ui.label(content).classes("aikcs-bubble-user px-4 py-2 max-w-[80%] whitespace-pre-wrap")
            return None
        chips = None
        with ui.row().classes("w-full no-wrap items-start gap-2"):
            ui.avatar("psychology", color="primary", text_color="white", size="sm")
            with ui.column().classes("aikcs-bubble-ai bg-slate-100 dark:bg-slate-800 px-4 py-3 max-w-[85%] gap-1"):
                md = ui.markdown(normalize_citations(content or ""))
                if meta.get("evidence_level") == "partial":
                    with ui.row().classes("items-center gap-1 text-xs text-amber-700 dark:text-amber-300"):
                        ui.icon("rule", size="xs")
                        ui.label("Partial evidence — " + EVIDENCE_HELP["partial"])
                if meta.get("gap_detected"):
                    with ui.row().classes("items-center gap-1 p-2 rounded bg-amber-50 dark:bg-amber-950 text-amber-800 "
                                          "dark:text-amber-200 text-xs"):
                        ui.icon("troubleshoot", size="xs")
                        ui.label("Knowledge gap recorded — your team can see this unanswered question.")
                for w in meta.get("warnings", []):
                    ui.label("⚠ " + w).classes("text-xs text-amber-600")
                render_citations(meta.get("citations", []))
                if meta.get("signals"):
                    render_evidence(meta)
                    if message_id and on_feedback and not meta.get("gap_detected"):
                        render_feedback(message_id, meta.get("feedback"), on_feedback)
                if with_suggestions and meta.get("act") != "clarify":
                    chips = ui.row().classes("gap-1 mt-2 items-center")   # filled lazily
        return md, chips


def register() -> None:
    @ui.page("/assistant")
    async def assistant() -> None:
        p = current_principal()
        if p is None:
            ui.navigate.to("/login")
            return
        qa = QAService.of(svc())
        state: dict = {"conversation_id": None, "busy": False, "chips": None}
        with frame("Assistant", "assistant", p):
            page_title("Knowledge assistant", "Ask in plain language and follow up naturally — I remember the conversation.")
            with ui.row().classes("w-full no-wrap gap-4 items-stretch"):
                with ui.column().classes("w-64 shrink-0 gap-2 hidden md:flex"):
                    ui.button("New conversation", icon="add", on_click=lambda: new_chat()).props(
                        "unelevated no-caps color=primary").classes("w-full").mark("new-chat")
                    conv_list = ui.column().classes("w-full gap-1")
                with ui.column().classes("flex-1 min-w-0 gap-2"):
                    chat = ui.scroll_area().classes("w-full h-[58vh] border rounded-lg p-3 border-slate-200 dark:border-slate-700")
                    with chat:
                        messages = ui.column().classes("w-full gap-3")
                    with ui.expansion("Search filters", icon="filter_alt").classes("w-full text-sm").props("dense"):
                        types = ui.select(["decision", "tacit", "explicit"], multiple=True, label="Knowledge types",
                                          value=[]).props("outlined dense use-chips").classes("w-72")
                        ui.label("Leave empty to search everything.").classes("text-xs text-slate-400")
                    with ui.row().classes("w-full no-wrap items-end gap-2"):
                        box = ui.textarea(placeholder="Ask about decisions, lessons learned, processes… or just say hi").props(
                            "outlined autogrow dense input-style='max-height:140px'").classes("flex-1").mark("chat-input")
                        send = ui.button(icon="send").props("unelevated round color=primary").mark("chat-send")

            async def give_feedback(message_id: str, rating: str, comment: str) -> bool:
                def run() -> bool:
                    qa.feedback(p, message_id, rating, comment)
                    return True
                return bool(await call(run))  # False (with a toast) if it failed

            def clear_chips() -> None:
                if state["chips"] is not None:
                    state["chips"].delete()
                    state["chips"] = None

            async def refresh_list() -> None:
                items = await call(qa.list_conversations, p) or []
                conv_list.clear()
                with conv_list:
                    if not items:
                        ui.label("No conversations yet").classes("text-xs text-slate-400")
                    for c in items:
                        with ui.row().classes("w-full no-wrap items-center group"):
                            ui.button(c["title"][:34], on_click=lambda _, cid=c["id"]: load(cid)).props(
                                "flat no-caps dense align=left").classes("flex-1 text-left truncate")
                            ui.button(icon="delete_outline", on_click=lambda _, cid=c["id"]: remove(cid)).props(
                                "flat round dense size=sm color=grey")

            async def load(cid: str) -> None:
                msgs = await call(qa.get_messages, p, cid)
                if msgs is None:
                    return
                state["conversation_id"] = cid
                state["chips"] = None
                messages.clear()
                last_assistant = max((i for i, m in enumerate(msgs) if m["role"] == "assistant"), default=-1)
                for i, m in enumerate(msgs):
                    out = render_message(messages, m["role"], m["content"], m["meta"] if m["role"] == "assistant" else None,
                                         message_id=m["id"], on_feedback=give_feedback, with_suggestions=(i == last_assistant))
                    if out and out[1] is not None:
                        state["chips"] = out[1]
                        background_tasks.create(fill_suggestions(out[1], p, m["id"], m["meta"], ask))
                chat.scroll_to(percent=1.0)

            async def remove(cid: str) -> None:
                await call(qa.delete_conversation, p, cid)
                if state["conversation_id"] == cid:
                    await new_chat()
                await refresh_list()

            async def new_chat() -> None:
                state["conversation_id"], state["chips"] = None, None
                messages.clear()
                info = await call(qa.starters, p) or {"starters": [], "inventory": {"documents": 0}}
                inv = info["inventory"]
                with messages:
                    if not inv.get("documents"):
                        empty_state("cloud_upload", "Your knowledge base is empty",
                                    "Upload documents (or ask me what I can do) and I'll start answering questions about decisions, "
                                    "lessons learned and how things work.", ("Upload documents", lambda: ui.navigate.to("/documents")))
                        return
                    empty_state("psychology", "What would you like to know?",
                                f"I can draw on {inv['documents']} documents, {inv['decisions']} recorded decisions and "
                                f"{inv['tacit']} lessons & tips. Pick a starting point or ask your own question.")
                    with ui.row().classes("justify-center gap-2 flex-wrap"):
                        for s in info["starters"]:
                            ui.chip(s, color="indigo-1", text_color="indigo-9").props("clickable dense").on(
                                "click", lambda _, q=s: ask(q))

            async def ask(question: str | None = None) -> None:
                q = (question or box.value or "").strip()
                if not q or state["busy"]:
                    return
                state["busy"] = True
                send.props("loading")
                box.value = ""
                clear_chips()
                if state["conversation_id"] is None:
                    messages.clear()
                render_message(messages, "user", q)
                with messages:
                    with ui.row().classes("w-full no-wrap items-start gap-2") as live:
                        ui.avatar("psychology", color="primary", text_color="white", size="sm")
                        with ui.column().classes("aikcs-bubble-ai bg-slate-100 dark:bg-slate-800 px-4 py-3 max-w-[85%]"):
                            status = ui.row().classes("items-center gap-2 text-slate-500")
                            with status:
                                ui.spinner(size="sm")
                                status_label = ui.label("Thinking…").classes("text-sm")
                            live_md = ui.markdown("")
                chat.scroll_to(percent=1.0)
                buf: list[str] = []
                last = [0.0]

                async def on_token(t: str) -> None:
                    buf.append(t)
                    status.set_visibility(False)
                    if time.monotonic() - last[0] > 0.08:  # throttle UI updates
                        live_md.content = normalize_citations("".join(buf))
                        chat.scroll_to(percent=1.0)
                        last[0] = time.monotonic()

                async def on_status(text: str) -> None:
                    status_label.text = text

                filters = RetrievalFilters(knowledge_types=list(types.value) or None)
                ans = await acall(qa.ask(p, q, conversation_id=state["conversation_id"], filters=filters, on_token=on_token,
                                         on_status=on_status))
                messages.remove(live)
                if ans is not None:
                    state["conversation_id"] = ans.conversation_id
                    out = render_message(messages, "assistant", ans.answer, ans.as_meta(), message_id=ans.message_id,
                                         on_feedback=give_feedback, with_suggestions=True)
                    if out and out[1] is not None:
                        state["chips"] = out[1]
                        background_tasks.create(fill_suggestions(out[1], p, ans.message_id, ans.as_meta(), ask))
                chat.scroll_to(percent=1.0)
                send.props(remove="loading")
                state["busy"] = False  # ready for the next message *before* the slower list refresh below
                if ans is not None:
                    await refresh_list()

            send.on_click(lambda: ask())
            box.on("keydown.enter.prevent", lambda e: ask() if not e.args.get("shiftKey") else None)
            await new_chat()
            await refresh_list()
