"""External database connections: manage, inspect schema, ask in natural language, query history."""
from __future__ import annotations

from nicegui import events, ui

from app.security.rbac import Perm, has_permission
from app.services.connections import ConnectionService
from app.ui.components import render_result
from app.ui.state import acall, call, current_principal, fmt_dt, svc
from app.ui.theme import card, empty_state, frame, page_title

DIALECTS = {"postgresql": "PostgreSQL", "mysql": "MySQL / MariaDB"}


def register() -> None:
    @ui.page("/databases")
    async def databases() -> None:
        p = current_principal()
        if p is None:
            ui.navigate.to("/login")
            return
        s = svc()
        cs = ConnectionService(s)
        can_manage = has_permission(p.role, Perm.MANAGE_CONNECTIONS)
        if not has_permission(p.role, Perm.QUERY_CONNECTIONS):
            with frame("Databases", "databases", p):
                empty_state("lock", "Not available for your role")
            return
        with frame("Databases", "databases", p):
            page_title("Databases", "Read-only access. Credentials are encrypted and never sent to the language model.",
                       actions=(lambda: ui.button("Add connection", icon="add", on_click=lambda: add_dialog()).props(
                           "unelevated no-caps color=primary").mark("add-connection")) if can_manage else None)
            with ui.row().classes("w-full no-wrap gap-4 items-start"):
                with ui.column().classes("w-80 shrink-0"):
                    with card("Connections"):
                        list_box = ui.column().classes("w-full gap-1")
                with ui.column().classes("flex-1 min-w-0 gap-3"):
                    work = ui.column().classes("w-full gap-3")

            async def refresh() -> None:
                conns = await call(cs.list, p) or []
                list_box.clear()
                with list_box:
                    if not conns:
                        empty_state("storage", "No connections", "Add a PostgreSQL/MySQL server or upload a SQLite file." if can_manage
                                    else "Ask an administrator to add a connection.")
                    for c in conns:
                        with ui.row().classes("w-full items-center no-wrap cursor-pointer").mark(f"conn-{c.name}").on(
                                "click", lambda _, i=c.id: open_conn(i)):
                            ui.icon({"ok": "check_circle", "failed": "error"}.get(c.status, "radio_button_unchecked"),
                                    color={"ok": "positive", "failed": "negative"}.get(c.status, "grey"))
                            with ui.column().classes("gap-0 flex-1 min-w-0"):
                                ui.label(c.name).classes("text-sm font-medium truncate")
                                ui.label(f"{c.dialect}" + (f" · {c.host}" if c.host else "")).classes("text-xs text-slate-500")
                            if can_manage:
                                ui.button(icon="delete_outline", on_click=lambda _, i=c.id: remove(i)).props("flat round dense size=sm color=grey")

            async def remove(i: str) -> None:
                await call(cs.delete, p, i)
                work.clear()
                await refresh()

            async def open_conn(conn_id: str) -> None:
                conns = await call(cs.list, p) or []
                info = next((c for c in conns if c.id == conn_id), None)
                if info is None:
                    return
                work.clear()
                with work:
                    with ui.row().classes("items-center gap-2"):
                        ui.label(info.name).classes("text-xl font-semibold")
                        ui.badge(info.dialect, color="indigo")
                        if can_manage:
                            async def test() -> None:
                                r = await call(cs.test, p, conn_id)
                                if r:
                                    ui.notify(r["message"], type="positive" if r["ok"] else "negative")
                                    for w in r["warnings"]:
                                        ui.notify(w, type="warning", multi_line=True, timeout=8000)
                                    await refresh()
                            ui.button("Test connection", icon="bolt", on_click=test).props("outline no-caps dense")
                    with ui.tabs().classes("w-full") as tabs:
                        t_ask, t_sql, t_schema, t_hist = ui.tab("Ask"), ui.tab("SQL"), ui.tab("Schema"), ui.tab("History")
                    with ui.tab_panels(tabs, value=t_ask).classes("w-full bg-transparent"):
                        with ui.tab_panel(t_ask):
                            q = ui.input(placeholder="e.g. Which customers placed the most orders last quarter?").props(
                                "outlined dense").classes("w-full").mark("db-question")
                            out = ui.column().classes("w-full gap-2")

                            async def do_ask() -> None:
                                if not (q.value or "").strip():
                                    return
                                out.clear()
                                with out:
                                    ui.spinner()
                                r = await acall(cs.ask(p, conn_id, q.value))
                                if r is None:
                                    out.clear()
                                    return
                                render_result(out, r[1], r[0], name=info.name)
                            ui.button("Ask", icon="auto_awesome", on_click=do_ask).props("unelevated no-caps color=primary").mark("db-ask")
                        with ui.tab_panel(t_sql):
                            ui.label("Only a single read-only SELECT over the tables shown in Schema is accepted. A row limit and "
                                     "time limit are always applied.").classes("text-xs text-slate-500")
                            ed = ui.textarea(placeholder="SELECT …").props("outlined autogrow dense").classes("w-full font-mono").mark("db-sql")
                            sql_out = ui.column().classes("w-full")

                            async def run_sql() -> None:
                                res = await call(cs.run_sql, p, conn_id, ed.value)
                                if res is not None:
                                    render_result(sql_out, res, None, name=info.name)
                                    await load_hist()
                            ui.button("Run", icon="play_arrow", on_click=run_sql).props("unelevated no-caps color=primary").mark("db-run")
                        with ui.tab_panel(t_schema):
                            tables = await call(cs.schema, p, conn_id) or []
                            if not tables:
                                empty_state("table_rows", "No accessible tables")
                            for t in tables:
                                with ui.expansion(f"{t.qualified}  ({len(t.columns)} columns)", icon="table_rows").classes("w-full").props("dense"):
                                    rows = [{"name": c["name"], "type": c["type"], "pk": "✓" if c["primary_key"] else "",
                                             "null": "" if not c["nullable"] else "yes"} for c in t.columns]
                                    ui.table(columns=[{"name": k, "label": k.upper(), "field": k, "align": "left"} for k in ("name", "type", "pk", "null")],
                                             rows=rows, row_key="name").classes("w-full").props("flat dense")
                                    for fk in t.foreign_keys:
                                        ui.label("FK " + fk).classes("text-xs text-slate-500")
                        with ui.tab_panel(t_hist):
                            hist_box = ui.column().classes("w-full")

                            async def load_hist() -> None:
                                hs = await call(cs.history, p, conn_id) or []
                                hist_box.clear()
                                with hist_box:
                                    if not hs:
                                        empty_state("history", "No queries yet")
                                    for h in hs:
                                        with ui.row().classes("w-full items-start gap-2 no-wrap"):
                                            ui.badge(h.status, color={"ok": "positive", "rejected": "warning", "error": "negative"}[h.status])
                                            with ui.column().classes("gap-0 flex-1 min-w-0"):
                                                if h.question:
                                                    ui.label(h.question).classes("text-sm")
                                                ui.label(h.sql[:200]).classes("text-xs font-mono text-slate-500 truncate")
                                                if h.error:
                                                    ui.label(h.error).classes("text-xs text-red-500")
                                            ui.label(f"{h.row_count} rows · {fmt_dt(h.created_at)}").classes("text-xs text-slate-400")
                            await load_hist()

            def add_dialog() -> None:
                with ui.dialog() as dlg, ui.card().classes("w-[520px] max-w-full gap-2"):
                    ui.label("Add a database connection").classes("text-lg font-semibold")
                    ui.label("Use a database user with SELECT-only privileges. Connections are opened read-only regardless.").classes("text-xs text-slate-500")
                    with ui.tabs().classes("w-full") as tabs:
                        tn, ts = ui.tab("PostgreSQL / MySQL"), ui.tab("SQLite file")
                    with ui.tab_panels(tabs, value=tn).classes("w-full"):
                        with ui.tab_panel(tn).classes("gap-2"):
                            name = ui.input("Name").props("outlined dense").classes("w-full")
                            dia = ui.select(DIALECTS, value="postgresql", label="Type").props("outlined dense").classes("w-full")
                            with ui.row().classes("w-full no-wrap gap-2"):
                                host = ui.input("Host").props("outlined dense").classes("flex-1")
                                port = ui.number("Port", value=5432, min=1, max=65535).props("outlined dense").classes("w-28")
                            db = ui.input("Database").props("outlined dense").classes("w-full")
                            user = ui.input("Username").props("outlined dense").classes("w-full")
                            pw = ui.input("Password", password=True, password_toggle_button=True).props("outlined dense").classes("w-full")
                            schemas = ui.input("Allowed schemas (comma separated, optional)").props("outlined dense").classes("w-full")
                            tbls = ui.input("Allowed tables (comma separated, optional)").props("outlined dense").classes("w-full")
                            dia.on_value_change(lambda e: port.set_value(5432 if e.value == "postgresql" else 3306))

                            async def save() -> None:
                                split = lambda v: [x.strip() for x in (v or "").split(",") if x.strip()]  # noqa: E731
                                r = await call(cs.create, p, name=name.value or "", dialect=dia.value, host=host.value, port=int(port.value or 0) or None,
                                               database=db.value or "", username=user.value, password=pw.value or None,
                                               allowed_schemas=split(schemas.value), allowed_tables=split(tbls.value))
                                if r:
                                    ui.notify("Connection saved — use “Test connection” to verify.", type="positive")
                                    dlg.close()
                                    await refresh()
                            ui.button("Save", on_click=save).props("unelevated no-caps color=primary")
                        with ui.tab_panel(ts).classes("gap-2"):
                            sname = ui.input("Name").props("outlined dense").classes("w-full")
                            ui.label("Upload a .db / .sqlite file. It is opened read-only.").classes("text-xs text-slate-500")

                            async def on_sqlite(e: events.UploadEventArguments) -> None:
                                data = await e.file.read()
                                r = await call(cs.upload_sqlite, p, name=sname.value or e.file.name, filename=e.file.name, data=data)
                                if r:
                                    ui.notify("SQLite database added", type="positive")
                                    dlg.close()
                                    await refresh()
                            ui.upload(on_upload=on_sqlite, auto_upload=True, max_file_size=s.settings.max_upload_bytes).props("flat bordered").classes("w-full")
                    ui.button("Cancel", on_click=dlg.close).props("flat no-caps")
                dlg.open()

            await refresh()
