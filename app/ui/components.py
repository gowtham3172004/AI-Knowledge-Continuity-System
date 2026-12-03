"""Shared UI components for query results (table + chart + SQL + export)."""
from __future__ import annotations

import pandas as pd
from nicegui import app, ui

from app.analytics import export
from app.analytics.charts import make_figure, suggest_spec
from app.analytics.engine import QueryResult
from app.analytics.nlquery import NLResult
from app.schemas.out import frame_out
from app.ui.theme import empty_state


def result_table(df: pd.DataFrame, *, page_size: int = 10) -> ui.table:
    out = frame_out(df, limit=5000)
    cols = [{"name": c, "label": c, "field": c, "align": "left", "sortable": True} for c in out["columns"]]
    rows = [dict(zip(out["columns"], r)) | {"__id": i} for i, r in enumerate(out["rows"])]
    t = ui.table(columns=cols, rows=rows, row_key="__id", pagination={"rowsPerPage": page_size}).classes("w-full").props(
        "flat dense")
    with t.add_slot("top-right"):
        with ui.input(placeholder="Filter rows…").props("dense outlined clearable").classes("w-56") as box:
            t.bind_filter_from(box, "value")
            with box.add_slot("prepend"):
                ui.icon("search")
    return t


def render_result(container: ui.element, res: QueryResult, nl: NLResult | None = None, *, name: str = "result") -> None:
    container.clear()
    with container:
        if nl and nl.explanation:
            ui.label(nl.explanation).classes("text-sm text-slate-600 dark:text-slate-300")
        if nl and nl.attempts > 1:
            ui.label("The first query was invalid; it was corrected automatically (see details).").classes("text-xs text-amber-600")
        with ui.expansion("SQL used (reproducible)", icon="code").classes("w-full text-sm").props("dense default-opened"):
            ui.code(res.sql.replace(" LIMIT", "\nLIMIT"), language="sql").classes("w-full text-xs")
            if nl and nl.errors:
                ui.label("Corrected errors: " + " | ".join(nl.errors)).classes("text-xs text-slate-500")
        with ui.row().classes("items-center gap-3 text-xs text-slate-500"):
            ui.label(f"{len(res.df)} row(s)")
            ui.label(f"{res.duration_ms:.0f} ms")
            if res.truncated:
                ui.badge("Result truncated at the row limit", color="warning")
        if res.df.empty:
            empty_state("search_off", "No rows returned", "The query ran successfully but matched nothing.")
            return
        spec = (nl.chart if nl and nl.chart else None) or suggest_spec(res.df)
        fig = make_figure(res.df, spec, dark=bool(app.storage.user.get("dark")))
        if fig is not None:
            ui.plotly(fig).classes("w-full")
        result_table(res.df)
        with ui.row().classes("gap-2"):
            ui.button("Download CSV", icon="download",
                      on_click=lambda: ui.download(export.to_csv_bytes(res.df), f"{name}.csv", "text/csv")).props("outline no-caps dense")
            ui.button("Download Excel", icon="grid_on",
                      on_click=lambda: ui.download(export.to_xlsx_bytes({name: res.df}), f"{name}.xlsx",
                                                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")).props("outline no-caps dense")
