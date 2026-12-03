"""Knowledge-gap service: runs detectors, de-duplicates findings, tracks status."""
from __future__ import annotations

import asyncio
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import NotFound
from app.database import session_scope
from app.knowledge import gaps as g
from app.models import Chunk, Decision, Document, Entity, KnowledgeGap, utcnow
from app.security.rbac import Perm
from app.services import audit
from app.services.auth import Principal
from app.services.container import Services


class GapService:
    def __init__(self, services: Services) -> None:
        self.svc = services

    # --------------------------------------------------------------- detection run
    async def refresh(self, org_id: str) -> dict[str, int]:
        return await asyncio.to_thread(self._refresh_sync, org_id)

    def _refresh_sync(self, org_id: str) -> dict[str, int]:
        now = utcnow()
        with session_scope() as s:
            docs = list(s.scalars(select(Document).where(
                Document.org_id == org_id, Document.is_current.is_(True), Document.status == "indexed")))
            doc_info = [{"id": d.id, "name": d.original_name, "source_date": d.source_date,
                         "uploaded_at": d.uploaded_at} for d in docs]
            texts: dict[str, str] = {}
            for d in docs:
                rows = s.scalars(select(Chunk.text).where(Chunk.org_id == org_id, Chunk.document_id == d.id)
                                 .order_by(Chunk.ordinal))
                texts[d.id] = "\n".join(rows)
            decisions = [{"id": x.id, "title": x.title, "missing_fields": x.missing_fields or [],
                          "document_id": x.document_id}
                         for x in s.scalars(select(Decision).where(Decision.org_id == org_id))]
            people = [{"name": e.name, "document_ids": e.document_ids or []}
                      for e in s.scalars(select(Entity).where(Entity.org_id == org_id, Entity.type == "person"))]

            found: list[g.GapCandidate] = []
            found += g.detect_outdated(doc_info, now=now, stale_days=self.svc.settings.STALE_DOCUMENT_DAYS)
            found += g.detect_missing_decision_context(decisions)
            found += g.detect_key_person_dependencies(people)
            for d in docs:
                found += g.detect_assumptions(d.id, d.original_name, texts[d.id])
                found += g.detect_placeholders(d.id, d.original_name, texts[d.id])
            found += g.detect_numeric_conflicts(
                [{"id": d.id, "name": d.original_name, "text": texts[d.id]} for d in docs])
            return self._sync(s, org_id, found, now)

    def _sync(self, s: Session, org_id: str, found: list[g.GapCandidate], now: datetime) -> dict[str, int]:
        existing = {x.fingerprint: x for x in s.scalars(select(KnowledgeGap).where(
            KnowledgeGap.org_id == org_id, KnowledgeGap.detected_by == "rule"))}
        seen: set[str] = set()
        created = updated = auto_resolved = 0
        for c in found:
            fp = c.fingerprint
            if fp in seen:
                continue
            seen.add(fp)
            row = existing.get(fp)
            if row is None:
                s.add(KnowledgeGap(org_id=org_id, kind=c.kind, title=c.title[:300], description=c.description,
                                   severity=c.severity, evidence=c.evidence, document_ids=c.document_ids,
                                   fingerprint=fp, detected_by="rule"))
                created += 1
            elif row.status == "open":
                row.description, row.severity, row.evidence = c.description, c.severity, c.evidence
                row.document_ids = c.document_ids
                updated += 1
            # resolved/dismissed rows are left alone: a human decided
        for fp, row in existing.items():  # condition disappeared (doc updated/deleted) -> auto-resolve
            if fp not in seen and row.status == "open":
                row.status, row.resolved_at = "resolved", now
                auto_resolved += 1
        return {"created": created, "updated": updated, "auto_resolved": auto_resolved}

    # --------------------------------------------------------------- answer feedback
    def record_feedback_gap(self, org_id: str, question: str, *, comment: str = "", answer_excerpt: str = "") -> None:
        """A user marked an answer as unhelpful: surface it on the gap dashboard (re-opened if asked again)."""
        norm = g.normalize_question(question) or "unknown question"
        cand = g.GapCandidate(
            "answer_feedback", f"Answer marked unhelpful: {question[:150] or 'unknown question'}",
            comment.strip() or "A user marked the answer to this question as unhelpful or wrong.", "medium",
            {"question": question[:500], "comment": comment[:1000], "answer_excerpt": answer_excerpt[:400],
             "fingerprint_key": norm}, detected_by="feedback")
        with session_scope() as s:
            row = s.scalar(select(KnowledgeGap).where(KnowledgeGap.org_id == org_id,
                                                      KnowledgeGap.fingerprint == cand.fingerprint))
            if row is None:
                s.add(KnowledgeGap(org_id=org_id, kind=cand.kind, title=cand.title[:300], description=cand.description,
                                   severity=cand.severity, evidence=cand.evidence, fingerprint=cand.fingerprint,
                                   detected_by="feedback"))
            else:
                row.occurrences += 1
                row.description = cand.description
                if row.status != "open":
                    row.status, row.resolved_at = "open", None

    # ----------------------------------------------------------- unanswered questions
    def record_unanswered(self, org_id: str, question: str, evidence: dict) -> None:
        norm = g.normalize_question(question)
        if not norm:
            return
        cand = g.GapCandidate("unanswered_question", f"Unanswered: {question[:200]}",
                              "The knowledge base did not contain enough evidence to answer this question.",
                              "medium", {**evidence, "question": question[:500], "fingerprint_key": norm},
                              detected_by="query")
        with session_scope() as s:
            row = s.scalar(select(KnowledgeGap).where(KnowledgeGap.org_id == org_id,
                                                      KnowledgeGap.fingerprint == cand.fingerprint))
            if row is None:
                s.add(KnowledgeGap(org_id=org_id, kind=cand.kind, title=cand.title[:300],
                                   description=cand.description, severity=cand.severity,
                                   evidence=cand.evidence, fingerprint=cand.fingerprint, detected_by="query"))
            else:
                row.occurrences += 1
                if row.occurrences >= 3 and row.severity == "medium":
                    row.severity = "high"  # repeatedly asked and still unanswered
                if row.status != "open":
                    row.status, row.resolved_at = "open", None  # asked again -> re-open

    # ------------------------------------------------------------------ query/update
    def list(self, principal: Principal, *, status: str | None = "open", kind: str | None = None) -> list[KnowledgeGap]:
        principal.require(Perm.QUERY)
        with session_scope() as s:
            q = select(KnowledgeGap).where(KnowledgeGap.org_id == principal.org_id)
            if status:
                q = q.where(KnowledgeGap.status == status)
            if kind:
                q = q.where(KnowledgeGap.kind == kind)
            return list(s.scalars(q.order_by(KnowledgeGap.created_at.desc())))

    def stats(self, principal: Principal) -> dict:
        principal.require(Perm.QUERY)
        with session_scope() as s:
            rows = s.execute(select(KnowledgeGap.kind, KnowledgeGap.severity, KnowledgeGap.status,
                                    func.count()).where(KnowledgeGap.org_id == principal.org_id)
                             .group_by(KnowledgeGap.kind, KnowledgeGap.severity, KnowledgeGap.status)).all()
        out = {"open": 0, "resolved": 0, "by_kind": {}, "by_severity": {}}
        for kind, sev, status, n in rows:
            if status == "open":
                out["open"] += n
                out["by_kind"][kind] = out["by_kind"].get(kind, 0) + n
                out["by_severity"][sev] = out["by_severity"].get(sev, 0) + n
            else:
                out["resolved"] += n
        return out

    def set_status(self, principal: Principal, gap_id: str, status: str) -> None:
        principal.require(Perm.MANAGE_CONTENT)
        with session_scope() as s:
            row = s.scalar(select(KnowledgeGap).where(KnowledgeGap.id == gap_id,
                                                      KnowledgeGap.org_id == principal.org_id))
            if row is None:
                raise NotFound("Gap not found.")
            row.status = status
            row.resolved_at = utcnow() if status != "open" else None
            row.resolved_by = principal.user_id if status != "open" else None
            audit.record(s, action=f"gap.{status}", org_id=principal.org_id, user_id=principal.user_id,
                         target_type="gap", target_id=gap_id)
