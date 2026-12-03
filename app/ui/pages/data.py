"""CSV / Excel analysis: upload, profile, data quality, natural-language + SQL + builder queries."""
from __future__ import annotations

from nicegui import events, ui

from app.analytics.engine import build_aggregate_sql
from app.core.errors import AppError
from app.security.rbac import Perm, has_permission
from app.security.uploads import TABULAR_EXTS
from app.services.datasets import DatasetService
from app.ui.components import render_result, result_table
from app.ui.state import acall, call, current_principal, fmt_dt, notify_error, svc
from app.ui.theme import card, empty_state, frame, page_title, severity_badge

EXAMPLES = ["What is the average monthly revenue?", "Which department has the highest expenditure?",
            "Show the top 10 rows by expenditure", "Compare total revenue across quarters",
            "Find missing or inconsistent values"]


def register() -> None:
    @ui.page("/data")
    async def data_page() -> None:
        p = current_principal()
        if p is None:
            ui.navigate.to("/login")
            return
        s = svc()
        dss = DatasetService(s)
        selected: dict[str, bool] = {}
        with frame("Data analysis", "data", p):
            page_title("Data analysis", "Upload CSV/Excel files. Every number is computed by SQL (DuckDB), never by the language model.")
            with ui.row().classes("w-full no-wrap gap-4 items-start"):
                with ui.column().classes("w-80 shrink-0 gap-3"):
                    if has_permission(p.role, Perm.CONTRIBUTE):
                        with card("Upload dataset"):
                            async def on_upload(e: events.UploadEventArguments) -> None:
                                data = await e.file.read()
                                sets = await call(dss.upload, p, e.file.name, data)
                                if sets:
                                    ui.notify(f"Loaded {len(sets)} sheet(s) from {e.file.name}", type="positive")
                                    await refresh_list()
                            ui.upload(on_upload=on_upload, multiple=True, auto_upload=True, max_file_size=s.settings.max_upload_bytes).props(
                                f'accept="{",".join(sorted(TABULAR_EXTS))}" flat bordered').classes("w-full").mark("data-upload")
                            ui.label("CSV, XLSX, XLS · all sheets are imported").classes("text-xs text-slate-500")
                    with card("Datasets", subtitle="Tick several to join them in a query"):
                        list_box = ui.column().classes("w-full gap-1")
                with ui.column().classes("flex-1 min-w-0 gap-3"):
                    work = ui.column().classes("w-full gap-3")

            async def refresh_list() -> None:
                sets = await call(dss.list, p) or []
                list_box.clear()
                with list_box:
                    if not sets:
                        empty_state("table_chart", "No datasets yet", "Upload a CSV or Excel file to begin.")
                    for d in sets:
                        with ui.row().classes("w-full items-center no-wrap"):
                            ui.checkbox(value=selected.get(d.id, False),
                                        on_change=lambda e, i=d.id: (selected.__setitem__(i, e.value), None)[1]).props("dense")
                            with ui.column().classes("gap-0 flex-1 min-w-0 cursor-pointer").on("click", lambda _, i=d.id: open_dataset(i)):
                                ui.label(d.name).classes("text-sm font-medium truncate")
                                ui.label(f"{d.n_rows:,} rows × {d.n_cols} cols" + (f" · {d.sheet}" if d.sheet else "")).classes("text-xs text-slate-500")
                            ui.button(icon="delete_outline", on_click=lambda _, i=d.id: remove(i)).props("flat round dense size=sm color=grey")
                if sets and not work.default_slot.children:
                    await open_dataset(sets[0].id)
                elif not sets:
                    work.clear()

            async def remove(i: str) -> None:
                await call(dss.delete, p, i)
                selected.pop(i, None)
                work.clear()
                await refresh_list()

            async def open_dataset(dataset_id: str) -> None:
                ds = await call(dss.get, p, dataset_id)
                if ds is None:
                    return
                selected[dataset_id] = True
                work.clear()
                with work:
                    with ui.row().classes("items-center gap-2"):
                        ui.label(ds.name).classes("text-xl font-semibold")
                        ui.badge(f"{ds.n_rows:,} rows", color="indigo")
                        ui.label(f"from {ds.source_file} · {fmt_dt(ds.created_at)}").classes("text-xs text-slate-500")
                    with ui.tabs().classes("w-full") as tabs:
                        t_ask = ui.tab("Ask")
                        t_prev = ui.tab("Preview")
                        t_prof = ui.tab("Profile")
                        t_q = ui.tab("Data quality")
                    with ui.tab_panels(tabs, value=t_ask).classes("w-full bg-transparent"):
                        with ui.tab_panel(t_ask):
                            await build_ask(ds)
                        with ui.tab_panel(t_prev):
                            df = await call(dss.preview, p, dataset_id, 100)
                            if df is not None:
                                result_table(df)
                        with ui.tab_panel(t_prof):
                            build_profile(ds)
                        with ui.tab_panel(t_q):
                            await build_quality(dataset_id)

            def chosen_ids(default: str) -> list[str]:
                ids = [i for i, v in selected.items() if v]
                return ids or [default]

            async def build_ask(ds) -> None:
                with ui.column().classes("w-full gap-2"):
                    q = ui.input(placeholder="Ask a question about your data…").props("outlined dense").classes("w-full").mark("data-question")
                    with ui.row().classes("gap-1 flex-wrap"):
                        for ex in EXAMPLES:
                            ui.chip(ex, color="indigo-1", text_color="indigo-9").props("clickable dense").on("click", lambda _, t=ex: q.set_value(t))
                    out = ui.column().classes("w-full gap-2")
                    with ui.row().classes("gap-2"):
                        ask_btn = ui.button("Ask", icon="auto_awesome").props("unelevated no-caps color=primary").mark("data-ask")

                        async def do_ask() -> None:
                            if not (q.value or "").strip():
                                return
                            ask_btn.props("loading")
                            out.clear()
                            with out:
                                ui.spinner()
                            r = await acall(dss.ask(p, chosen_ids(ds.id), q.value))
                            ask_btn.props(remove="loading")
                            if r is None:
                                out.clear()
                                return
                            nl, res = r
                            render_result(out, res, nl, name=ds.name)
                        ask_btn.on_click(do_ask)
                        q.on("keydown.enter", lambda _: do_ask())
                    with ui.expansion("Query builder (no AI needed)", icon="tune").classes("w-full").props("dense"):
                        cols = [c["name"] for c in ds.columns]
                        nums = [c["name"] for c in ds.columns if c["type"] in ("integer", "float")]
                        with ui.row().classes("gap-2 items-end"):
                            grp = ui.select(cols, multiple=True, label="Group by", value=[]).props("outlined dense use-chips").classes("w-60")
                            agg = ui.select(["sum", "avg", "min", "max", "count", "median", "count_distinct"], value="sum", label="Aggregate").props("outlined dense").classes("w-36")
                            meas = ui.select(nums or cols, label="Measure", value=(nums or cols)[0] if (nums or cols) else None).props("outlined dense").classes("w-48")
                            lim = ui.number("Rows", value=20, min=1, max=1000).props("outlined dense").classes("w-24")
                            bout = ui.column().classes("w-full")

                            async def build() -> None:
                                try:
                                    sql = build_aggregate_sql(ds.name, {c: "" for c in cols}, group_by=list(grp.value or []),
                                                              measure=None if agg.value == "count" and not meas.value else meas.value,
                                                              agg=agg.value, limit=int(lim.value or 20))
                                except AppError as e:
                                    notify_error(e)
                                    return
                                res = await call(dss.run_sql, p, [ds.id], sql)
                                if res is not None:
                                    render_result(bout, res, None, name=ds.name)
                            ui.button("Run", icon="play_arrow", on_click=build).props("unelevated no-caps color=primary")
                    with ui.expansion("SQL editor", icon="code").classes("w-full").props("dense"):
                        ui.label(f"Tables: {', '.join(chosen_ids_names(ds))}. Only SELECT is allowed.").classes("text-xs text-slate-500")
                        editor = ui.textarea(value=f'SELECT * FROM "{ds.name}" LIMIT 20').props("outlined dense autogrow").classes("w-full font-mono")
                        sql_out = ui.column().classes("w-full")

                        async def run_sql() -> None:
                            res = await call(dss.run_sql, p, chosen_ids(ds.id), editor.value)
                            if res is not None:
                                render_result(sql_out, res, None, name=ds.name)
                        ui.button("Run SQL", icon="play_arrow", on_click=run_sql).props("unelevated no-caps color=primary")

            def chosen_ids_names(ds) -> list[str]:
                return [ds.name]

            def build_profile(ds) -> None:
                prof = ds.profile or {}
                with ui.row().classes("gap-6 text-sm"):
                    for k, v in [("Rows", f"{prof.get('rows', 0):,}"), ("Columns", prof.get("columns")),
                                 ("Duplicate rows", prof.get("duplicate_rows")), ("Missing cells", f"{prof.get('missing_cells', 0):,}"),
                                 ("Memory", f"{prof.get('memory_mb')} MB")]:
                        with ui.column().classes("gap-0"):
                            ui.label(str(v)).classes("text-lg font-semibold")
                            ui.label(k).classes("text-xs text-slate-500")
                rows = []
                for c in ds.columns:
                    cp = (prof.get("column_profiles") or {}).get(c["name"], {})
                    rows.append({"column": c["name"], "label": c.get("label"), "type": cp.get("type"), "missing": f"{cp.get('missing_pct', 0)}%",
                                 "unique": cp.get("unique"), "min": cp.get("min"), "max": cp.get("max"),
                                 "mean": round(cp["mean"], 3) if cp.get("mean") is not None else None,
                                 "median": cp.get("median"), "top": ", ".join(f"{t['value']} ({t['count']})" for t in cp.get("top_values", [])[:3])})
                cols = [{"name": k, "label": k.title(), "field": k, "align": "left", "sortable": True} for k in
                        ["column", "label", "type", "missing", "unique", "min", "max", "mean", "median", "top"]]
                ui.table(columns=cols, rows=rows, row_key="column", pagination={"rowsPerPage": 15}).classes("w-full").props("flat dense")

            async def build_quality(dataset_id: str) -> None:
                q = await call(dss.quality, p, dataset_id)
                if q is None:
                    return
                rep, an = q["quality"], q["anomalies"]
                with ui.row().classes("gap-2"):
                    for sev in ("high", "medium", "low"):
                        ui.badge(f"{rep['summary'][sev]} {sev}", color={"high": "negative", "medium": "warning", "low": "info"}[sev])
                if not rep["issues"]:
                    empty_state("verified", "No data-quality issues found")
                for i in rep["issues"]:
                    with ui.row().classes("items-start gap-2 no-wrap"):
                        severity_badge(i["severity"])
                        ui.label((f"[{i['column']}] " if i["column"] else "") + i["message"]).classes("text-sm")
                ui.separator()
                ui.label("Unusual trends").classes("font-semibold")
                if not an:
                    ui.label("No unusual period-over-period changes (needs a date column and a numeric column).").classes("text-sm text-slate-500")
                for a in an:
                    ui.label(f"{a['direction'].title()} in {a['column']} for {a['period']}: {a['change_pct']:+.1f}% vs previous month "
                             f"(robust z = {a['modified_z']})").classes("text-sm")

            await refresh_list()


