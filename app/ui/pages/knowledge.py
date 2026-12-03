"""Knowledge explorer (tacit insights, entity map, contributions), decision history and gap dashboard."""
from __future__ import annotations

import re

from nicegui import ui

from app.security.rbac import Perm, has_permission
from app.services.gaps import GapService
from app.services.knowledge import KnowledgeService
from app.ui.state import acall, call, current_principal, fmt_dt, svc
from app.ui.theme import card, empty_state, frame, page_title, severity_badge, stat_card

KINDS = ["lesson", "mistake", "best_practice", "troubleshooting", "operational", "experience"]
ORIGIN_HELP = {"extracted": "Verbatim from the source document", "ai_supported": "AI wording, evidence quote verified in source",
               "ai_interpretation": "AI interpretation — no verifiable quote", "contributed": "Contributed by a team member"}
ORIGIN_COLOR = {"extracted": "positive", "ai_supported": "info", "ai_interpretation": "warning", "contributed": "indigo"}
GAP_ICONS = {"unanswered_question": "help_outline", "missing_information": "report_problem", "conflicting_information": "compare_arrows",
             "outdated_document": "update", "missing_decision_context": "account_tree", "knowledge_dependency": "person_alert",
             "unverified_assumption": "rule", "answer_feedback": "thumb_down"}


def _mermaid_id(s: str) -> str:
    return "n" + re.sub(r"\W", "_", s)[:40]


def register() -> None:
    @ui.page("/knowledge")
    async def knowledge() -> None:
        p = current_principal()
        if p is None:
            ui.navigate.to("/login")
            return
        ks = KnowledgeService(svc())
        can_review = has_permission(p.role, Perm.MANAGE_CONTENT)
        with frame("Knowledge", "knowledge", p):
            page_title("Knowledge explorer", "Tacit knowledge, relationships between things, and team contributions.")
            with ui.tabs().classes("w-full") as tabs:
                t1, t2, t3 = ui.tab("Tacit insights"), ui.tab("Entity map"), ui.tab("Contributions")
            with ui.tab_panels(tabs, value=t1).classes("w-full bg-transparent"):
                # ---------------------------------------------------------------- tacit
                with ui.tab_panel(t1):
                    with ui.row().classes("items-center gap-2"):
                        search = ui.input(placeholder="Search insights…").props("outlined dense clearable").classes("w-64")
                        kind = ui.select({"": "All kinds", **{k: k.replace("_", " ").title() for k in KINDS}}, value="").props("outlined dense").classes("w-48")
                        origin = ui.select({"": "All origins", **{k: k.replace("_", " ") for k in ORIGIN_HELP}}, value="").props("outlined dense").classes("w-52")
                    legend = ui.row().classes("gap-3 text-xs text-slate-500")
                    with legend:
                        for k, v in ORIGIN_HELP.items():
                            ui.badge(k.replace("_", " "), color=ORIGIN_COLOR[k]).props("outline")
                            ui.label(v)
                    box = ui.column().classes("w-full gap-2")

                    async def load() -> None:
                        items = await call(ks.list_tacit, p, kind=kind.value or None, origin=origin.value or None, search=search.value or None) or []
                        box.clear()
                        with box:
                            if not items:
                                empty_state("lightbulb", "No tacit knowledge found", "Upload retrospectives, exit interviews or lessons-learned documents.")
                            for it in items[:150]:
                                with ui.card().classes("aikcs-card w-full p-3").props("flat bordered"):
                                    with ui.row().classes("items-center gap-2 w-full"):
                                        ui.badge(it["kind"].replace("_", " "), color="teal")
                                        ui.badge(it["origin"].replace("_", " "), color=ORIGIN_COLOR.get(it["origin"], "grey")).tooltip(ORIGIN_HELP.get(it["origin"], ""))
                                        if it["verified"]:
                                            ui.badge("verified", color="positive").props("outline")
                                        ui.space()
                                        ui.label(it["document"] or "").classes("text-xs text-slate-400")
                                        if can_review and not it["verified"]:
                                            ui.button(icon="verified", on_click=lambda _, i=it["id"]: verify(i)).props("flat round dense size=sm").tooltip("Mark as verified")
                                    ui.label(it["statement"]).classes("text-sm")
                                    if it["evidence_quote"] and it["evidence_quote"] != it["statement"]:
                                        ui.label("“" + it["evidence_quote"] + "”").classes("text-xs italic text-slate-500")

                    async def verify(i: str) -> None:
                        await call(ks.verify_item, p, i)
                        await load()
                    for el in (search, kind, origin):
                        el.on_value_change(lambda _: load())
                    await load()
                # ---------------------------------------------------------------- graph
                with ui.tab_panel(t2):
                    g = await call(ks.entity_graph, p) or {"nodes": [], "edges": []}
                    if not g["nodes"]:
                        empty_state("hub", "No entities yet", "Entities (technologies, people, projects) are extracted from your documents.")
                    else:
                        nodes = sorted(g["nodes"], key=lambda n: -n["mentions"])[:40]
                        keep = {n["id"] for n in nodes}
                        names = {n["id"]: n["name"] for n in nodes}
                        lines = ["graph LR"]
                        for n in nodes:
                            lines.append(f'  {_mermaid_id(n["id"])}["{n["name"].replace(chr(34), "")}"]')
                        for e in g["edges"]:
                            if e["source"] in keep and e["target"] in keep:
                                lines.append(f'  {_mermaid_id(e["source"])} -->|{e["relation"].replace("_", " ")}| {_mermaid_id(e["target"])}')
                        if len(lines) > len(nodes) + 1:
                            ui.label("Relationships come only from explicit statements such as “X instead of Y” or “migrated from X to Y”.").classes("text-xs text-slate-500")
                            ui.mermaid("\n".join(lines)).classes("w-full")
                        rows = [{"name": n["name"], "type": n["type"], "mentions": n["mentions"]} for n in sorted(g["nodes"], key=lambda n: -n["mentions"])]
                        ui.table(columns=[{"name": k, "label": k.title(), "field": k, "align": "left", "sortable": True} for k in ("name", "type", "mentions")],
                                 rows=rows, row_key="name", pagination={"rowsPerPage": 10}).classes("w-full").props("flat dense")
                        _ = names
                # ------------------------------------------------------------ contributions
                with ui.tab_panel(t3):
                    if has_permission(p.role, Perm.CONTRIBUTE):
                        with card("Share knowledge", subtitle="Submit a lesson, pitfall or procedure. A reviewer approves it before it becomes searchable."):
                            ctitle = ui.input("Title").props("outlined dense").classes("w-full").mark("contrib-title")
                            ckind = ui.select({k: k.replace("_", " ").title() for k in KINDS}, value="lesson", label="Kind").props("outlined dense").classes("w-56")
                            cbody = ui.textarea("What should the next person know?").props("outlined autogrow").classes("w-full").mark("contrib-body")

                            async def submit() -> None:
                                r = await call(ks.submit_contribution, p, title=ctitle.value or "", content=cbody.value or "", kind=ckind.value)
                                if r:
                                    ui.notify("Submitted for review", type="positive")
                                    ctitle.value = cbody.value = ""
                                    await load_c()
                            ui.button("Submit", icon="send", on_click=submit).props("unelevated no-caps color=primary").mark("contrib-submit")
                    cbox = ui.column().classes("w-full gap-2")

                    async def load_c() -> None:
                        rows = await call(ks.list_contributions, p) or []
                        cbox.clear()
                        with cbox:
                            if not rows:
                                empty_state("volunteer_activism", "No contributions yet")
                            for c in rows:
                                with ui.card().classes("aikcs-card w-full p-3").props("flat bordered"):
                                    with ui.row().classes("items-center gap-2 w-full"):
                                        ui.label(c.title).classes("font-semibold")
                                        ui.badge(c.status, color={"pending": "warning", "approved": "positive", "rejected": "negative"}[c.status])
                                        ui.badge(c.kind.replace("_", " "), color="teal")
                                        ui.space()
                                        ui.label(fmt_dt(c.created_at)).classes("text-xs text-slate-400")
                                    ui.label(c.content).classes("text-sm whitespace-pre-wrap")
                                    if c.review_note:
                                        ui.label("Reviewer: " + c.review_note).classes("text-xs italic text-slate-500")
                                    if can_review and c.status == "pending":
                                        with ui.row().classes("gap-2"):
                                            ui.button("Approve", icon="check", on_click=lambda _, i=c.id: review(i, True)).props("unelevated dense no-caps color=positive")
                                            ui.button("Reject", icon="close", on_click=lambda _, i=c.id: review(i, False)).props("outline dense no-caps color=negative")

                    async def review(cid: str, approve: bool) -> None:
                        await acall(ks.review_contribution(p, cid, approve=approve))
                        ui.notify("Approved and indexed" if approve else "Rejected", type="positive")
                        await load_c()
                    await load_c()

    @ui.page("/decisions")
    async def decisions() -> None:
        p = current_principal()
        if p is None:
            ui.navigate.to("/login")
            return
        ks = KnowledgeService(svc())
        with frame("Decisions", "decisions", p):
            page_title("Decision history", "Why things are the way they are: context, alternatives, reasons and trade-offs.",
                       actions=(lambda: ui.button("Record decision", icon="add", on_click=lambda: add_dialog()).props("unelevated no-caps color=primary"))
                       if has_permission(p.role, Perm.CONTRIBUTE) else None)
            with ui.row().classes("w-full gap-2 items-center"):
                search = ui.input(placeholder="Search decisions…").props("outlined dense clearable").classes("w-72").mark("decision-search")
                ui.button("Ask the assistant instead", icon="psychology", on_click=lambda: ui.navigate.to("/assistant")).props("flat no-caps dense")
            box = ui.column().classes("w-full gap-3")

            async def load() -> None:
                rows = await call(ks.list_decisions, p, search=search.value or None) or []
                box.clear()
                with box:
                    if not rows:
                        empty_state("account_tree", "No decisions found", "Upload ADRs, design docs or meeting notes — or record one manually.")
                    for d in rows:
                        with ui.expansion().classes("w-full aikcs-card border rounded-lg") as ex:
                            with ex.add_slot("header"):
                                with ui.row().classes("items-center gap-2 w-full no-wrap"):
                                    ui.icon("account_tree", color="primary")
                                    with ui.column().classes("gap-0 flex-1 min-w-0"):
                                        ui.label((d["ref"] + " · " if d["ref"] else "") + d["title"]).classes("font-semibold")
                                        ui.label(f"{d['author'] or 'unknown author'} · {fmt_dt(d['date']) if d['date'] else 'undated'}"
                                                 + (f" · from {d['document']}" if d["document"] else "")).classes("text-xs text-slate-500")
                                    ui.badge(d["origin"], color="positive" if d["origin"] == "extracted" else "indigo").props("outline")
                                    if d["missing_fields"]:
                                        ui.badge(f"{len(d['missing_fields'])} missing", color="warning").tooltip("Not found in the source: " + ", ".join(d["missing_fields"]))
                            with ui.column().classes("p-3 gap-2"):
                                for label, key in [("Context", "context"), ("Problem", "problem"), ("Decision", "selected_solution"),
                                                   ("Reasons", "reasons"), ("Consequences", "consequences")]:
                                    if d[key]:
                                        ui.label(label).classes("text-xs uppercase tracking-wide text-slate-500")
                                        ui.label(d[key]).classes("text-sm whitespace-pre-wrap")
                                for label, key in [("Alternatives considered", "alternatives"), ("Trade-offs", "tradeoffs")]:
                                    if d[key]:
                                        ui.label(label).classes("text-xs uppercase tracking-wide text-slate-500")
                                        for x in d[key]:
                                            ui.label("• " + x).classes("text-sm")
                                if d["missing_fields"]:
                                    ui.label("Not documented: " + ", ".join(d["missing_fields"])).classes("text-xs text-amber-600")

            def add_dialog() -> None:
                with ui.dialog() as dlg, ui.card().classes("w-[640px] max-w-full gap-2"):
                    ui.label("Record a decision").classes("text-lg font-semibold")
                    title = ui.input("Title").props("outlined dense").classes("w-full")
                    ctx = ui.textarea("Context").props("outlined autogrow dense").classes("w-full")
                    alts = ui.textarea("Alternatives considered (one per line)").props("outlined autogrow dense").classes("w-full")
                    sel = ui.textarea("Selected solution").props("outlined autogrow dense").classes("w-full")
                    why = ui.textarea("Reasons").props("outlined autogrow dense").classes("w-full")
                    trade = ui.textarea("Trade-offs (one per line)").props("outlined autogrow dense").classes("w-full")
                    cons = ui.textarea("Consequences").props("outlined autogrow dense").classes("w-full")

                    async def save() -> None:
                        lines = lambda v: [x.strip() for x in (v or "").splitlines() if x.strip()]  # noqa: E731
                        r = await call(ks.create_decision, p, title=title.value or "", context=ctx.value or "", alternatives=lines(alts.value),
                                       selected_solution=sel.value or "", reasons=why.value or "", tradeoffs=lines(trade.value), consequences=cons.value or "")
                        if r:
                            ui.notify("Decision recorded", type="positive")
                            dlg.close()
                            await load()
                    with ui.row().classes("justify-end w-full"):
                        ui.button("Cancel", on_click=dlg.close).props("flat no-caps")
                        ui.button("Save", on_click=save).props("unelevated no-caps color=primary")
                dlg.open()
            search.on_value_change(lambda _: load())
            await load()

    @ui.page("/gaps")
    async def gaps_page() -> None:
        p = current_principal()
        if p is None:
            ui.navigate.to("/login")
            return
        s = svc()
        gs = GapService(s)
        can_manage = has_permission(p.role, Perm.MANAGE_CONTENT)
        with frame("Knowledge gaps", "gaps", p):
            async def refresh_all() -> None:
                r = await acall(gs.refresh(p.org_id))
                if r is not None:
                    ui.notify(f"Re-scanned: {r['created']} new, {r['auto_resolved']} auto-resolved", type="positive")
                await load()

            async def contradictions() -> None:
                ui.notify("Analyzing document pairs with the LLM…")
                r = await acall(ks.detect_contradictions(p))
                if r is not None:
                    ui.notify(f"Judged {r['pairs_judged']} pairs · {r['contradictions_found']} new contradiction(s)", type="positive")
                    await load()
            ks = KnowledgeService(s)

            def actions() -> None:
                if can_manage:
                    ui.button("Re-scan", icon="refresh", on_click=refresh_all).props("outline no-caps").mark("gaps-rescan")
                    ui.button("Detect contradictions (AI)", icon="compare_arrows", on_click=contradictions).props("outline no-caps")
            page_title("Knowledge gaps", "What your organization does not know, or no longer knows reliably. Every finding shows its evidence.", actions=actions)
            stats_row = ui.row().classes("w-full gap-3")
            with ui.row().classes("items-center gap-2"):
                kind = ui.select({"": "All types", **{k: k.replace("_", " ").title() for k in GAP_ICONS}}, value="").props("outlined dense").classes("w-60")
                status = ui.select({"open": "Open", "resolved": "Resolved", "dismissed": "Dismissed", "": "All"}, value="open").props("outlined dense").classes("w-36")
            box = ui.column().classes("w-full gap-2")

            async def load() -> None:
                st = await call(gs.stats, p) or {"open": 0, "resolved": 0, "by_severity": {}}
                stats_row.clear()
                with stats_row:
                    stat_card("Open", st["open"], "troubleshoot", color="warning")
                    stat_card("High severity", st["by_severity"].get("high", 0), "priority_high", color="negative")
                    stat_card("Resolved", st["resolved"], "task_alt", color="positive")
                rows = await call(gs.list, p, status=status.value or None, kind=kind.value or None) or []
                box.clear()
                with box:
                    if not rows:
                        empty_state("verified", "Nothing here", "No gaps match this filter.")
                    for g in rows:
                        with ui.card().classes("aikcs-card w-full p-3").props("flat bordered"):
                            with ui.row().classes("items-start gap-3 no-wrap w-full"):
                                ui.icon(GAP_ICONS.get(g.kind, "help_outline"), color="warning").classes("text-2xl mt-1")
                                with ui.column().classes("gap-1 flex-1 min-w-0"):
                                    with ui.row().classes("items-center gap-2"):
                                        ui.label(g.title).classes("font-semibold")
                                        severity_badge(g.severity)
                                        ui.badge(g.kind.replace("_", " "), color="grey").props("outline")
                                        if g.occurrences > 1:
                                            ui.badge(f"asked {g.occurrences}×", color="indigo")
                                        if g.detected_by == "llm":
                                            ui.badge("AI-detected", color="info").props("outline")
                                    ui.label(g.description).classes("text-sm")
                                    ev = g.evidence or {}
                                    if ev.get("quote"):
                                        ui.label("“" + ev["quote"] + "”").classes("text-xs italic text-slate-500")
                                    for k in ("quote_a", "quote_b"):
                                        if ev.get(k):
                                            ui.label("“" + ev[k] + "”").classes("text-xs italic text-slate-500")
                                    ui.label(f"Detected {fmt_dt(g.created_at)}").classes("text-xs text-slate-400")
                                if can_manage and g.status == "open":
                                    with ui.column().classes("gap-1"):
                                        ui.button("Resolve", icon="check", on_click=lambda _, i=g.id: set_status(i, "resolved")).props("unelevated dense no-caps color=positive")
                                        ui.button("Dismiss", on_click=lambda _, i=g.id: set_status(i, "dismissed")).props("flat dense no-caps")

            async def set_status(i: str, st: str) -> None:
                await call(gs.set_status, p, i, st)
                await load()
            for el in (kind, status):
                el.on_value_change(lambda _: load())
            await load()
