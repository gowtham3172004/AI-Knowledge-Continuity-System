"""Document ingestion: validation, de-duplication, versioning, indexing, knowledge extraction."""
from __future__ import annotations

import asyncio
import hashlib
import re

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.errors import Conflict, NotFound
from app.core.logging import get_logger, redact
from app.database import session_scope
from app.ingestion.chunking import chunk_document, contextual_text
from app.ingestion.loaders import ParsedDocument, load_document
from app.knowledge import decisions as dec
from app.knowledge.classifier import KnowledgeType, classify_document
from app.knowledge.entities import extract_entities, extract_relations
from app.knowledge.llm_extract import extract_tacit_llm
from app.knowledge.tacit import extract_tacit
from app.models import (Chunk, Decision, Document, Entity, KnowledgeItem, Relationship, new_id,
                        utcnow)
from app.retrieval.hybrid import bm25_cache
from app.security.injection import scan
from app.security.rbac import Perm
from app.security.uploads import DOCUMENT_EXTS, validate_upload
from app.services import audit
from app.services.auth import Principal
from app.services.container import Services

log = get_logger(__name__)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class IngestionService:
    def __init__(self, services: Services) -> None:
        self.svc = services

    # ------------------------------------------------------------------ registration
    def register_upload(self, session: Session, principal: Principal, filename: str, data: bytes,
                        *, department: str | None = None) -> Document:
        """Validate, de-duplicate and store the file; returns a ``queued`` Document."""
        principal.require(Perm.CONTRIBUTE)
        v = validate_upload(filename, data, max_bytes=self.svc.settings.max_upload_bytes,
                            allowed=DOCUMENT_EXTS)
        digest = sha256_hex(data)
        dup = session.scalar(select(Document).where(
            Document.org_id == principal.org_id, Document.sha256 == digest,
            Document.is_current.is_(True), Document.status.in_(["queued", "processing", "indexed"])))
        if dup:
            raise Conflict(f"This file was already uploaded as “{dup.original_name}”.",
                           details={"document_id": dup.id})
        previous = session.scalar(select(Document).where(
            Document.org_id == principal.org_id, Document.original_name == v.original_name,
            Document.is_current.is_(True)).order_by(Document.version.desc()))
        key = self.svc.storage.put(principal.org_id, v.storage_name, data)
        doc = Document(
            org_id=principal.org_id, owner_id=principal.user_id,
            group_id=previous.group_id if previous else new_id(),
            version=(previous.version + 1) if previous else 1,
            original_name=v.original_name, storage_key=key, file_type=v.extension.lstrip("."),
            size_bytes=v.size, sha256=digest, status="queued", department=department)
        session.add(doc)
        session.flush()
        audit.record(session, action="document.upload", org_id=principal.org_id,
                     user_id=principal.user_id, target_type="document", target_id=doc.id,
                     details={"name": v.original_name, "version": doc.version})
        return doc

    # -------------------------------------------------------------------- processing
    async def process(self, document_id: str) -> None:
        """Index one document. Never raises: failures are recorded on the document row."""
        try:
            await self._process(document_id)
        except Exception as e:  # noqa: BLE001 - recorded on the row, logged with traceback
            log.exception("ingestion failed for %s", document_id)
            with session_scope() as s:
                doc = s.get(Document, document_id)
                if doc is not None:
                    doc.status = "failed"
                    doc.error = redact(f"{type(e).__name__}: {e}")[:500]
                    bm25_cache.invalidate(doc.org_id)

    async def _process(self, document_id: str) -> None:
        with session_scope() as s:
            doc = s.get(Document, document_id)
            if doc is None:
                raise NotFound("Document disappeared before processing.")
            doc.status, doc.error = "processing", None
            org_id, key, ext, name = doc.org_id, doc.storage_key, "." + doc.file_type, doc.original_name
            group_id, version, department = doc.group_id, doc.version, doc.department or ""

        data = await asyncio.to_thread(self.svc.storage.get, org_id, key)
        parsed: ParsedDocument = await asyncio.to_thread(load_document, ext, data)
        text = parsed.text
        cls = classify_document(name, text)
        flags = scan(text)
        source_date = dec.parse_date("\n".join(re.findall(r"(?im)^\s*(?:date|last updated|updated|published)\s*:\s*(.+)$", text)[:3]) or text[:600])
        s_cfg = self.svc.settings
        chunks = chunk_document(parsed, chunk_size=s_cfg.CHUNK_SIZE, overlap=s_cfg.CHUNK_OVERLAP)
        if not chunks:
            raise ValueError("Document produced no indexable chunks.")
        # Contextual chunk headers: the embedding sees "document title > section" + text, so a chunk that only
        # says "Senior Backend Engineer" still carries the topic of its document. Stored text stays clean.
        embed_inputs = [contextual_text(name, c.section, c.text) for c in chunks]
        vectors = await asyncio.to_thread(self.svc.embedder.embed_documents, embed_inputs)

        decisions = dec.parse_decisions(
            text, fallback_title=name, allow_whole_document=cls.knowledge_type is KnowledgeType.DECISION)
        tacit = extract_tacit(
            text, default_kind="lesson" if cls.knowledge_type is KnowledgeType.TACIT else None)
        llm_items = []
        if self.svc.gateway.is_configured() and (cls.knowledge_type is not KnowledgeType.DECISION):
            llm_items = await extract_tacit_llm(self.svc.gateway, text, name)
        entities = extract_entities(text)
        relations = extract_relations(text)

        chunk_ids = [new_id() for _ in chunks]
        ktype = cls.knowledge_type.value
        with session_scope() as s:
            doc = s.get(Document, document_id)
            assert doc is not None
            old_ids = list(s.scalars(select(Document.id).where(
                Document.org_id == org_id, Document.group_id == group_id,
                Document.version < version, Document.is_current.is_(True))))
            self._purge_derived(s, org_id, document_id)
            for i, c in enumerate(chunks):
                s.add(Chunk(id=chunk_ids[i], org_id=org_id, document_id=document_id, ordinal=c.ordinal,
                            text=c.text, page=c.page, section=c.section, knowledge_type=ktype,
                            char_start=c.char_start, char_end=c.char_end))
            doc.knowledge_type = ktype
            doc.classification_signals = cls.as_dict()
            doc.chunk_count, doc.char_count = len(chunks), len(text)
            doc.injection_flags = flags
            doc.source_date = source_date
            self._store_knowledge(s, org_id, document_id, tacit, llm_items, decisions, entities, relations)
            s.flush()

        ts = (source_date or utcnow()).timestamp()
        payloads = [
            (chunk_ids[i], vectors[i], {
                "document_id": document_id, "knowledge_type": ktype, "department": department,
                "doc_date_ts": ts, "version": version, "ordinal": chunks[i].ordinal})
            for i in range(len(chunks))
        ]
        await asyncio.to_thread(self.svc.vectors.delete_document, org_id, document_id)  # reprocess: drop stale vectors
        await asyncio.to_thread(self.svc.vectors.upsert, org_id, payloads)

        with session_scope() as s:
            doc = s.get(Document, document_id)
            assert doc is not None
            doc.status, doc.indexed_at = "indexed", utcnow()
            for old_id in old_ids:  # supersede older versions only after the new one is searchable
                old = s.get(Document, old_id)
                if old:
                    old.is_current, old.status = False, "superseded"
                    self._purge_derived(s, org_id, old_id)
        for old_id in old_ids:
            await asyncio.to_thread(self.svc.vectors.delete_document, org_id, old_id)
        bm25_cache.invalidate(org_id)
        from app.services.gaps import GapService  # local import: avoids a cycle
        await GapService(self.svc).refresh(org_id)
        log.info("indexed document %s (%d chunks, type=%s)", document_id, len(chunks), ktype)

    # ----------------------------------------------------------------------- helpers
    @staticmethod
    def _purge_derived(s: Session, org_id: str, document_id: str) -> None:
        for model in (KnowledgeItem, Decision):
            s.execute(delete(model).where(model.org_id == org_id, model.document_id == document_id))
        s.execute(delete(Relationship).where(Relationship.org_id == org_id,
                                             Relationship.document_id == document_id))
        s.execute(delete(Chunk).where(Chunk.org_id == org_id, Chunk.document_id == document_id))
        for ent in s.scalars(select(Entity).where(Entity.org_id == org_id)):
            if document_id in (ent.document_ids or []):
                ids = [d for d in ent.document_ids if d != document_id]
                ent.document_ids, ent.mention_count = ids, len(ids)
                if not ids:
                    s.delete(ent)

    @staticmethod
    def _store_knowledge(s: Session, org_id, document_id, tacit, llm_items, decisions, entities,
                         relations) -> None:
        seen = set()
        for t in tacit:
            seen.add(t.statement.lower())
            s.add(KnowledgeItem(org_id=org_id, document_id=document_id, kind=t.kind, title=t.title[:300],
                                statement=t.statement, evidence_quote=t.evidence_quote,
                                origin="extracted"))
        for v in llm_items:
            if v.item.statement.lower() in seen:
                continue
            s.add(KnowledgeItem(org_id=org_id, document_id=document_id, kind=v.item.kind,
                                title=v.item.title[:300], statement=v.item.statement,
                                evidence_quote=v.item.evidence_quote, origin=v.origin))
        for d in decisions:
            s.add(Decision(
                org_id=org_id, document_id=document_id, ref=d.ref, title=d.title[:300], decided_on=d.date,
                author=d.author, status=d.status, context=d.context, problem=d.problem,
                alternatives=d.alternatives, selected_solution=d.selected_solution, reasons=d.reasons,
                tradeoffs=d.tradeoffs, consequences=d.consequences, related_documents=d.related_documents,
                origin="extracted", missing_fields=d.missing_fields))
        ent_rows: dict[str, Entity] = {}
        for e in entities:
            key = e.name.lower()
            row = s.scalar(select(Entity).where(Entity.org_id == org_id, Entity.name_key == key,
                                                Entity.type == e.type))
            if row is None:
                row = Entity(org_id=org_id, name=e.name, name_key=key, type=e.type,
                             document_ids=[document_id], mention_count=1)
                s.add(row)
                s.flush()
            elif document_id not in (row.document_ids or []):
                row.document_ids = [*(row.document_ids or []), document_id]
                row.mention_count = len(row.document_ids)
            ent_rows[key] = row
        for r in relations:
            a, b = ent_rows.get(r.source.lower()), ent_rows.get(r.target.lower())
            if a and b:
                s.add(Relationship(org_id=org_id, source_id=a.id, target_id=b.id, relation=r.relation,
                                   document_id=document_id, evidence=r.evidence))

    # ------------------------------------------------------------------------ deletion
    async def delete_document(self, principal: Principal, document_id: str) -> None:
        with session_scope() as s:
            doc = s.scalar(select(Document).where(Document.id == document_id,
                                                  Document.org_id == principal.org_id))
            if doc is None:
                raise NotFound("Document not found.")
            if doc.owner_id != principal.user_id:
                principal.require(Perm.MANAGE_CONTENT)
            else:
                principal.require(Perm.DELETE_OWN)
            org_id, key = doc.org_id, doc.storage_key
            siblings = list(s.scalars(select(Document.id).where(
                Document.org_id == org_id, Document.group_id == doc.group_id)))
            for did in siblings:
                self._purge_derived(s, org_id, did)
            s.execute(delete(Document).where(Document.org_id == org_id, Document.id.in_(siblings)))
            audit.record(s, action="document.delete", org_id=org_id, user_id=principal.user_id,
                         target_type="document", target_id=document_id)
        for did in siblings:
            await asyncio.to_thread(self.svc.vectors.delete_document, org_id, did)
        await asyncio.to_thread(self.svc.storage.delete, org_id, key)
        bm25_cache.invalidate(org_id)
        from app.services.gaps import GapService
        await GapService(self.svc).refresh(org_id)

    def reindex_org(self, org_id: str) -> list[str]:
        """Ids of current documents to (re)process, e.g. after an embedding-model change."""
        with session_scope() as s:
            return list(s.scalars(select(Document.id).where(
                Document.org_id == org_id, Document.is_current.is_(True))))
