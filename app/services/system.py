"""System health, readiness and operational status (no secrets in any output)."""
from __future__ import annotations

import time
from datetime import timedelta

from sqlalchemy import case, func, select

from app import __version__
from app.database import ping_database, session_scope
from app.config.checks import config_issues
from app.models import Chunk, Document, LLMUsage, utcnow
from app.security.rbac import Perm
from app.services import audit
from app.services.auth import Principal
from app.services.container import Services

_STARTED = time.time()


class SystemService:
    def __init__(self, services: Services, worker=None) -> None:
        self.svc = services
        self.worker = worker

    def readiness(self) -> dict:
        checks: dict[str, dict] = {}
        try:
            ping_database()
            checks["database"] = {"ok": True}
        except Exception as e:  # noqa: BLE001
            checks["database"] = {"ok": False, "error": type(e).__name__}
        ok_vec = self.svc.vectors.healthy()
        checks["vector_store"] = {"ok": ok_vec}
        return {"ready": all(c["ok"] for c in checks.values()), "checks": checks}

    def index_health(self, org_id: str) -> dict:
        """Compare the SQL chunk table with the vector index. A mismatch means vectors were lost (e.g. an expired free
        Qdrant cluster) or the embedding model changed — documents then need re-indexing."""
        with session_scope() as db:
            sql_chunks = db.scalar(select(func.count()).select_from(Chunk).join(Document, Document.id == Chunk.document_id).where(
                Chunk.org_id == org_id, Document.org_id == org_id, Document.is_current.is_(True),
                Document.status == "indexed")) or 0
            in_flight = db.scalar(select(func.count()).select_from(Document).where(
                Document.org_id == org_id, Document.status.in_(["queued", "processing"]))) or 0
        try:
            vectors: int | None = self.svc.vectors.count(org_id)
        except Exception:  # noqa: BLE001 - vector store unreachable: reported by readiness
            vectors = None
        in_sync = vectors == sql_chunks
        return {"sql_chunks": sql_chunks, "vectors": vectors, "in_sync": in_sync, "indexing_in_progress": in_flight > 0,
                "needs_reindex": vectors is not None and in_flight == 0 and not in_sync}

    def queue_reindex(self, p: Principal) -> list[str]:
        """Mark every current document for re-processing and return their ids (the caller submits them to the worker)."""
        p.require(Perm.MANAGE_SETTINGS)
        with session_scope() as db:
            docs = list(db.scalars(select(Document).where(
                Document.org_id == p.org_id, Document.is_current.is_(True),
                Document.status.in_(["indexed", "failed"]))))
            for d in docs:
                d.status = "queued"
            ids = [d.id for d in docs]
            audit.record(db, action="system.reindex", org_id=p.org_id, user_id=p.user_id, details={"documents": len(ids)})
        return ids

    async def status(self, p: Principal) -> dict:
        p.require(Perm.VIEW_SYSTEM)
        s = self.svc.settings
        with session_scope() as db:
            by_status = dict(db.execute(select(Document.status, func.count()).where(
                Document.org_id == p.org_id).group_by(Document.status)).all())
            failed = [{"id": d.id, "name": d.original_name, "error": d.error, "uploaded_at": d.uploaded_at}
                      for d in db.scalars(select(Document).where(Document.org_id == p.org_id,
                                                                 Document.status == "failed")
                                          .order_by(Document.uploaded_at.desc()).limit(20))]
            since = utcnow() - timedelta(hours=24)
            usage = db.execute(select(LLMUsage.provider, func.count(), func.sum(LLMUsage.prompt_tokens),
                                      func.sum(LLMUsage.completion_tokens), func.avg(LLMUsage.latency_ms),
                                      func.sum(case((LLMUsage.ok.is_(False), 1), else_=0)))
                               .where(LLMUsage.created_at >= since).group_by(LLMUsage.provider)).all()
        try:
            dim = self.svc.embedder.dim
        except Exception as e:  # noqa: BLE001 - e.g. model download failed
            dim = f"unavailable ({type(e).__name__})"
        return {
            "version": __version__, "environment": s.APP_ENV, "uptime_s": round(time.time() - _STARTED),
            "readiness": self.readiness(),
            "storage_backend": s.STORAGE_BACKEND,
            "database": "sqlite" if s.is_sqlite else "postgresql",
            "vector_store": {"mode": "remote" if s.QDRANT_URL else "embedded",
                             "collection": self.svc.vectors.collection},
            "embeddings": {"provider": s.EMBEDDING_PROVIDER, "name": self.svc.embedder.name, "dimensions": dim},
            "llm": await self.svc.gateway.health(),
            "index_health": self.index_health(p.org_id),
            "config_issues": [{"level": i.level, "code": i.code, "message": i.message}
                              for i in config_issues(s, llm_configured=self.svc.gateway.is_configured())],
            "llm_usage_24h": [{"provider": r[0], "calls": r[1], "prompt_tokens": int(r[2] or 0),
                               "completion_tokens": int(r[3] or 0),
                               "avg_latency_ms": round(float(r[4] or 0)), "errors": int(r[5] or 0)} for r in usage],
            "ingestion": {"by_status": by_status, "failed": failed,
                          "worker": self.worker.status() if self.worker else None},
        }
