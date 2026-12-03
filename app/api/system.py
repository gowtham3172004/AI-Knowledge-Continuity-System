from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

from app import __version__
from app.api.deps import principal_dep, services_dep
from app.database import session_scope
from app.models import AuditLog
from app.schemas.out import iso
from app.security.rbac import Perm
from app.services.auth import Principal
from app.services.container import Services
from app.services.system import SystemService

router = APIRouter(tags=["system"])


@router.get("/health")
def health() -> dict:
    """Liveness: the process is up. Never touches dependencies."""
    return {"status": "ok", "version": __version__}


@router.get("/ready")
def ready(request: Request, svc: Services = Depends(services_dep)) -> JSONResponse:
    """Readiness: database and vector store respond. 503 when not."""
    r = SystemService(svc, getattr(request.app.state, "worker", None)).readiness()
    return JSONResponse(r, status_code=200 if r["ready"] else 503)


@router.get("/system/status")
async def status(request: Request, p: Principal = Depends(principal_dep),
                 svc: Services = Depends(services_dep)) -> dict:
    return await SystemService(svc, getattr(request.app.state, "worker", None)).status(p)


@router.post("/system/reindex", status_code=202)
async def reindex(request: Request, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    """Re-process every current document (re-embed and re-index). Use after changing the embedding model or if the vector
    index was lost. Owners only."""
    system = SystemService(svc, getattr(request.app.state, "worker", None))
    ids = system.queue_reindex(p)
    worker = getattr(request.app.state, "worker", None)
    if worker is not None:
        for doc_id in ids:
            worker.submit(doc_id)
    else:
        from app.ingestion.pipeline import IngestionService
        ing = IngestionService(svc)
        for doc_id in ids:
            await ing.process(doc_id)
    return {"queued": len(ids)}


@router.get("/system/audit")
def audit_log(limit: int = 100, p: Principal = Depends(principal_dep)) -> list[dict]:
    p.require(Perm.VIEW_AUDIT)
    with session_scope() as s:
        rows = s.scalars(select(AuditLog).where(AuditLog.org_id == p.org_id)
                         .order_by(AuditLog.created_at.desc()).limit(min(max(limit, 1), 500)))
        return [{"id": a.id, "action": a.action, "user_id": a.user_id, "target_type": a.target_type,
                 "target_id": a.target_id, "ip": a.ip, "details": a.details, "created_at": iso(a.created_at)}
                for a in rows]
