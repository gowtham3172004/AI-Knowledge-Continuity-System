"""Document listing, preview, download and management (tenant-scoped)."""
from __future__ import annotations

from sqlalchemy import func, select

from app.core.errors import NotFound
from app.database import session_scope
from app.models import Chunk, Document, KnowledgeItem
from app.security.rbac import Perm
from app.services import audit
from app.services.auth import Principal
from app.services.container import Services


class DocumentService:
    def __init__(self, services: Services) -> None:
        self.svc = services

    def list(self, p: Principal, *, search: str | None = None, status: str | None = None,
             knowledge_type: str | None = None, include_history: bool = False) -> list[Document]:
        p.require(Perm.QUERY)
        with session_scope() as s:
            q = select(Document).where(Document.org_id == p.org_id)
            if not include_history:
                q = q.where(Document.is_current.is_(True))
            if status:
                q = q.where(Document.status == status)
            if knowledge_type:
                q = q.where(Document.knowledge_type == knowledge_type)
            if search:
                q = q.where(func.lower(Document.original_name).contains(search.lower()))
            return list(s.scalars(q.order_by(Document.uploaded_at.desc())))

    def get(self, p: Principal, doc_id: str) -> Document:
        p.require(Perm.QUERY)
        with session_scope() as s:
            d = s.scalar(select(Document).where(Document.id == doc_id, Document.org_id == p.org_id))
            if d is None:
                raise NotFound("Document not found.")
            return d

    def versions(self, p: Principal, doc_id: str) -> list[Document]:
        d = self.get(p, doc_id)
        with session_scope() as s:
            return list(s.scalars(select(Document).where(
                Document.org_id == p.org_id, Document.group_id == d.group_id).order_by(Document.version.desc())))

    def preview(self, p: Principal, doc_id: str, *, max_chunks: int = 40) -> dict:
        d = self.get(p, doc_id)
        with session_scope() as s:
            chunks = list(s.scalars(select(Chunk).where(Chunk.org_id == p.org_id, Chunk.document_id == d.id)
                                    .order_by(Chunk.ordinal).limit(max_chunks)))
            items = list(s.scalars(select(KnowledgeItem).where(KnowledgeItem.org_id == p.org_id,
                                                               KnowledgeItem.document_id == d.id)))
        return {"document": d, "chunks": [{"id": c.id, "ordinal": c.ordinal, "page": c.page,
                                           "section": c.section, "text": c.text} for c in chunks],
                "knowledge_items": [{"kind": i.kind, "statement": i.statement, "origin": i.origin} for i in items]}

    def download(self, p: Principal, doc_id: str) -> tuple[str, bytes]:
        d = self.get(p, doc_id)
        data = self.svc.storage.get(p.org_id, d.storage_key)
        with session_scope() as s:
            audit.record(s, action="document.download", org_id=p.org_id, user_id=p.user_id,
                         target_type="document", target_id=d.id)
        return d.original_name, data

    def stats(self, p: Principal) -> dict:
        p.require(Perm.QUERY)
        with session_scope() as s:
            rows = s.execute(select(Document.status, Document.knowledge_type, func.count(), func.sum(Document.chunk_count))
                             .where(Document.org_id == p.org_id, Document.is_current.is_(True))
                             .group_by(Document.status, Document.knowledge_type)).all()
        out = {"documents": 0, "chunks": 0, "by_status": {}, "by_type": {}}
        for status, ktype, n, chunks in rows:
            out["documents"] += n
            out["chunks"] += int(chunks or 0)
            out["by_status"][status] = out["by_status"].get(status, 0) + n
            if status == "indexed":
                out["by_type"][ktype or "explicit"] = out["by_type"].get(ktype or "explicit", 0) + n
        return out
