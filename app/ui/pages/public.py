"""Landing page, sign-in and registration."""
from __future__ import annotations

from nicegui import ui

from app import __version__
from app.core.errors import AppError
from app.database import session_scope
from app.services import auth
from app.ui.state import current_principal, notify_error, sign_in, svc
from app.ui.theme import setup_head

FEATURES = [
    ("psychology", "Evidence-backed answers", "Hybrid semantic + keyword retrieval, reranking and numbered citations "
     "you can inspect down to the source passage."),
    ("lightbulb", "Tacit knowledge capture", "Lessons, pitfalls and best practices extracted verbatim — AI "
     "interpretation is always labelled separately."),
    ("account_tree", "Decision traceability", "Structured decision records: context, alternatives, reasons, "
     "trade-offs and consequences."),
    ("troubleshoot", "Knowledge-gap radar", "Missing, outdated and conflicting knowledge surfaced with evidence "
     "— not made-up scores."),
    ("table_chart", "CSV & Excel intelligence", "Profile, clean and query spreadsheets with deterministic SQL "
     "(DuckDB) and charts. The LLM never does the math."),
    ("storage", "Live databases", "Read-only PostgreSQL, MySQL and SQLite connections with validated "
     "natural-language-to-SQL and full query history."),
]


def register() -> None:
    @ui.page("/")
    def landing() -> None:
        setup_head()
        ui.dark_mode(True)
        p = current_principal()
        with ui.column().classes("w-full min-h-screen aikcs-hero text-white gap-0"):
            with ui.row().classes("w-full max-w-6xl mx-auto items-center justify-between px-6 py-5"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("hub").classes("text-3xl text-indigo-300")
                    ui.label("AI-KCS").classes("text-xl font-bold")
                with ui.row().classes("gap-2"):
                    if p:
                        ui.button("Open dashboard", on_click=lambda: ui.navigate.to("/dashboard")).props(
                            "unelevated no-caps color=primary")
                    else:
                        ui.button("Sign in", on_click=lambda: ui.navigate.to("/login")).props("flat no-caps color=white")
                        ui.button("Get started", on_click=lambda: ui.navigate.to("/register")).props(
                            "unelevated no-caps color=primary")
            with ui.column().classes("w-full max-w-4xl mx-auto items-center text-center px-6 pt-16 pb-14 gap-5"):
                ui.badge("Organizational memory, with receipts", color="indigo").props("outline").classes("px-3 py-1")
                ui.label("Never lose what your organization knows.").classes(
                    "text-4xl md:text-6xl font-extrabold tracking-tight leading-tight")
                ui.label("Upload documents, connect databases and spreadsheets, and ask questions in plain language. "
                         "AI-KCS preserves decisions and hard-won experience — and tells you exactly where every "
                         "answer came from.").classes("text-lg text-slate-300 max-w-2xl")
                with ui.row().classes("gap-3 mt-2"):
                    ui.button("Start free", on_click=lambda: ui.navigate.to("/register" if not p else "/dashboard")).props(
                        "unelevated no-caps size=lg color=primary")
                    ui.button("Sign in", on_click=lambda: ui.navigate.to("/login")).props(
                        "outline no-caps size=lg color=white")
            with ui.element("div").classes("w-full max-w-6xl mx-auto px-6 pb-16 grid gap-4 md:grid-cols-3"):
                for icon, title, text in FEATURES:
                    with ui.card().classes("aikcs-card bg-slate-900/60 text-white p-5 gap-2").props("flat bordered"):
                        ui.icon(icon).classes("text-3xl text-indigo-300")
                        ui.label(title).classes("text-lg font-semibold")
                        ui.label(text).classes("text-sm text-slate-300")
            with ui.row().classes("w-full max-w-6xl mx-auto px-6 pb-10 text-xs text-slate-400 justify-between"):
                ui.label(f"AI Knowledge Continuity System · v{__version__}")
                ui.label("Your data stays in your deployment. API keys never leave the server.")

    @ui.page("/login")
    def login_page() -> None:
        setup_head()
        if current_principal():
            ui.navigate.to("/dashboard")
            return
        with ui.column().classes("w-full min-h-screen items-center justify-center bg-slate-50 dark:bg-slate-950 p-4"):
            with ui.card().classes("aikcs-card w-full max-w-sm p-8 gap-3").props("flat bordered"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("hub", color="primary").classes("text-3xl")
                    ui.label("Welcome back").classes("text-2xl font-bold")
                ui.label("Sign in to your workspace").classes("text-sm text-slate-500 -mt-2")
                email = ui.input("Email").props("outlined dense autofocus").classes("w-full").mark("login-email")
                pw = ui.input("Password", password=True, password_toggle_button=True).props("outlined dense").classes(
                    "w-full").mark("login-password")
                err = ui.label().classes("text-sm text-red-500")

                def submit() -> None:
                    err.text = ""
                    try:
                        sign_in(email.value or "", pw.value or "")
                    except AppError as e:
                        err.text = e.message
                        return
                    except Exception as e:  # noqa: BLE001
                        notify_error(e)
                        return
                    ui.navigate.to("/dashboard")

                pw.on("keydown.enter", lambda _: submit())
                ui.button("Sign in", on_click=submit).props("unelevated no-caps color=primary").classes(
                    "w-full").mark("login-submit")
                with ui.row().classes("text-sm gap-1"):
                    ui.label("New here?").classes("text-slate-500")
                    ui.link("Create an account", "/register")

    @ui.page("/register")
    def register_page() -> None:
        setup_head()
        s = svc().settings
        with ui.column().classes("w-full min-h-screen items-center justify-center bg-slate-50 dark:bg-slate-950 p-4"):
            with ui.card().classes("aikcs-card w-full max-w-md p-8 gap-3").props("flat bordered"):
                ui.label("Create your workspace").classes("text-2xl font-bold")
                ui.label("You become the owner of a new organization and can invite teammates.").classes(
                    "text-sm text-slate-500 -mt-2")
                if not s.ALLOW_REGISTRATION:
                    ui.label("Self-registration is disabled on this deployment. Ask an administrator for an account.").classes(
                        "text-sm text-amber-600")
                org = ui.input("Organization name").props("outlined dense").classes("w-full").mark("reg-org")
                name = ui.input("Your name").props("outlined dense").classes("w-full").mark("reg-name")
                email = ui.input("Work email").props("outlined dense").classes("w-full").mark("reg-email")
                pw = ui.input("Password", password=True, password_toggle_button=True).props("outlined dense").classes(
                    "w-full").mark("reg-password")
                ui.label("At least 10 characters, mixing letters with digits or symbols.").classes("text-xs text-slate-400 -mt-2")
                err = ui.label().classes("text-sm text-red-500")

                def submit() -> None:
                    err.text = ""
                    try:
                        with session_scope() as db:
                            auth.register(db, email=email.value or "", password=pw.value or "",
                                          full_name=name.value or "", org_name=org.value or "", settings=s)
                        sign_in(email.value, pw.value)
                    except AppError as e:
                        err.text = e.message
                        return
                    except Exception as e:  # noqa: BLE001
                        notify_error(e)
                        return
                    ui.notify("Workspace created", type="positive")
                    ui.navigate.to("/dashboard")

                ui.button("Create workspace", on_click=submit).props("unelevated no-caps color=primary").classes(
                    "w-full").mark("reg-submit")
                with ui.row().classes("text-sm gap-1"):
                    ui.label("Already have an account?").classes("text-slate-500")
                    ui.link("Sign in", "/login")


