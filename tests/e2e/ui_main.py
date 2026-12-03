"""Main file for NiceGUI user-simulation tests (executed by ``nicegui.testing.user_simulation``)."""
from nicegui import ui

from app.ui import register_pages
from tests.e2e.harness import build_world

build_world()
register_pages(force=True)

if __name__ in {"__main__", "__mp_main__"}:
    ui.run(storage_secret="ui-test-secret", show_welcome_message=False)
