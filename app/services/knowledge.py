"""Knowledge explorer: tacit items, decisions, entity graph, contradictions, freshness, contributions, reports."""
from __future__ import annotations

import itertools
import re
from datetime import timedelta

from sqlalchemy import func, select

from app.core.errors import LLMError, NotFound, ValidationFailed
from app.database import session_scope
from app.knowledge.gaps import GapCandidate
from app.knowledge.llm_extract import quote_in_source
from app.models import (Chunk, Contribution, Conversation, Dataset, DBConnection, Decision, Document, Entity,
                        KnowledgeGap, KnowledgeItem, QueryHistory, Relationship, utcnow)
from app.rag import prompts
from app.retrieval.hybrid import tokenize
from app.security.injection import wrap_untrusted
from app.security.rbac import Perm
from app.services import audit
from app.services.auth import Principal
from app.services.container import Services
from app.llm.types import Message


class KnowledgeService:
    def __init__(self, services: Services) -> None:
        self.svc = services

    # --------------------------------------------------------------------- tacit
    def list_tacit(self, p: Principal, *, kind: str | None = None, origin: str | None = None,
                   search: str | None = None) -> list[dict]:
        p.require(Perm.QUERY)
        with session_scope() as s:
            q = (select(KnowledgeItem, Document.original_name)
                 .outerjoin(Document, Document.id == KnowledgeItem.document_id)
                 .where(KnowledgeItem.org_id == p.org_id))
            if kind:
                q = q.where(KnowledgeItem.kind == kind)
            if origin:
                q = q.where(KnowledgeItem.origin == origin)
            if search:
                q = q.where(func.lower(KnowledgeItem.statement).contains(search.lower()))
            rows = s.execute(q.order_by(KnowledgeItem.created_at.desc())).all()
        return [{"id": i.id, "kind": i.kind, "title": i.title, "statement": i.statement,
                 "evidence_quote": i.evidence_quote, "origin": i.origin, "verified": i.verified,
                 "document_id": i.document_id, "document": name} for i, name in rows]

    def verify_item(self, p: Principal, item_id: str, verified: bool = True) -> None:
        p.require(Perm.MANAGE_CONTENT)
        with session_scope() as s:
            it = s.scalar(select(KnowledgeItem).where(KnowledgeItem.id == item_id, KnowledgeItem.org_id == p.org_id))
            if it is None:
                raise NotFound("Knowledge item not found.")
            it.verified = verified
            audit.record(s, action="knowledge.verify", org_id=p.org_id, user_id=p.user_id, target_type="knowledge_item",
                         target_id=item_id)

    # ------------------------------------------------------------------ decisions
    def list_decisions(self, p: Principal, *, search: str | None = None) -> list[dict]:
        p.require(Perm.QUERY)
        with session_scope() as s:
            rows = s.execute(select(Decision, Document.original_name)
                             .outerjoin(Document, Document.id == Decision.document_id)
                             .where(Decision.org_id == p.org_id)
                             .order_by(Decision.decided_on.desc().nulls_last(), Decision.created_at.desc())).all()
        out = [self._decision_dict(d, name) for d, name in rows]
        if search:
            q = set(tokenize(search))
            scored = []
            for d in out:
                blob = " ".join([d["title"], d["context"], d["problem"], d["selected_solution"], d["reasons"],
                                 " ".join(d["alternatives"]), " ".join(d["tradeoffs"]), d["consequences"]])
                overlap = len(q & set(tokenize(blob)))
                if overlap:
                    scored.append((overlap, d))
            out = [d for _, d in sorted(scored, key=lambda x: -x[0])]
        return out

    @staticmethod
    def _decision_dict(d: Decision, doc_name: str | None) -> dict:
        return {"id": d.id, "ref": d.ref, "title": d.title, "date": d.decided_on, "author": d.author,
                "status": d.status, "context": d.context, "problem": d.problem,
                "alternatives": list(d.alternatives or []), "selected_solution": d.selected_solution,
                "reasons": d.reasons, "tradeoffs": list(d.tradeoffs or []), "consequences": d.consequences,
                "related_documents": list(d.related_documents or []), "document_id": d.document_id,
                "document": doc_name, "origin": d.origin, "missing_fields": list(d.missing_fields or [])}

    def create_decision(self, p: Principal, *, title: str, context: str = "", problem: str = "",
                        alternatives: list[str] | None = None, selected_solution: str, reasons: str = "",
                        tradeoffs: list[str] | None = None, consequences: str = "", author: str | None = None,
                        decided_on=None) -> str:
        p.require(Perm.CONTRIBUTE)
        if not title.strip() or not selected_solution.strip():
            raise ValidationFailed("A decision needs a title and the selected solution.")
        missing = [k for k, v in {"context": context, "alternatives": alternatives, "reasons": reasons,
                                  "tradeoffs": tradeoffs, "consequences": consequences,
                                  "author": author, "date": decided_on}.items() if not v]
        with session_scope() as s:
            d = Decision(org_id=p.org_id, title=title.strip()[:300], context=context, problem=problem,
                         alternatives=alternatives or [], selected_solution=selected_solution, reasons=reasons,
                         tradeoffs=tradeoffs or [], consequences=consequences, author=author or p.full_name,
                         decided_on=decided_on, origin="manual", missing_fields=[m for m in missing if m != "author"])
            s.add(d)
            s.flush()
            audit.record(s, action="decision.create", org_id=p.org_id, user_id=p.user_id, target_type="decision",
                         target_id=d.id)
            return d.id

    # ------------------------------------------------------------------ entity graph
    def entity_graph(self, p: Principal, *, min_mentions: int = 1) -> dict:
        p.require(Perm.QUERY)
        with session_scope() as s:
            ents = list(s.scalars(select(Entity).where(Entity.org_id == p.org_id, Entity.mention_count >= min_mentions)))
            ids = {e.id for e in ents}
            rels = [r for r in s.scalars(select(Relationship).where(Relationship.org_id == p.org_id))
                    if r.source_id in ids and r.target_id in ids]
        return {"nodes": [{"id": e.id, "name": e.name, "type": e.type, "mentions": e.mention_count} for e in ents],
                "edges": [{"source": r.source_id, "target": r.target_id, "relation": r.relation,
                           "evidence": r.evidence, "document_id": r.document_id} for r in rels]}

    def discover_connections(self, p: Principal, *, min_shared: int = 2) -> list[dict]:
        """Cross-document discovery: document pairs that share several entities, with the shared entities."""
        p.require(Perm.QUERY)
        with session_scope() as s:
            names = {d.id: d.original_name for d in s.scalars(select(Document).where(
                Document.org_id == p.org_id, Document.is_current.is_(True)))}
            ents = list(s.scalars(select(Entity).where(Entity.org_id == p.org_id)))
        pair_map: dict[tuple[str, str], list[str]] = {}
        for e in ents:
            docs = sorted(d for d in (e.document_ids or []) if d in names)
            for a, b in itertools.combinations(docs, 2):
                pair_map.setdefault((a, b), []).append(e.name)
        out = [{"document_a": names[a], "document_b": names[b], "shared_entities": sorted(v), "count": len(v)}
               for (a, b), v in pair_map.items() if len(v) >= min_shared]
        return sorted(out, key=lambda x: -x["count"])

    # -------------------------------------------------------------- contradictions (LLM)
    async def detect_contradictions(self, p: Principal, *, max_pairs: int = 8) -> dict:
        """LLM-judged contradictions between passages of *different* documents with high topical overlap.

        Candidate pairs come from deterministic similarity; the model only judges them. A finding is kept only if
        both quoted passages are verbatim in the source chunks."""
        p.require(Perm.MANAGE_CONTENT)
        if not self.svc.gateway.is_configured():
            raise ValidationFailed("Contradiction analysis needs a configured LLM provider.")
        with session_scope() as s:
            rows = s.execute(select(Chunk, Document.original_name).join(Document, Document.id == Chunk.document_id)
                             .where(Chunk.org_id == p.org_id, Document.is_current.is_(True),
                                    Document.status == "indexed")).all()
        chunks = [(c.id, c.document_id, name, c.text) for c, name in rows]
        toks = {c[0]: set(tokenize(c[3])) for c in chunks}
        pairs = []
        for a, b in itertools.combinations(chunks, 2):
            if a[1] == b[1]:
                continue
            inter = len(toks[a[0]] & toks[b[0]])
            union = len(toks[a[0]] | toks[b[0]]) or 1
            if inter >= 6 and inter / union >= 0.12:
                pairs.append((inter / union, a, b))
        pairs.sort(key=lambda x: -x[0])
        found = judged = 0
        for _, a, b in pairs[:max_pairs]:
            judged += 1
            try:
                data = await self.svc.gateway.complete_json([
                    Message("system", prompts.CONTRADICTION_SYSTEM),
                    Message("user", f"Passage A:\n{wrap_untrusted(a[3][:1200], source_id='A')}\n\n"
                                    f"Passage B:\n{wrap_untrusted(b[3][:1200], source_id='B')}")],
                    temperature=0.0, max_tokens=300)
            except LLMError:
                continue
            if not (isinstance(data, dict) and data.get("contradiction") is True):
                continue
            qa, qb = str(data.get("quote_a", "")), str(data.get("quote_b", ""))
            if not (quote_in_source(qa, a[3]) and quote_in_source(qb, b[3])):
                continue  # unverifiable -> discard rather than report a hallucinated conflict
            cand = GapCandidate("conflicting_information", f"Possible contradiction: {a[2]} vs {b[2]}",
                                str(data.get("explanation", ""))[:300], "high",
                                {"quote_a": qa, "quote_b": qb, "documents": [a[2], b[2]],
                                 "fingerprint_key": "|".join(sorted([a[0], b[0]]))}, [a[1], b[1]], "llm")
            with session_scope() as s:
                if not s.scalar(select(KnowledgeGap.id).where(KnowledgeGap.org_id == p.org_id,
                                                              KnowledgeGap.fingerprint == cand.fingerprint)):
                    s.add(KnowledgeGap(org_id=p.org_id, kind=cand.kind, title=cand.title[:300],
                                       description=cand.description, severity="high", evidence=cand.evidence,
                                       document_ids=cand.document_ids, fingerprint=cand.fingerprint, detected_by="llm"))
                    found += 1
        return {"pairs_considered": len(pairs), "pairs_judged": judged, "contradictions_found": found}

    # ------------------------------------------------------------------- freshness
    def freshness(self, p: Principal) -> dict:
        p.require(Perm.QUERY)
        now = utcnow()
        stale_days = self.svc.settings.STALE_DOCUMENT_DAYS
        with session_scope() as s:
            docs = list(s.scalars(select(Document).where(Document.org_id == p.org_id, Document.is_current.is_(True),
                                                         Document.status == "indexed")))
        buckets = {"fresh (<90d)": 0, "ageing (90d-1y)": 0, "stale (>1y)": 0, "very stale (>2y)": 0}
        items = []
        for d in docs:
            ref = d.source_date or d.uploaded_at
            age = (now - ref).days
            key = ("fresh (<90d)" if age < 90 else "ageing (90d-1y)" if age <= 365
                   else "stale (>1y)" if age <= 730 else "very stale (>2y)")
            buckets[key] += 1
            items.append({"id": d.id, "name": d.original_name, "age_days": age,
                          "basis": "document date" if d.source_date else "upload date", "stale": age > stale_days})
        items.sort(key=lambda x: -x["age_days"])
        return {"buckets": buckets, "documents": items, "stale_threshold_days": stale_days}

    # --------------------------------------------------------------- contributions
    def submit_contribution(self, p: Principal, *, title: str, content: str, kind: str = "lesson") -> str:
        p.require(Perm.CONTRIBUTE)
        if len(title.strip()) < 3 or len(content.strip()) < 30:
            raise ValidationFailed("Please provide a title and at least a few sentences of content.")
        if len(content) > 20_000:
            raise ValidationFailed("Contribution is too long (max 20,000 characters).")
        with session_scope() as s:
            c = Contribution(org_id=p.org_id, author_id=p.user_id, title=title.strip()[:300], kind=kind,
                             content=content.strip())
            s.add(c)
            s.flush()
            audit.record(s, action="contribution.submit", org_id=p.org_id, user_id=p.user_id,
                         target_type="contribution", target_id=c.id)
            return c.id

    def list_contributions(self, p: Principal, *, status: str | None = None) -> list[Contribution]:
        p.require(Perm.CONTRIBUTE)
        with session_scope() as s:
            q = select(Contribution).where(Contribution.org_id == p.org_id)
            if p.role not in ("owner", "admin"):
                q = q.where(Contribution.author_id == p.user_id)
            if status:
                q = q.where(Contribution.status == status)
            return list(s.scalars(q.order_by(Contribution.created_at.desc())))

    async def review_contribution(self, p: Principal, contribution_id: str, *, approve: bool,
                                  note: str = "") -> None:
        p.require(Perm.MANAGE_CONTENT)
        from app.ingestion.pipeline import IngestionService
        with session_scope() as s:
            c = s.scalar(select(Contribution).where(Contribution.id == contribution_id,
                                                    Contribution.org_id == p.org_id))
            if c is None:
                raise NotFound("Contribution not found.")
            if c.status != "pending":
                raise ValidationFailed("This contribution has already been reviewed.")
            title, kind, content = c.title, c.kind, c.content
        doc_id = None
        if approve:
            slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:50] or "contribution"
            md = f"# {title}\n\n## {kind.replace('_', ' ').title()}\n\n{content}\n"
            ing = IngestionService(self.svc)
            with session_scope() as s:
                doc = ing.register_upload(s, p, f"contribution-{slug}.md", md.encode("utf-8"))
                doc_id = doc.id
            await ing.process(doc_id)
        with session_scope() as s:
            c = s.get(Contribution, contribution_id)
            c.status = "approved" if approve else "rejected"
            c.reviewer_id, c.review_note, c.reviewed_at, c.document_id = p.user_id, note[:1000], utcnow(), doc_id
            audit.record(s, action=f"contribution.{c.status}", org_id=p.org_id, user_id=p.user_id,
                         target_type="contribution", target_id=contribution_id)

    # ------------------------------------------------------------------- dashboard
    def dashboard(self, p: Principal) -> dict:
        p.require(Perm.QUERY)
        since = utcnow() - timedelta(days=7)
        with session_scope() as s:
            def count(model, *where):
                return s.scalar(select(func.count()).select_from(model).where(model.org_id == p.org_id, *where)) or 0
            gaps = s.execute(select(KnowledgeGap.severity, func.count()).where(
                KnowledgeGap.org_id == p.org_id, KnowledgeGap.status == "open").group_by(KnowledgeGap.severity)).all()
            return {
                "documents": count(Document, Document.is_current.is_(True), Document.status == "indexed"),
                "failed_documents": count(Document, Document.status == "failed"),
                "tacit_items": count(KnowledgeItem), "decisions": count(Decision),
                "entities": count(Entity), "datasets": count(Dataset), "connections": count(DBConnection),
                "conversations": count(Conversation),
                "questions_7d": count(QueryHistory, QueryHistory.created_at >= since),
                "open_gaps": dict(gaps), "pending_contributions": count(Contribution, Contribution.status == "pending"),
            }

    # --------------------------------------------------------------------- reports
    def build_report(self, p: Principal) -> str:
        """Markdown knowledge-health report (all numbers come straight from the database)."""
        p.require(Perm.QUERY)
        d = self.dashboard(p)
        fr = self.freshness(p)
        decisions = self.list_decisions(p)
        with session_scope() as s:
            gaps = list(s.scalars(select(KnowledgeGap).where(KnowledgeGap.org_id == p.org_id,
                                                              KnowledgeGap.status == "open")
                                  .order_by(KnowledgeGap.severity, KnowledgeGap.created_at.desc())))
        lines = ["# Knowledge Health Report", f"_Generated {utcnow():%Y-%m-%d %H:%M} UTC_", "",
                 "## Overview", f"- Indexed documents: **{d['documents']}**", f"- Tacit knowledge items: **{d['tacit_items']}**",
                 f"- Recorded decisions: **{d['decisions']}**", f"- Entities: **{d['entities']}**",
                 f"- Open knowledge gaps: **{sum(d['open_gaps'].values())}**", "", "## Freshness"]
        lines += [f"- {k}: {v}" for k, v in fr["buckets"].items()]
        lines += ["", "## Decisions"]
        for x in decisions[:50]:
            miss = f" _(missing: {', '.join(x['missing_fields'])})_" if x["missing_fields"] else ""
            lines.append(f"- **{x['title']}** — {x['author'] or 'unknown author'}, "
                         f"{x['date'].date() if x['date'] else 'undated'}{miss}")
        lines += ["", "## Open knowledge gaps"]
        lines += [f"- [{g.severity.upper()}] {g.kind.replace('_', ' ')}: {g.title}" for g in gaps[:100]] or ["- None"]
        return "\n".join(lines) + "\n"

    def conversation_markdown(self, p: Principal, conversation_id: str) -> str:
        from app.services.qa import QAService
        msgs = QAService.of(self.svc).get_messages(p, conversation_id)
        out = ["# Conversation export", ""]
        for m in msgs:
            out.append(f"**{'You' if m['role'] == 'user' else 'Assistant'}:** {m['content']}\n")
            cites = (m["meta"] or {}).get("citations") or []
            if cites:
                out.append("Sources:")
                out += [f"- [{c['label']}] {c['document_name']}" + (f", p.{c['page']}" if c.get("page") else "")
                        for c in cites]
                out.append("")
        return "\n".join(out)


