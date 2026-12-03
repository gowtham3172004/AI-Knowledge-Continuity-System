"""NiceGUI front-end (Python only). Pages call the same service layer as the REST API."""
from __future__ import annotations

from fastapi import FastAPI
from nicegui import ui

from app.config import Settings

_registered = False


def register_pages(force: bool = False) -> None:
    """Register all @ui.page routes once per process (``force`` re-registers, used by the UI test harness)."""
    global _registered
    if _registered and not force:
        return
    from app.ui.pages import admin, assistant, data, databases, documents, knowledge, overview, public
    for module in (public, overview, assistant, documents, data, databases, knowledge, admin):
        module.register()
    _registered = True


def mount_ui(app: FastAPI, settings: Settings) -> None:
    register_pages()
    ui.run_with(app, storage_secret=settings.SECRET_KEY.get_secret_value(), title=settings.APP_NAME,
                favicon="🧠", dark=None, mount_path="/", show_welcome_message=False,
                reconnect_timeout=10.0)
