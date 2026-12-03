"""Grounded guidance for the assistant: what the knowledge base contains, conversation starters, follow-up ideas.

Everything here is derived from stored records (documents, decisions, tacit items, entities, section headings), and every
suggestion is *verified by running it through retrieval* before it is offered, so a suggestion never leads to a dead end.
"""
from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import Callable

from sqlalchemy import func, select

from app.database import session_scope
from app.models import Chunk, Dataset, Decision, Document, Entity, KnowledgeItem
from app.retrieval.hybrid import tokenize
from app.services.container import Services

_SKIP_SECTIONS = re.compile(r"^(date|author|status|context|decision|rationale|trade-?offs?|outcome|table of contents|overview)\b", re.I)
_STARTER_TTL = 600.0


def _short(title: str, n: int = 70) -> str:
    t = re.sub(r"^(decision|adr[- ]?\d*)\s*[:\-–]\s*", "", title.strip(), flags=re.I)
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def _title(name: str) -> str:
    return re.sub(r"[_\-.]+", " ", re.sub(r"\.[A-Za-z0-9]{1,5}$", "", name)).strip()


class ConversationHelper:
    def __init__(self, services: Services, answerable: Callable[[str, str], bool] | None = None) -> None:
        self.svc = services
        self.answerable = answerable          # (org_id, question) -> can the knowledge base answer this?
        self._starter_cache: dict[str, tuple[tuple, float, list[str]]] = {}

    def _keep_answerable(self, org_id: str, candidates: list[str], limit: int) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for q in candidates:
            if q in seen:
                continue
            seen.add(q)
            if self.answerable is None or self.answerable(org_id, q):
                out.append(q)
                if len(out) >= limit:
                    break
        return out

    # ----------------------------------------------------------------------------- inventory
    def inventory(self, org_id: str) -> dict:
        with session_scope() as s:
            docs = list(s.scalars(select(Document).where(
                Document.org_id == org_id, Document.is_current.is_(True), Document.status == "indexed")
                .order_by(Document.uploaded_at.desc())))
            by_type = Counter((d.knowledge_type or "explicit") for d in docs)
            n_decisions = s.scalar(select(func.count()).select_from(Decision).where(Decision.org_id == org_id)) or 0
            # most complete records first (fewest missing fields), at most one per document, then fill up
            rows = sorted(s.execute(select(Decision.title, Decision.document_id, Decision.missing_fields)
                                    .where(Decision.org_id == org_id)).all(), key=lambda r: len(r[2] or []))
            seen_docs: set[str | None] = set()
            first = [r for r in rows if not (r[1] in seen_docs or seen_docs.add(r[1]))]
            titles = [_short(r[0]) for r in (first + [r for r in rows if r not in first])[:6]]
            kinds = dict(s.execute(select(KnowledgeItem.kind, func.count()).where(KnowledgeItem.org_id == org_id)
                                   .group_by(KnowledgeItem.kind)).all())
            n_datasets = s.scalar(select(func.count()).select_from(Dataset).where(Dataset.org_id == org_id)) or 0
        return {"documents": len(docs), "by_type": dict(by_type), "doc_names": [d.original_name for d in docs[:8]],
                "decisions": n_decisions, "decision_titles": titles, "tacit": sum(kinds.values()),
                "tacit_kinds": kinds, "datasets": n_datasets}

    # ------------------------------------------------------------------------------- starters
    def starters(self, org_id: str, limit: int = 6) -> list[str]:
        """Questions the knowledge base can really answer (verified), for an empty chat or after a dead end."""
        inv = self.inventory(org_id)
        if not inv["documents"]:
            return []
        signature = (inv["documents"], inv["decisions"], inv["tacit"], tuple(inv["doc_names"][:3]))
        cached = self._starter_cache.get(org_id)
        if cached and cached[0] == signature and cached[1] > time.monotonic():
            return list(cached[2][:limit])
        cands = [f"Walk me through the decision: {t}" for t in inv["decision_titles"][:3]]
        kinds = inv["tacit_kinds"]
        if kinds.get("mistake"):
            cands.append("What common mistakes or pitfalls are documented?")
        if kinds.get("troubleshooting"):
            cands.append("Are there troubleshooting tips I should know about?")
        with session_scope() as s:
            tacit_docs = {d.id: d.original_name for d in s.scalars(select(Document).where(
                Document.org_id == org_id, Document.is_current.is_(True), Document.status == "indexed",
                Document.knowledge_type == "tacit"))}
            sections: list[tuple[str, str]] = []
            if tacit_docs:
                for doc_id, section in s.execute(select(Chunk.document_id, Chunk.section).where(
                        Chunk.org_id == org_id, Chunk.document_id.in_(list(tacit_docs)), Chunk.section.is_not(None))
                        .order_by(Chunk.document_id, Chunk.ordinal)).all():
                    clean = (section or "").strip().rstrip(":").strip()
                    if 3 < len(clean) <= 50 and not _SKIP_SECTIONS.match(clean) and (tacit_docs[doc_id], clean) not in sections:
                        sections.append((tacit_docs[doc_id], clean))
            ents = [e for e in s.scalars(select(Entity).where(Entity.org_id == org_id, Entity.type == "technology")
                                         .order_by(Entity.mention_count.desc()).limit(3)) if len(e.document_ids or []) >= 2]
        for doc_name, section in sections[:6]:
            cands.append(f"What does {_title(doc_name)} say about {section.lower()}?")
        if ents:
            cands.append(f"What do we know about {ents[0].name}?")
        if kinds.get("best_practice"):
            cands.append("What best practices should a newcomer know?")
        out = self._keep_answerable(org_id, cands, limit - 1)
        out.append("What's in the knowledge base?")
        self._starter_cache[org_id] = (signature, time.monotonic() + _STARTER_TTL, out)
        return out[:limit]

    # ----------------------------------------------------------------------------- follow-ups
    def followup_candidates(self, org_id: str, document_ids: list[str], asked: str, limit: int = 8) -> list[str]:
        """Possible next questions derived from the cited documents' stored records, each verified answerable by retrieval.

        This is a *pool*: choosing which ones are worth offering (and skipping what the conversation already covered) is
        done by the LLM in ``QAService.suggest`` using the conversation context.
        """
        if not document_ids:
            return []
        ids = list(dict.fromkeys(document_ids))
        out: list[str] = []
        with session_scope() as s:
            decs = list(s.scalars(select(Decision).where(Decision.org_id == org_id, Decision.document_id.in_(ids)).limit(8)))
            if decs:
                q_tokens = set(tokenize(asked))
                best = max(decs, key=lambda d: len(q_tokens & set(tokenize(d.title))))
                label = f"the “{_short(best.title)}” decision"
                for key, text in (("tradeoffs", f"What were the trade-offs of {label}?"),
                                  ("alternatives", f"What alternatives were considered for {label}?"),
                                  ("consequences", f"What were the consequences of {label}?"),
                                  ("reasons", f"What were the reasons behind {label}?")):
                    if getattr(best, key):
                        out.append(text)
            ents = [e for e in s.scalars(select(Entity).where(Entity.org_id == org_id))
                    if set(e.document_ids or []) & set(ids) and e.type == "technology"]
            ents.sort(key=lambda e: -len(e.document_ids or []))
            kinds_by_name: dict[str, set[str]] = {}
            if ents:
                for it in s.scalars(select(KnowledgeItem).where(KnowledgeItem.org_id == org_id)):
                    low = it.statement.lower()
                    for e in ents[:4]:
                        if e.name.lower() in low:
                            kinds_by_name.setdefault(e.name, set()).add(it.kind)
            for e in ents[:4]:
                if kinds_by_name.get(e.name, set()) & {"mistake", "best_practice", "troubleshooting", "lesson"}:
                    out.append(f"What pitfalls or lessons are documented about {e.name}?")
                    break
            for e in ents[:4]:
                if len(e.document_ids or []) >= 2:
                    out.append(f"Which other documents mention {e.name}?")
                    break
        return self._keep_answerable(org_id, out, limit)
