"""UI helpers: session handling, service access, safe async calls, ingestion submission."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, TypeVar

from nicegui import app, run, ui

from app.core.errors import AppError, AuthenticationError
from app.core.logging import get_logger
from app.database import session_scope
from app.services import auth
from app.services.auth import Principal
from app.services.container import Services, get_services

log = get_logger(__name__)
T = TypeVar("T")


def svc() -> Services:
    return get_services()


def current_principal() -> Principal | None:
    token = app.storage.user.get("token")
    if not token:
        return None
    try:
        with session_scope() as s:
            return auth.authenticate(s, token, svc().settings)
    except AuthenticationError:
        app.storage.user.pop("token", None)
        return None


def sign_in(email: str, password: str) -> Principal:
    with session_scope() as s:
        token, principal = auth.login(s, email=email, password=password, settings=svc().settings)
    app.storage.user["token"] = token
    return principal


def sign_out(p: Principal | None) -> None:
    if p is not None:
        try:
            with session_scope() as s:
                auth.logout(s, p)
        except AppError:
            log.warning("logout failed", exc_info=True)
    app.storage.user.pop("token", None)
    ui.navigate.to("/")


def notify_error(exc: Exception) -> None:
    if isinstance(exc, AppError):
        ui.notify(exc.message, type="negative", position="top", close_button=True)
    else:
        log.exception("unexpected UI error")
        ui.notify("Something went wrong. Please try again.", type="negative", position="top", close_button=True)


async def call(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T | None:
    """Run a blocking service call off the event loop; show a toast on failure and return None."""
    try:
        return await run.io_bound(fn, *args, **kwargs)
    except Exception as e:  # noqa: BLE001 - surfaced to the user
        notify_error(e)
        return None


async def acall(coro) -> Any:
    """Await an async service call; show a toast on failure and return None."""
    try:
        return await coro
    except Exception as e:  # noqa: BLE001
        notify_error(e)
        return None


def submit_ingestion(document_id: str) -> None:
    s = svc()
    if s.worker is not None:
        s.worker.submit(document_id)
    else:  # no worker (tests/scripts): process in the background of this loop
        from app.ingestion.pipeline import IngestionService
        asyncio.create_task(IngestionService(s).process(document_id))


def fmt_dt(dt) -> str:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else "—"


def fmt_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return str(n)
