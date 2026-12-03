"""Settings (profile, LLM configuration, users, audit) and System health / ingestion monitoring."""
from __future__ import annotations

from sqlalchemy import select

from nicegui import ui

from app.database import session_scope
from app.llm.types import Message
from app.models import AuditLog, Document
from app.security.rbac import Perm, Role, has_permission
from app.services import audit, auth
from app.services.llm_prefs import get_org_provider, set_org_provider
from app.services.system import SystemService
from app.ui.state import acall, call, current_principal, fmt_dt, submit_ingestion, svc
from app.ui.theme import card, data_table, empty_state, frame, page_guard, page_title, stat_card


def register() -> None:
    @ui.page("/settings")
    async def settings_page() -> None:
        p = current_principal()
        if p is None:
            ui.navigate.to("/login")
            return
        s = svc()
        can_settings = has_permission(p.role, Perm.MANAGE_SETTINGS)
        with frame("Settings", "settings", p):
            page_title("Settings", "Your profile, language-model providers, team and audit trail.")
            with ui.tabs().classes("w-full") as tabs:
                t_prof, t_llm = ui.tab("Profile"), ui.tab("LLM & embeddings")
                t_users = ui.tab("Team") if has_permission(p.role, Perm.MANAGE_USERS) else None
                t_audit = ui.tab("Audit log") if has_permission(p.role, Perm.VIEW_AUDIT) else None
            with ui.tab_panels(tabs, value=t_prof).classes("w-full bg-transparent"):
                # ------------------------------------------------------------------ profile
                with ui.tab_panel(t_prof):
                    with card("Account"):
                        for k, v in [("Name", p.full_name or "—"), ("Email", p.email), ("Role", p.role), ("Organization ID", p.org_id)]:
                            with ui.row().classes("gap-2 text-sm"):
                                ui.label(k).classes("w-40 text-slate-500")
                                ui.label(v)
                    with card("Change password"):
                        old = ui.input("Current password", password=True).props("outlined dense").classes("w-80")
                        new = ui.input("New password", password=True).props("outlined dense").classes("w-80")

                        async def change() -> None:
                            def run() -> bool:
                                with session_scope() as db:
                                    auth.change_password(db, p, old.value or "", new.value or "")
                                return True
                            if await call(run):
                                ui.notify("Password changed. Other sessions were signed out.", type="positive")
                                old.value = new.value = ""
                        ui.button("Update password", on_click=change).props("unelevated no-caps color=primary")
                # ------------------------------------------------------------------ LLM
                with ui.tab_panel(t_llm):
                    health = await acall(s.gateway.health()) or {}
                    with card("Language-model providers", subtitle="Configured with environment variables on the server. Secrets are never displayed."):
                        order = health.get("active_order", [])
                        ui.label("Active order: " + (" → ".join(order) if order else "none configured")).classes("text-sm font-medium")
                        for name in ("groq", "gemini", "ollama"):
                            h = health.get(name, {})
                            with ui.row().classes("items-center gap-3 w-full py-1 border-b border-slate-100 dark:border-slate-800"):
                                ui.icon("check_circle" if h.get("configured") else "radio_button_unchecked",
                                        color="positive" if h.get("configured") else "grey")
                                ui.label(name.title()).classes("w-24 font-medium")
                                ui.label(h.get("model") or "model not set").classes("text-sm text-slate-500 w-64")
                                st = h.get("stats", {})
                                ui.label(f"{st.get('calls', 0)} calls · {st.get('errors', 0)} errors" + (f" · avg {st['avg_latency_ms']} ms" if st.get("avg_latency_ms") else "")
                                         ).classes("text-xs text-slate-500")
                                if name == "groq" and h.get("keys"):
                                    ok = sum(1 for k in h["keys"] if k["available"])
                                    ui.badge(f"{ok}/{len(h['keys'])} keys available", color="positive" if ok else "negative")
                                if name == "ollama" and h.get("configured"):
                                    ui.badge("reachable" if h.get("reachable") else "unreachable", color="positive" if h.get("reachable") else "negative")
                                if h.get("configured") and can_settings:
                                    ui.button("Test", icon="bolt", on_click=lambda _, n=name: test_provider(n)).props("outline dense no-caps")
                        if not order:
                            ui.label("No provider is configured: the assistant will show retrieved evidence without generated answers. "
                                     "Set LLM_PROVIDER plus GROQ_API_KEYS/GROQ_MODEL, GEMINI_API_KEY/GEMINI_MODEL or OLLAMA_BASE_URL/OLLAMA_MODEL.").classes("text-sm text-amber-600")

                    async def test_provider(name: str) -> None:
                        r = await acall(s.gateway.complete([Message("user", "Reply with the single word: pong")], provider=name, max_tokens=16))
                        if r is not None:
                            ui.notify(f"{name}: OK ({r.latency_ms:.0f} ms, model {r.model})", type="positive")
                    configured = [n for n in ("groq", "gemini", "ollama") if health.get(n, {}).get("configured")]
                    if can_settings and configured:
                        with card("Preferred provider for this organization"):
                            current = await call(get_org_provider, p.org_id)
                            sel = ui.select({"": "Server default", **{n: n.title() for n in configured}}, value=current or "").props("outlined dense").classes("w-60")

                            async def save_pref() -> None:
                                await call(set_org_provider, s, p, sel.value or None)
                                ui.notify("Preference saved", type="positive")
                            ui.button("Save", on_click=save_pref).props("unelevated no-caps color=primary")
                    with card("Embeddings", subtitle="Independent of the chat provider"):
                        st = s.settings
                        for k, v in [("Provider", st.EMBEDDING_PROVIDER), ("Model", s.embedder.name),
                                     ("Vector collection", s.vectors.collection)]:
                            with ui.row().classes("gap-2 text-sm"):
                                ui.label(k).classes("w-40 text-slate-500")
                                ui.label(str(v))
                        if st.EMBEDDING_PROVIDER == "hash":
                            ui.label("The 'hash' embedder is lexical, intended for tests/offline demos. Use fastembed, ollama or gemini for semantic search.").classes("text-xs text-amber-600")
                # ------------------------------------------------------------------- users
                if t_users is not None:
                    with ui.tab_panel(t_users):
                        ubox = ui.column().classes("w-full gap-2")

                        async def load_users() -> None:
                            def fetch():
                                with session_scope() as db:
                                    return auth.list_users(db, p)
                            users = await call(fetch) or []
                            ubox.clear()
                            with ubox:
                                for u in users:
                                    with ui.row().classes("items-center gap-3 w-full no-wrap py-1 border-b border-slate-100 dark:border-slate-800"):
                                        ui.icon("person")
                                        with ui.column().classes("gap-0 flex-1"):
                                            ui.label(u.full_name or u.email).classes("text-sm font-medium")
                                            ui.label(u.email + ("" if u.is_active else " · deactivated")).classes("text-xs text-slate-500")
                                        ui.label(fmt_dt(u.last_login_at)).classes("text-xs text-slate-400")
                                        sel = ui.select([r.value for r in Role], value=u.role).props("outlined dense").classes("w-32")
                                        sel.on_value_change(lambda e, i=u.id: change_role(i, e.value))
                                        ui.switch("Active", value=u.is_active, on_change=lambda e, i=u.id: toggle(i, e.value))

                        async def change_role(uid: str, role: str) -> None:
                            def run() -> bool:
                                with session_scope() as db:
                                    auth.update_user(db, p, uid, role=role)
                                return True
                            if await call(run):  # on failure a toast explains why; the list is re-synced either way
                                ui.notify("Role updated")
                            await load_users()

                        async def toggle(uid: str, active: bool) -> None:
                            def run():
                                with session_scope() as db:
                                    auth.update_user(db, p, uid, is_active=active)
                            await call(run)
                            await load_users()

                        with card("Add team member"):
                            with ui.row().classes("items-end gap-2"):
                                em = ui.input("Email").props("outlined dense").classes("w-60")
                                nm = ui.input("Name").props("outlined dense").classes("w-48")
                                pw = ui.input("Temporary password", password=True).props("outlined dense").classes("w-52")
                                rl = ui.select([r.value for r in Role], value="member", label="Role").props("outlined dense").classes("w-32")

                                async def add() -> None:
                                    def run():
                                        with session_scope() as db:
                                            return auth.create_user(db, p, email=em.value or "", password=pw.value or "", full_name=nm.value or "", role=rl.value).id
                                    if await call(run):
                                        ui.notify("User created", type="positive")
                                        em.value = nm.value = pw.value = ""
                                        await load_users()
                                ui.button("Add", icon="person_add", on_click=add).props("unelevated no-caps color=primary")
                        await load_users()
                # -------------------------------------------------------------------- audit
                if t_audit is not None:
                    with ui.tab_panel(t_audit):
                        def fetch_audit():
                            with session_scope() as db:
                                return [{"id": a.id, "when": fmt_dt(a.created_at), "action": a.action, "target": f"{a.target_type or ''} {a.target_id or ''}".strip(),
                                         "ip": a.ip or "", "details": str(a.details)[:120]}
                                        for a in db.scalars(select(AuditLog).where(AuditLog.org_id == p.org_id).order_by(AuditLog.created_at.desc()).limit(300))]
                        rows = await call(fetch_audit) or []
                        if not rows:
                            empty_state("history", "No audit events yet")
                        else:
                            data_table([("when", "When"), ("action", "Action"), ("target", "Target"), ("ip", "IP"), ("details", "Details")], rows, page_size=15)

    @ui.page("/system")
    async def system_page() -> None:
        p = current_principal()
        if p is None:
            ui.navigate.to("/login")
            return
        s = svc()
        with frame("System", "system", p):
            if not page_guard(p, Perm.VIEW_SYSTEM):
                return
            page_title("System health", "Readiness, language-model providers and the ingestion pipeline.",
                       actions=lambda: ui.button("Refresh", icon="refresh", on_click=lambda: load()).props("outline no-caps"))
            box = ui.column().classes("w-full gap-3")

            async def load() -> None:
                st = await acall(SystemService(s, s.worker).status(p))
                box.clear()
                if st is None:
                    return
                with box:
                    with ui.row().classes("w-full gap-3"):
                        r = st["readiness"]
                        stat_card("Status", "Ready" if r["ready"] else "Degraded", "check_circle" if r["ready"] else "error",
                                  color="positive" if r["ready"] else "negative")
                        stat_card("Uptime", f"{st['uptime_s'] // 3600}h {st['uptime_s'] % 3600 // 60}m", "schedule")
                        stat_card("Database", st["database"], "storage")
                        stat_card("Vector store", st["vector_store"]["mode"], "scatter_plot")
                        stat_card("Storage", st["storage_backend"], "folder")
                    ih = st["index_health"]
                    if ih["needs_reindex"]:
                        with ui.row().classes("w-full items-center gap-3 p-3 rounded-lg bg-amber-50 dark:bg-amber-950 text-amber-800 dark:text-amber-200"):
                            ui.icon("sync_problem")
                            ui.label(f"The search index is out of sync ({ih['vectors']} vectors for {ih['sql_chunks']} stored passages). "
                                     "This happens when the vector database was wiped or the embedding model changed.").classes("flex-1 text-sm")
                            if has_permission(p.role, Perm.MANAGE_SETTINGS):
                                ui.button("Re-index all documents", icon="sync", on_click=lambda: reindex()).props("unelevated no-caps color=warning").mark("reindex")
                    for issue in st["config_issues"]:
                        if issue["level"] == "warning":
                            with ui.row().classes("w-full items-start gap-2 text-sm text-amber-700 dark:text-amber-300"):
                                ui.icon("warning", size="xs")
                                ui.label(issue["message"])
                    with card("Components"):
                        for name, c in r["checks"].items():
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("check_circle" if c["ok"] else "error", color="positive" if c["ok"] else "negative")
                                ui.label(name.replace("_", " ").title())
                        emb = st["embeddings"]
                        ui.label(f"Embeddings: {emb['name']} · {emb['dimensions']} dimensions · collection {st['vector_store']['collection']}").classes("text-xs text-slate-500")
                        ui.label(f"Version {st['version']} · environment {st['environment']}").classes("text-xs text-slate-500")
                    with card("Language-model providers (last 24 h)"):
                        llm = st["llm"]
                        ui.label("Active order: " + (" → ".join(llm["active_order"]) or "none")).classes("text-sm")
                        for k in llm.get("groq", {}).get("keys", []):
                            with ui.row().classes("items-center gap-2 text-xs"):
                                ui.icon("vpn_key", size="xs", color="positive" if k["available"] else "warning")
                                ui.label(f"{k['id']}: " + ("available" if k["available"] else f"cooling down {k['cooldown_remaining_s']}s" if not k["invalid"] else "INVALID key")
                                         + f" · {k['successes']} ok / {k['failures']} failed / {k['rate_limit_hits']} rate-limited")
                        rows = st["llm_usage_24h"]
                        if rows:
                            data_table([("provider", "Provider"), ("calls", "Calls"), ("errors", "Errors"), ("prompt_tokens", "Prompt tokens"),
                                        ("completion_tokens", "Completion tokens"), ("avg_latency_ms", "Avg latency (ms)")],
                                       [{**x, "id": x["provider"]} for x in rows], row_key="id", search=False)
                        else:
                            ui.label("No LLM calls recorded in the last 24 hours.").classes("text-sm text-slate-500")
                    with card("Ingestion monitor"):
                        ing = st["ingestion"]
                        with ui.row().classes("gap-4"):
                            for k, v in ing["by_status"].items():
                                ui.badge(f"{k}: {v}", color={"indexed": "positive", "failed": "negative", "processing": "info"}.get(k, "grey"))
                            if ing["worker"]:
                                ui.label(f"Worker: {ing['worker']['queued']} queued · {ing['worker']['active']} active").classes("text-xs text-slate-500")
                        for f in ing["failed"]:
                            with ui.row().classes("items-center gap-2 w-full"):
                                ui.icon("error_outline", color="negative")
                                with ui.column().classes("gap-0 flex-1"):
                                    ui.label(f["name"]).classes("text-sm font-medium")
                                    ui.label(f["error"] or "").classes("text-xs text-red-500")
                                if has_permission(p.role, Perm.MANAGE_CONTENT):
                                    ui.button("Retry", icon="replay", on_click=lambda _, i=f["id"]: retry(i)).props("outline dense no-caps")
                        if not ing["failed"]:
                            ui.label("No failed documents.").classes("text-sm text-slate-500")

            async def reindex() -> None:
                def run() -> int:
                    ids = SystemService(s, s.worker).queue_reindex(p)
                    for doc_id in ids:
                        submit_ingestion(doc_id)
                    return len(ids)
                n = await call(run)
                if n is not None:
                    ui.notify(f"Re-indexing {n} document(s) in the background", type="positive")
                    await load()

            async def retry(doc_id: str) -> None:
                def mark():
                    with session_scope() as db:
                        d = db.scalar(select(Document).where(Document.id == doc_id, Document.org_id == p.org_id))
                        if d is not None:
                            d.status = "queued"
                            audit.record(db, action="document.reprocess", org_id=p.org_id, user_id=p.user_id, target_type="document", target_id=doc_id)
                await call(mark)
                submit_ingestion(doc_id)
                ui.notify("Re-queued", type="positive")
                await load()
            ui.timer(10.0, load)
            await load()
