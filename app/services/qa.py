"""Question answering + conversation persistence, memory, suggestions, feedback and source inspection."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, func, select

from app.core.errors import InvalidModelOutput, LLMError, NotFound, ValidationFailed
from app.core.logging import get_logger
from app.database import session_scope
from app.llm.types import Message as LLMMessage
from app.models import Chunk, Conversation, Document, Message, utcnow
from app.rag import prompts
from app.rag.evidence import assess_evidence
from app.rag.understanding import strip_markers
from app.retrieval.hybrid import HybridRetriever, RetrievalFilters
from app.security.rbac import Perm
from app.services import audit
from app.services.auth import Principal
from app.services.container import Services
from app.services.gaps import GapService
from app.services.llm_prefs import use_org_llm
from app.services.memory import ConversationMemory
from app.services.suggestions import ConversationHelper
from app.workflows.rag_graph import RAGResult, RAGWorkflow, StatusCallback, TokenCallback

log = get_logger(__name__)
MAX_QUESTION_CHARS = 2000


@dataclass
class Answer:
    conversation_id: str
    message_id: str
    answer: str
    act: str
    query_class: str
    standalone_query: str
    citations: list[dict]
    signals: dict
    gap_detected: bool
    gap_reason: str | None
    warnings: list[str]
    llm: dict
    trace: list[dict]
    latency_ms: float
    evidence_level: str | None = None
    degraded: bool = False
    topic: str = ""
    suggestions: list[str] = field(default_factory=list)  # filled lazily by QAService.suggest (after the answer is shown)

    def as_meta(self) -> dict:
        return {"citations": self.citations, "signals": self.signals, "query_class": self.query_class, "act": self.act,
                "gap_detected": self.gap_detected, "gap_reason": self.gap_reason, "warnings": self.warnings,
                "llm": self.llm, "trace": self.trace, "standalone_query": self.standalone_query,
                "evidence_level": self.evidence_level, "suggestions": self.suggestions, "degraded": self.degraded,
                "topic": self.topic}


def citation_dict(src) -> dict[str, Any]:
    c = src.candidate
    return {"label": src.label, "document_id": c.document_id, "document_name": c.document_name,
            "chunk_id": c.chunk_id, "page": c.page, "section": c.section, "knowledge_type": c.knowledge_type,
            "version": c.version, "snippet": src.text[:600], "compressed": src.compressed,
            "scores": {"dense": None if c.dense_score is None else round(c.dense_score, 4),
                       "bm25": None if c.bm25_score is None else round(c.bm25_score, 3),
                       "rerank": round(c.rerank_score, 4)}}


class QAService:
    """One instance per process (see ``QAService.of``): it owns the compiled workflow and the suggestion cache."""

    def __init__(self, services: Services) -> None:
        self.svc = services
        self.retriever = HybridRetriever(services.embedder, services.vectors)
        self.helper = ConversationHelper(services, answerable=self._answerable)
        self.memory = ConversationMemory(services, self.helper)
        self.workflow = RAGWorkflow(services.settings, services.gateway, self.retriever, self.helper)
        self._tasks: set[asyncio.Task] = set()

    @classmethod
    def of(cls, services: Services) -> QAService:
        qa = getattr(services, "qa", None)
        if qa is None:
            qa = cls(services)
            services.qa = qa
        return qa

    # ------------------------------------------------------------------ background work
    def _spawn(self, coro: Coroutine) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if not t.cancelled() and t.exception():
                log.warning("background task failed: %r", t.exception())
        task.add_done_callback(_done)

    async def drain(self) -> None:
        """Wait for background work (conversation summaries). Used at shutdown and in tests."""
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def _answerable(self, org_id: str, question: str) -> bool:
        """Would this question get a well-supported answer? (used to verify suggestions before offering them)"""
        st = self.svc.settings
        cands = self.retriever.retrieve(org_id, question, top_k=st.RETRIEVAL_TOP_K, candidates=st.RETRIEVAL_CANDIDATES)
        return assess_evidence(cands, question, st).level == "strong"

    # ----------------------------------------------------------------------- ask
    async def ask(self, principal: Principal, question: str, *, conversation_id: str | None = None,
                  filters: RetrievalFilters | None = None, top_k: int | None = None,
                  on_token: TokenCallback | None = None, on_status: StatusCallback | None = None) -> Answer:
        principal.require(Perm.QUERY)
        question = (question or "").strip()
        if not question:
            raise ValidationFailed("Please enter a question.")
        if len(question) > MAX_QUESTION_CHARS:
            raise ValidationFailed(f"Question is too long (max {MAX_QUESTION_CHARS} characters).")
        started = time.perf_counter()
        loaded = self.memory.load(principal, conversation_id, question)
        with use_org_llm(principal.org_id):
            result: RAGResult = await self.workflow.run(
                org_id=principal.org_id, question=question, ctx=loaded.ctx, top_k=top_k, filters=filters,
                on_token=on_token, on_status=on_status)
        if result.analysis is not None:
            self.memory.record_analysis(principal, loaded.conversation_id, result.analysis, degraded=result.degraded)
        if result.record_gap:  # a follow-up like "why?" is logged as the full question it stood for
            GapService(self.svc).record_unanswered(principal.org_id, result.standalone_query, {
                "signals": {k: v for k, v in result.signals.items() if k != "thresholds"}, "reason": result.gap_reason})
        ans = Answer(
            conversation_id=loaded.conversation_id, message_id="", answer=result.answer, act=result.act,
            query_class=result.query_class, standalone_query=result.standalone_query,
            citations=[citation_dict(s) for s in result.sources], signals=result.signals,
            gap_detected=result.gap_detected, gap_reason=result.gap_reason, warnings=result.warnings, llm=result.llm,
            trace=result.trace, latency_ms=round((time.perf_counter() - started) * 1000, 1),
            evidence_level=result.evidence_level, degraded=result.degraded,
            topic=result.analysis.topic if result.analysis else "")
        ans.message_id = self._save_answer(principal, loaded.conversation_id, ans)
        prev_id = loaded.ctx.prev.get("message_id")
        if result.feedback_negative and prev_id:  # "that's wrong" counts as a thumbs-down on the answer it refers to
            self.feedback(principal, prev_id, "down", comment=question[:500])
        self._spawn(self.memory.summarize_if_needed(principal.org_id, loaded.conversation_id))
        return ans

    # -------------------------------------------------------------- conversations
    def _save_answer(self, p: Principal, conv_id: str, a: Answer) -> str:
        with session_scope() as s:
            m = Message(org_id=p.org_id, conversation_id=conv_id, role="assistant", content=a.answer, meta=a.as_meta())
            s.add(m)
            s.flush()
            conv = s.get(Conversation, conv_id)
            if conv:
                conv.updated_at = utcnow()
            audit.record(s, action="query.ask", org_id=p.org_id, user_id=p.user_id, target_type="conversation",
                         target_id=conv_id, details={"act": a.act, "gap": a.gap_detected})
            return m.id

    # --------------------------------------------------------------------- feedback
    def feedback(self, p: Principal, message_id: str, rating: str, comment: str = "") -> None:
        """Thumbs up/down on one of the caller's own answers. A thumbs-down also appears on the gap dashboard."""
        p.require(Perm.QUERY)
        if rating not in ("up", "down"):
            raise ValidationFailed("Rating must be 'up' or 'down'.")
        with session_scope() as s:
            m = s.scalar(select(Message).join(Conversation, Conversation.id == Message.conversation_id).where(
                Message.id == message_id, Message.org_id == p.org_id, Message.role == "assistant",
                Conversation.user_id == p.user_id))
            if m is None:
                raise NotFound("Answer not found.")
            meta = dict(m.meta or {})
            meta["feedback"] = {"rating": rating, "comment": comment[:1000], "at": utcnow().isoformat()}
            m.meta = meta  # reassign so the JSON column is flushed
            question, excerpt = meta.get("standalone_query", ""), m.content[:400]
            audit.record(s, action="answer.feedback", org_id=p.org_id, user_id=p.user_id, target_type="message",
                         target_id=message_id, details={"rating": rating})
        if rating == "down":
            GapService(self.svc).record_feedback_gap(p.org_id, question, comment=comment, answer_excerpt=excerpt)

    # ---------------------------------------------------------------------- guidance
    def starters(self, p: Principal) -> dict:
        p.require(Perm.QUERY)
        return {"starters": self.helper.starters(p.org_id), "inventory": self.helper.inventory(p.org_id)}

    async def suggest(self, p: Principal, message_id: str, limit: int = 3) -> list[str]:
        """Next questions worth asking after this answer.

        Candidates come from stored records and are *verified answerable* by retrieval (``ConversationHelper``); the LLM then
        picks the ones that best serve this user's goal and skips what the conversation already covered. It can only select
        from the verified pool, so it cannot invent a suggestion that leads nowhere. Computed after the answer is shown.
        """
        p.require(Perm.QUERY)
        with session_scope() as s:
            row = s.execute(select(Message, Conversation).join(Conversation, Conversation.id == Message.conversation_id).where(
                Message.id == message_id, Message.org_id == p.org_id, Message.role == "assistant",
                Conversation.user_id == p.user_id)).first()
            if row is None:
                raise NotFound("Answer not found.")
            m, conv = row
            meta, summary, state, answer = dict(m.meta or {}), conv.summary or "", dict(conv.state or {}), m.content
            if meta.get("suggestions"):
                return list(meta["suggestions"])
        asked = meta.get("standalone_query") or ""
        docs = [c["document_id"] for c in meta.get("citations", [])]
        cands = await asyncio.to_thread(self.helper.followup_candidates, p.org_id, docs, asked) if docs else []
        starters = await asyncio.to_thread(self.helper.starters, p.org_id)
        pool = [q for q in dict.fromkeys([*cands, *starters]) if q.strip(" ?").lower() != asked.strip(" ?").lower()]
        picks = await self._select_suggestions(p.org_id, pool, summary, state, asked, answer, limit)
        with session_scope() as s:
            m2 = s.scalar(select(Message).where(Message.id == message_id, Message.org_id == p.org_id))
            if m2 is not None:
                m2.meta = {**(m2.meta or {}), "suggestions": picks}
        return picks

    async def _select_suggestions(self, org_id: str, pool: list[str], summary: str, state: dict, asked: str,
                                  answer: str, limit: int) -> list[str]:
        if len(pool) < 2 or not self.svc.gateway.is_configured():
            return pool[:limit]
        numbered = "\n".join(f"{i}. {q}" for i, q in enumerate(pool, 1))
        context = (f"Conversation summary: {summary or '(none)'}\nTopic: {state.get('topic') or '(unknown)'}\n"
                   f"User goal: {state.get('user_goal') or '(unknown)'}\nLast question: {asked}\n"
                   f"Last answer (excerpt): {strip_markers(answer)[:600]}\n\nCANDIDATES:\n{numbered}")
        try:
            with use_org_llm(org_id):
                data = await self.svc.gateway.complete_json(
                    [LLMMessage("system", prompts.SELECT_SUGGESTIONS_SYSTEM), LLMMessage("user", context)],
                    temperature=0.0, max_tokens=80)
            picks = data.get("picks", []) if isinstance(data, dict) else []
            chosen = [pool[i - 1] for i in dict.fromkeys(picks) if isinstance(i, int) and 1 <= i <= len(pool)]
            return chosen[:limit]
        except (InvalidModelOutput, LLMError) as e:
            log.info("suggestion selection fell back to verified order: %s", getattr(e, "message", e))
            return pool[:limit]

    # ----------------------------------------------------------------- conversation CRUD
    def list_conversations(self, p: Principal) -> list[dict]:
        p.require(Perm.QUERY)
        with session_scope() as s:
            rows = s.execute(
                select(Conversation, func.count(Message.id))
                .outerjoin(Message, Message.conversation_id == Conversation.id)
                .where(Conversation.org_id == p.org_id, Conversation.user_id == p.user_id)
                .group_by(Conversation.id).order_by(Conversation.updated_at.desc())).all()
            return [{"id": c.id, "title": c.title, "updated_at": c.updated_at, "messages": n} for c, n in rows]

    def get_messages(self, p: Principal, conv_id: str) -> list[dict]:
        p.require(Perm.QUERY)
        with session_scope() as s:
            conv = s.scalar(select(Conversation).where(
                Conversation.id == conv_id, Conversation.org_id == p.org_id, Conversation.user_id == p.user_id))
            if conv is None:
                raise NotFound("Conversation not found.")
            msgs = s.scalars(select(Message).where(Message.conversation_id == conv_id,
                                                   Message.org_id == p.org_id).order_by(Message.created_at))
            return [{"id": m.id, "role": m.role, "content": m.content, "meta": m.meta or {},
                     "created_at": m.created_at} for m in msgs]

    def delete_conversation(self, p: Principal, conv_id: str) -> None:
        with session_scope() as s:
            conv = s.scalar(select(Conversation).where(
                Conversation.id == conv_id, Conversation.org_id == p.org_id, Conversation.user_id == p.user_id))
            if conv is None:
                raise NotFound("Conversation not found.")
            s.execute(delete(Message).where(Message.conversation_id == conv_id, Message.org_id == p.org_id))
            s.delete(conv)

    # ------------------------------------------------------------ source inspection
    def inspect_chunk(self, p: Principal, chunk_id: str, neighbours: int = 1) -> dict:
        """Chunk text with neighbouring chunks, so a reader can verify a citation in context."""
        p.require(Perm.QUERY)
        with session_scope() as s:
            c = s.scalar(select(Chunk).where(Chunk.id == chunk_id, Chunk.org_id == p.org_id))
            if c is None:
                raise NotFound("Source passage not found.")
            doc = s.get(Document, c.document_id)
            around = list(s.scalars(select(Chunk).where(
                Chunk.org_id == p.org_id, Chunk.document_id == c.document_id,
                Chunk.ordinal >= c.ordinal - neighbours, Chunk.ordinal <= c.ordinal + neighbours)
                .order_by(Chunk.ordinal)))
            return {"document": {"id": doc.id, "name": doc.original_name, "version": doc.version,
                                 "uploaded_at": doc.uploaded_at, "knowledge_type": doc.knowledge_type,
                                 "injection_flags": doc.injection_flags or []},
                    "chunk": {"id": c.id, "ordinal": c.ordinal, "page": c.page, "section": c.section},
                    "passages": [{"chunk_id": x.id, "ordinal": x.ordinal, "text": x.text,
                                  "is_target": x.id == chunk_id} for x in around]}
