"""Application factory: FastAPI API + NiceGUI front-end in a single process."""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import __version__
from app.api import auth as auth_api
from app.api import data as data_api
from app.api import documents as documents_api
from app.api import knowledge as knowledge_api
from app.api import query as query_api
from app.api import system as system_api
from app.api.deps import client_ip
from app.config import Settings, get_settings
from app.config.checks import config_issues
from app.core.errors import AppError, RateLimited
from app.core.logging import get_logger, setup_logging
from app.database import init_engine
from app.database.migrate import upgrade_to_head
from app.services.container import Services, build_services, set_services
from app.workers.ingest_worker import IngestWorker

log = get_logger(__name__)
API_PREFIX = "/api/v1"


def create_app(settings: Settings | None = None, *, services: Services | None = None,
               start_worker: bool = True, mount_ui: bool | None = None, migrate: bool | None = None) -> FastAPI:
    s = settings or get_settings()
    setup_logging(s.LOG_LEVEL)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        do_migrate = s.AUTO_MIGRATE if migrate is None else migrate
        init_engine(s, create_tables=False)
        if do_migrate:
            upgrade_to_head(s)
            init_engine(s, create_tables=False)
        svc = services or build_services(s)
        set_services(svc)
        app.state.services = svc
        app.state.trust_proxy = s.TRUST_PROXY_HEADERS
        worker = None
        if start_worker:
            worker = IngestWorker(svc)
            await worker.start()
        app.state.worker = worker
        svc.worker = worker
        log.info("AI-KCS %s started (env=%s)", __version__, s.APP_ENV)
        for issue in config_issues(s, llm_configured=svc.gateway.is_configured()):
            log.log(logging.WARNING if issue.level == "warning" else logging.INFO, "config [%s] %s", issue.code, issue.message)
        try:
            yield
        finally:
            qa = getattr(svc, "qa", None)
            if qa is not None:  # let pending conversation summaries finish (bounded) before the gateway closes
                try:
                    await asyncio.wait_for(qa.drain(), timeout=10)
                except (asyncio.TimeoutError, Exception):  # noqa: BLE001 - shutdown must not hang or raise
                    log.warning("pending background tasks were abandoned at shutdown")
            if worker:
                await worker.stop()
            await svc.gateway.aclose()

    app = FastAPI(title=s.APP_NAME, version=__version__, lifespan=lifespan,
                  docs_url=f"{API_PREFIX}/docs", redoc_url=None, openapi_url=f"{API_PREFIX}/openapi.json")
    app.state.trust_proxy = s.TRUST_PROXY_HEADERS

    if s.cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=s.cors_origins, allow_credentials=False,
                           allow_methods=["GET", "POST", "PATCH", "DELETE"], allow_headers=["Authorization", "Content-Type"])

    @app.middleware("http")
    async def api_guard(request: Request, call_next):
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        path = request.url.path
        if path.startswith(API_PREFIX) and path not in (f"{API_PREFIX}/health", f"{API_PREFIX}/ready"):
            svc = getattr(request.app.state, "services", None)
            if svc is not None:
                try:
                    svc.limiter_api.check(f"api:{client_ip(request)}")
                except RateLimited as e:
                    return JSONResponse({"error": {"code": e.code, "message": e.message, "details": e.details}},
                                        status_code=429, headers={"Retry-After": str(int(e.details.get("retry_after_seconds", 60)) or 1)})
            cl = request.headers.get("content-length")
            if cl and cl.isdigit() and int(cl) > s.max_upload_bytes + 1_048_576:
                return JSONResponse({"error": {"code": "payload_too_large", "message": "Request body too large."}},
                                    status_code=413)
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "DENY"
        if path.startswith(API_PREFIX):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(AppError)
    async def app_error(_: Request, exc: AppError) -> JSONResponse:
        headers = {}
        if isinstance(exc, RateLimited):
            headers["Retry-After"] = str(int(exc.details.get("retry_after_seconds", 60)) or 1)
        return JSONResponse({"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
                            status_code=exc.status_code, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        errs = [{"field": ".".join(str(x) for x in e["loc"] if x != "body"), "message": e["msg"]} for e in exc.errors()]
        return JSONResponse({"error": {"code": "validation_failed", "message": "Invalid request.",
                                       "details": {"errors": errs}}}, status_code=422)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse({"error": {"code": "internal_error", "message": "An unexpected error occurred."}},
                            status_code=500)  # no exception text/type leaked to clients

    for r in (system_api.router, auth_api.router, documents_api.router, query_api.router,
              knowledge_api.router, data_api.router):
        app.include_router(r, prefix=API_PREFIX)

    if (s.ENABLE_UI if mount_ui is None else mount_ui):
        # NiceGUI keeps per-browser session storage on disk; default is ./.nicegui (not writable in a container).
        os.environ.setdefault("NICEGUI_STORAGE_PATH", str(s.DATA_DIR / ".nicegui"))
        from app.ui import mount_ui as _mount
        _mount(app, s)
    return app


def get_app() -> FastAPI:  # uvicorn --factory app.main:get_app
    return create_app()
