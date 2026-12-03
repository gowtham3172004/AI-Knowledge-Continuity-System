"""Design system: colours, typography, page frame (header + sidebar) and reusable components."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager

from nicegui import app, ui

from app import __version__
from app.security.rbac import Perm, has_permission
from app.services.auth import Principal
from app.ui.state import sign_out

PRIMARY = "#4f46e5"
SEVERITY_COLOR = {"high": "negative", "medium": "warning", "low": "info"}
KTYPE_COLOR = {"decision": "indigo", "tacit": "teal", "explicit": "blue-grey"}

CSS = """
:root { --brand:#4f46e5; --brand-2:#7c3aed; }
body { font-family: Inter, ui-sans-serif, system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif; }
.aikcs-card { border-radius: 14px; box-shadow: 0 1px 2px rgba(16,24,40,.06), 0 1px 3px rgba(16,24,40,.08); }
.body--dark .aikcs-card { box-shadow: 0 1px 2px rgba(0,0,0,.4); }
.aikcs-hero { background: radial-gradient(1200px 500px at 15% -10%, rgba(124,58,237,.35), transparent 60%),
              radial-gradient(900px 400px at 90% 0%, rgba(79,70,229,.35), transparent 55%), #0b1020; }
.aikcs-gradient-text { background: linear-gradient(90deg,#818cf8,#c084fc); -webkit-background-clip:text; color: transparent; }
.aikcs-nav .q-item { border-radius: 10px; margin: 2px 8px; min-height: 40px; }
.aikcs-nav .q-item--active { background: rgba(79,70,229,.12); color: var(--brand); font-weight: 600; }
.body--dark .aikcs-nav .q-item--active { background: rgba(129,140,248,.18); color:#a5b4fc; }
.aikcs-bubble-user { background: var(--brand); color: white; border-radius: 16px 16px 4px 16px; }
.aikcs-bubble-ai { border-radius: 16px 16px 16px 4px; }
.aikcs-cite { cursor: pointer; }
.nicegui-markdown p { margin: .35em 0; } .nicegui-markdown ul { margin: .35em 0 .35em 1.1em; }
.q-table th { font-weight: 600; }

/* Header and drawer: own classes (Quasar's !important .bg-white would otherwise beat any dark variant). */
.aikcs-header { background: #fff !important; color: #1e293b !important; border-bottom: 1px solid #e2e8f0; }
.aikcs-drawer { background: #fff !important; }
.body--dark .aikcs-header { background: #0f172a !important; color: #f1f5f9 !important; border-bottom-color: #334155; }
.body--dark .aikcs-drawer { background: #0f172a !important; border-right-color: #1e293b; }
.body--dark .aikcs-nav .q-item { color: #cbd5e1; }
.body--dark .aikcs-nav .q-item--active { color: #a5b4fc; }
/* Tailwind's dark: variant is not enabled in NiceGUI; Quasar marks dark mode with body--dark, so map the dark: utilities we use. */
.body--dark [class~="dark:bg-slate-950"] { background-color: #020617 !important; }
.body--dark [class~="dark:bg-slate-900"] { background-color: #0f172a !important; }
.body--dark [class~="dark:bg-slate-800"] { background-color: #1e293b !important; }
.body--dark [class~="dark:bg-amber-950"] { background-color: #451a03 !important; }
.body--dark [class~="dark:bg-red-950"] { background-color: #450a0a !important; }
.body--dark [class~="dark:bg-yellow-900/40"] { background-color: rgba(113,63,18,.4) !important; }
.body--dark [class~="dark:border-slate-800"] { border-color: #1e293b !important; }
.body--dark [class~="dark:border-slate-700"] { border-color: #334155 !important; }
.body--dark [class~="dark:text-slate-100"] { color: #f1f5f9 !important; }
.body--dark [class~="dark:text-slate-300"] { color: #cbd5e1 !important; }
.body--dark [class~="dark:text-slate-400"] { color: #94a3b8 !important; }
.body--dark [class~="dark:text-slate-600"] { color: #475569 !important; }
.body--dark [class~="dark:text-amber-200"] { color: #fde68a !important; }
.body--dark [class~="dark:text-amber-300"] { color: #fcd34d !important; }
.body--dark [class~="dark:text-red-300"] { color: #fca5a5 !important; }
.body--dark .text-slate-500 { color: #94a3b8; }
.body--dark .bg-slate-50, .body--dark .bg-slate-100 { background-color: #1e293b; }
.body--dark .q-header, .body--dark .q-drawer { color: #f1f5f9; }
.body--dark .q-table, .body--dark .q-card { background: #0f172a; }
"""

NAV = [
    ("Dashboard", "dashboard", "/dashboard", None),
    ("Assistant", "psychology", "/assistant", None),
    ("Documents", "description", "/documents", None),
    ("Data analysis", "table_chart", "/data", None),
    ("Databases", "storage", "/databases", Perm.QUERY_CONNECTIONS),
    ("Knowledge", "lightbulb", "/knowledge", None),
    ("Decisions", "account_tree", "/decisions", None),
    ("Knowledge gaps", "troubleshoot", "/gaps", None),
    ("Analytics", "insights", "/analytics", None),
    ("System", "monitor_heart", "/system", Perm.VIEW_SYSTEM),
    ("Settings", "settings", "/settings", None),
]


def setup_head() -> None:
    ui.add_head_html('<link rel="preconnect" href="https://fonts.googleapis.com">'
                     '<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" '
                     'rel="stylesheet">')
    ui.add_head_html(f"<style>{CSS}</style>")  # plain <style>: add_css() runs through Tailwind and mangles escaped selectors
    ui.colors(primary=PRIMARY, secondary="#7c3aed", accent="#14b8a6", positive="#10b981", negative="#ef4444",
              warning="#f59e0b", info="#0ea5e9")


@contextmanager
def frame(title: str, active: str, p: Principal):
    """Standard authenticated layout: top bar, collapsible sidebar, centred content area."""
    setup_head()
    dark = ui.dark_mode(value=app.storage.user.get("dark", None))
    with ui.header(elevated=False).classes("aikcs-header items-center justify-between px-4 h-14"):
        with ui.row().classes("items-center gap-2"):
            ui.button(icon="menu", on_click=lambda: drawer.toggle()).props("flat round dense")
            ui.icon("hub", color="primary").classes("text-2xl")
            ui.label("AI-KCS").classes("text-lg font-bold tracking-tight")
            ui.label(f"v{__version__}").classes("text-xs text-slate-400 mt-1")
        with ui.row().classes("items-center gap-1"):
            def toggle_dark() -> None:
                dark.value = not bool(dark.value)
                app.storage.user["dark"] = dark.value
            ui.button(icon="dark_mode", on_click=toggle_dark).props("flat round dense").tooltip("Toggle theme")
            with ui.button(icon="account_circle").props("flat round dense no-caps"):
                with ui.menu():
                    ui.menu_item(f"{p.full_name or p.email}", auto_close=False).props("disable")
                    ui.menu_item(f"Role: {p.role}", auto_close=False).props("disable")
                    ui.separator()
                    ui.menu_item("Settings", on_click=lambda: ui.navigate.to("/settings"))
                    ui.menu_item("Sign out", on_click=lambda: sign_out(p))
    with ui.left_drawer(value=True, bordered=True).classes("aikcs-drawer pt-2") as drawer:
        with ui.column().classes("aikcs-nav w-full gap-0"):
            for label, icon, href, perm in NAV:
                if perm is not None and not has_permission(p.role, perm):
                    continue
                is_active = href == f"/{active}"
                with ui.item(on_click=lambda h=href: ui.navigate.to(h)).props(
                        "clickable" + (" active" if is_active else "")).classes("w-full"):
                    with ui.item_section().props("avatar"):
                        ui.icon(icon)
                    with ui.item_section():
                        ui.item_label(label)
    with ui.column().classes("w-full max-w-7xl mx-auto p-4 md:p-6 gap-4"):
        yield


def page_title(title: str, subtitle: str = "", *, actions: Callable[[], None] | None = None) -> None:
    with ui.row().classes("w-full items-end justify-between"):
        with ui.column().classes("gap-0"):
            ui.label(title).classes("text-2xl font-bold tracking-tight")
            if subtitle:
                ui.label(subtitle).classes("text-sm text-slate-500 dark:text-slate-400")
        if actions:
            with ui.row().classes("gap-2 items-center"):
                actions()


def stat_card(label: str, value, icon: str, *, color: str = "primary", hint: str = "",
              on_click: Callable[[], None] | None = None) -> None:
    card = ui.card().classes("aikcs-card p-4 min-w-[170px] flex-1").props("flat bordered")
    if on_click:
        card.classes("cursor-pointer hover:shadow-md transition-shadow").on("click", lambda _: on_click())
    with card:
        with ui.row().classes("items-center justify-between w-full no-wrap"):
            with ui.column().classes("gap-0"):
                ui.label(label).classes("text-xs uppercase tracking-wide text-slate-500")
                ui.label(str(value)).classes("text-3xl font-bold")
                if hint:
                    ui.label(hint).classes("text-xs text-slate-400")
            ui.icon(icon, color=color).classes("text-3xl opacity-80")


def empty_state(icon: str, title: str, text: str = "", action: tuple[str, Callable[[], None]] | None = None) -> None:
    with ui.column().classes("w-full items-center py-10 gap-2 text-center"):
        ui.icon(icon).classes("text-5xl text-slate-300 dark:text-slate-600")
        ui.label(title).classes("text-lg font-semibold")
        if text:
            ui.label(text).classes("text-sm text-slate-500 max-w-md")
        if action:
            ui.button(action[0], on_click=action[1]).props("unelevated no-caps color=primary").classes("mt-2")


def error_state(message: str) -> None:
    with ui.row().classes("w-full items-center gap-2 p-3 rounded-lg bg-red-50 dark:bg-red-950 text-red-700 dark:text-red-300"):
        ui.icon("error_outline")
        ui.label(message)


def loading(text: str = "Loading…"):
    row = ui.row().classes("items-center gap-2 text-slate-500")
    with row:
        ui.spinner(size="sm")
        ui.label(text).classes("text-sm")
    return row


def badge(text: str, color: str = "grey") -> None:
    ui.badge(text, color=color).props("outline" if color == "grey" else "").classes("text-xs")


def severity_badge(sev: str) -> None:
    ui.badge(sev.upper(), color=SEVERITY_COLOR.get(sev, "grey")).classes("text-xs")


def ktype_chip(ktype: str | None) -> None:
    ui.chip((ktype or "explicit").title(), color=KTYPE_COLOR.get(ktype or "explicit", "grey")).props(
        "dense text-color=white").classes("text-xs")


def card(title: str | None = None, *, subtitle: str | None = None):
    c = ui.card().classes("aikcs-card w-full p-4").props("flat bordered")
    with c:
        if title:
            ui.label(title).classes("text-base font-semibold")
        if subtitle:
            ui.label(subtitle).classes("text-xs text-slate-500 -mt-1 mb-1")
    return c


def data_table(columns: list[tuple[str, str]], rows: list[dict], *, row_key: str = "id",
               page_size: int = 10, search: bool = True, selection: str | None = None) -> ui.table:
    """Interactive table with client-side search, sorting and pagination."""
    cols = [{"name": k, "label": lbl, "field": k, "align": "left", "sortable": True} for k, lbl in columns]
    table = ui.table(columns=cols, rows=rows, row_key=row_key, pagination={"rowsPerPage": page_size},
                     selection=selection).classes("w-full").props("flat dense")
    if search:
        with table.add_slot("top-right"):
            with ui.input(placeholder="Search…").props("dense outlined clearable").classes("w-56") as box:
                table.bind_filter_from(box, "value")
                with box.add_slot("prepend"):
                    ui.icon("search")
    return table


def page_guard(p: Principal | None, perm: Perm | None = None) -> bool:
    """Return True if the page may render; otherwise redirect and return False."""
    if p is None:
        ui.navigate.to("/login")
        return False
    if perm is not None and not has_permission(p.role, perm):
        with ui.column().classes("w-full items-center p-10"):
            ui.icon("lock", color="negative").classes("text-5xl")
            ui.label("You do not have permission to view this page.").classes("text-lg")
        return False
    return True
