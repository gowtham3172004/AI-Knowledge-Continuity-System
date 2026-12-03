"""LangGraph workflow for conversational question answering.

understand (LLM turn analysis: act + standalone query + topic/goal)
    ├─ smalltalk / about_assistant / about_knowledge_base / dispute / show_sources → converse (LLM-written reply from facts) → END
    ├─ clarify → ask one clarifying question                                         → END
    ├─ rework  → transform (rework the previous answer from the same sources)         → verify → END
    └─ question / elaborate → retrieve (dense + BM25 + rerank, + previous passages) → assess
           ├─ none    → no_answer (LLM-written guidance; records a knowledge gap)    → END
           └─ strong / partial → build_context → generate (streamed) → verify        → END
Each node appends a timing/trace entry so the UI can show how the answer was built.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from app.config import Settings
from app.core.errors import LLMError
from app.core.logging import get_logger
from app.llm.gateway import LLMGateway
from app.llm.types import Message
from app.rag import prompts, replies
from app.rag.citations import CitationReport, verify_citations
from app.rag.context import ContextSource, build_context, render_context
from app.rag.evidence import assess_multi
from app.rag.understanding import (CONVERSE_ACTS, ConversationContext, TurnAnalysis, analyze_turn, strip_markers)
from app.retrieval.hybrid import Candidate, HybridRetriever, RetrievalFilters, clone_candidate, rerank

log = get_logger(__name__)

TokenCallback = Callable[[str], Awaitable[None]]
StatusCallback = Callable[[str], Awaitable[None]]


class RAGState(TypedDict, total=False):
    org_id: str
    question: str
    ctx: ConversationContext
    top_k: int
    filters: RetrievalFilters
    on_token: TokenCallback | None
    on_status: StatusCallback | None
    # derived
    analysis: TurnAnalysis
    degraded: bool
    act: str
    standalone: str
    is_followup: bool
    query_class: str
    queries: list[str]
    candidates: list[Candidate]
    evidence_level: str         # strong | partial | none
    sufficient: bool
    signals: dict
    sources: list[ContextSource]
    answer: str
    report: CitationReport | None
    warnings: list[str]
    gap_reason: str | None
    llm_meta: dict
    trace: list[dict]
    no_llm: bool
    record_gap: bool
    feedback_negative: bool


@dataclass
class RAGResult:
    answer: str
    act: str
    query_class: str
    standalone_query: str
    sources: list[ContextSource]
    signals: dict
    gap_detected: bool
    gap_reason: str | None
    warnings: list[str]
    analysis: TurnAnalysis | None = None
    degraded: bool = False
    llm: dict = field(default_factory=dict)
    trace: list[dict] = field(default_factory=list)
    citation_report: CitationReport | None = None
    evidence_level: str | None = None
    record_gap: bool = False
    feedback_negative: bool = False
    is_followup: bool = False


def source_from_citation(c: dict) -> ContextSource:
    """Rebuild a context source from a stored citation so a rework keeps the same [S#] labels."""
    cand = Candidate(chunk_id=c["chunk_id"], document_id=c["document_id"], document_name=c["document_name"],
                     text=c.get("snippet", ""), ordinal=0, page=c.get("page"), section=c.get("section"),
                     knowledge_type=c.get("knowledge_type"), version=c.get("version", 1))
    return ContextSource(c["label"], cand, c.get("snippet", ""), False, [])


def _trace(state: RAGState, node: str, started: float, **info: Any) -> list[dict]:
    t = list(state.get("trace", []))
    t.append({"node": node, "ms": round((time.perf_counter() - started) * 1000, 1), **info})
    return t


def _first_name(name: str) -> str:
    return (name or "").strip().split(" ")[0]


class RAGWorkflow:
    def __init__(self, settings: Settings, gateway: LLMGateway, retriever: HybridRetriever, helper=None) -> None:
        self.s, self.llm, self.retriever, self.helper = settings, gateway, retriever, helper
        self.graph = self._build()

    # ------------------------------------------------------------------ small helpers
    async def _starters(self, org_id: str) -> list[str]:
        return await asyncio.to_thread(self.helper.starters, org_id) if self.helper else []

    @staticmethod
    async def _status(st: RAGState, text: str) -> None:
        cb = st.get("on_status")
        if cb:
            await cb(text)

    async def _complete(self, msgs: list[Message], on_token: TokenCallback | None) -> tuple[str, dict]:
        """One generation call (streamed when a token callback is given). Raises LLMError."""
        if on_token:
            parts: list[str] = []
            meta: dict = {}
            async for ch in self.llm.stream(msgs):
                if ch.text:
                    parts.append(ch.text)
                    await on_token(ch.text)
                if ch.done:
                    meta = {"provider": ch.provider, "model": ch.model,
                            "prompt_tokens": ch.usage.prompt_tokens if ch.usage else None,
                            "completion_tokens": ch.usage.completion_tokens if ch.usage else None}
            return "".join(parts), meta
        r = await self.llm.complete(msgs)
        return r.content, {"provider": r.provider, "model": r.model, "prompt_tokens": r.usage.prompt_tokens,
                           "completion_tokens": r.usage.completion_tokens, "latency_ms": round(r.latency_ms),
                           "fallback_used": r.fallback_used}

    @staticmethod
    def _history_messages(ctx: ConversationContext, limit: int) -> list[Message]:
        return [Message("assistant" if r == "assistant" else "user", strip_markers(c)[:1200])
                for r, c in ctx.history[-limit:]]

    # ------------------------------------------------------------------------ nodes
    async def understand(self, st: RAGState) -> RAGState:
        """Let the LLM decide what this turn is (and write the search query), using the real conversation."""
        t0 = time.perf_counter()
        await self._status(st, "Understanding your message…")
        result = await analyze_turn(self.llm, st["ctx"], st["question"])
        a = result.analysis
        retrieval = a.act in ("question", "elaborate")
        return {"analysis": a, "degraded": result.degraded, "act": a.act,
                "standalone": a.standalone_query if retrieval else st["question"],
                "is_followup": retrieval and a.refers_to_previous,
                "query_class": a.query_type if retrieval else "conversation",
                "trace": _trace(st, "understand", t0, act=a.act, degraded=result.degraded, topic=a.topic,
                                **({"error": result.error} if result.error else {}))}

    @staticmethod
    def route_after_understand(st: RAGState) -> str:
        act = st["act"]
        if act in CONVERSE_ACTS:
            return "converse"
        return {"clarify": "clarify", "rework": "transform"}.get(act, "retrieve")

    async def converse(self, st: RAGState) -> RAGState:
        """Small talk, questions about the assistant/knowledge base, complaints, source requests — written by the LLM from facts."""
        t0 = time.perf_counter()
        ctx, act = st["ctx"], st["act"]
        facts = [f"KNOWLEDGE BASE: {ctx.kb_summary}"]
        if act in ("show_sources", "dispute") and ctx.prev:
            facts.append("PREVIOUS ANSWER: " + strip_markers(ctx.prev.get("answer", ""))[:700])
            if ctx.prev.get("citations"):
                facts.append("SOURCES OF THE PREVIOUS ANSWER:\n" + replies.sources_text(ctx.prev["citations"]))
        system = prompts.CONVERSE_SYSTEM
        if _first_name(ctx.user_name):
            system += f"\nThe user's first name is {_first_name(ctx.user_name)}."
        if ctx.summary:
            system += f"\nSummary of the earlier conversation: {ctx.summary}"
        system += "\n\nFACTS:\n" + "\n".join(facts)
        msgs = [Message("system", system), *self._history_messages(ctx, self.s.MAX_HISTORY_TURNS * 2),
                Message("user", st["question"])]
        await self._status(st, "Writing a reply…")
        try:
            answer, meta = await self._complete(msgs, st.get("on_token"))
        except LLMError as e:
            return {"answer": replies.converse_fallback(act, ctx), "sources": [], "signals": {}, "record_gap": False,
                    "warnings": [f"LLM unavailable: {e.message[:200]}"], "feedback_negative": act == "dispute",
                    "trace": _trace(st, "converse", t0, act=act, llm=False)}
        return {"answer": answer.strip(), "llm_meta": meta, "sources": [], "signals": {}, "record_gap": False,
                "feedback_negative": act == "dispute", "trace": _trace(st, "converse", t0, act=act, **meta)}

    async def clarify(self, st: RAGState) -> RAGState:
        """The analyzer decided the request is too ambiguous: ask ONE focused question instead of guessing."""
        t0 = time.perf_counter()
        return {"answer": st["analysis"].clarifying_question, "sources": [], "signals": {}, "record_gap": False,
                "trace": _trace(st, "clarify", t0)}

    async def transform(self, st: RAGState) -> RAGState:
        """Rework the previous answer as asked (simpler, shorter, bullets…) from the same sources — no new search."""
        t0 = time.perf_counter()
        prev = st["ctx"].prev
        sources = [source_from_citation(c) for c in (prev.get("citations") or [])]
        prev_answer = prev.get("answer", "")
        base = {"sources": sources, "signals": {}, "record_gap": False}
        if not self.llm.is_configured():
            return {**base, "no_llm": True, "answer": "I can only reword answers when a language model is configured. "
                    "Here is my previous answer again:\n\n" + prev_answer, "trace": _trace(st, "transform", t0, llm=False)}
        ctx_text = render_context(sources) if sources else "(no sources)"
        instruction = st["analysis"].rework_instruction or st["question"]
        msgs = [Message("system", prompts.TRANSFORM_SYSTEM),
                Message("user", f"Sources:\n{ctx_text}\n\nYour previous answer:\n{prev_answer}\n\n"
                                f"The user asked: “{st['question']}”\nWhat to change: {instruction}")]
        await self._status(st, "Reworking the answer…")
        try:
            answer, meta = await self._complete(msgs, st.get("on_token"))
        except LLMError as e:
            return {**base, "no_llm": True, "warnings": [*st.get("warnings", []), f"LLM unavailable: {e.message[:200]}"],
                    "answer": "_The language model could not be reached. My previous answer, unchanged:_\n\n" + prev_answer,
                    "trace": _trace(st, "transform", t0, llm=False, error=e.message[:120])}
        return {**base, "answer": answer, "llm_meta": meta, "trace": _trace(st, "transform", t0, **meta)}

    async def retrieve(self, st: RAGState) -> RAGState:
        t0 = time.perf_counter()
        await self._status(st, "Searching your knowledge base…")
        a = st["analysis"]
        queries = list(dict.fromkeys([st["standalone"], *a.sub_queries]))
        top_k = st.get("top_k") or self.s.RETRIEVAL_TOP_K
        if st["query_class"] in ("comparison", "summary") or len(queries) > 1:
            top_k = min(top_k + 4, 20)
        boost = list(a.knowledge_types)
        per_query: list[list[Candidate]] = []
        for q in queries:
            per_query.append(await asyncio.to_thread(
                self.retriever.retrieve, st["org_id"], q, top_k=top_k, candidates=self.s.RETRIEVAL_CANDIDATES,
                filters=st.get("filters"), boost_types=boost, mode="hybrid"))
        merged: dict[str, Candidate] = {}
        for lst in per_query:  # keep the best-scoring copy of each chunk
            for c in lst:
                if c.chunk_id not in merged or c.rerank_score > merged[c.chunk_id].rerank_score:
                    merged[c.chunk_id] = c
        cands = rerank(st["standalone"], list(merged.values()), top_k=top_k, boost_types=boost) \
            if len(per_query) > 1 else (per_query[0] if per_query else [])
        if len(per_query) > 1:  # guarantee each sub-query contributes its best chunk
            have = {c.chunk_id for c in cands}
            for lst in per_query[1:]:
                if lst and lst[0].chunk_id not in have:
                    cands.append(lst[0])
                    have.add(lst[0].chunk_id)
        carried = 0
        prev_cits = st["ctx"].prev.get("citations") or []
        if st.get("is_followup") and prev_cits:  # keep the conversation grounded in what was just discussed
            cands = list(cands)
            idx = await asyncio.to_thread(self.retriever.cache.get, st["org_id"])
            have = {c.chunk_id for c in cands}
            for cit in prev_cits[:3]:
                base = idx.rows.get(cit["chunk_id"])
                if base is not None and base.chunk_id not in have:
                    c = clone_candidate(base)
                    c.extra["from_previous"] = True
                    cands.append(c)
                    carried += 1
        return {"candidates": cands, "queries": queries,
                "trace": _trace(st, "retrieve", t0, queries=queries, n=len(cands), carried_from_previous=carried)}

    async def assess(self, st: RAGState) -> RAGState:
        """Measure how well the retrieved passages cover the question: strong / partial / none."""
        t0 = time.perf_counter()
        cands = st.get("candidates", [])
        ev = assess_multi(cands, st.get("queries") or [st["standalone"]], self.s)
        signals = {"evidence_level": ev.level, "retrieved_chunks": len(cands), "best_term_coverage": round(ev.best_coverage, 3),
                   "best_dense_similarity": round(ev.best_dense, 3) if cands else None,
                   "thresholds": {"coverage": self.s.EVIDENCE_MIN_COVERAGE, "dense": self.s.EVIDENCE_MIN_DENSE,
                                  "partial_coverage": self.s.EVIDENCE_PARTIAL_COVERAGE},
                   "distinct_documents": len({c.document_id for c in cands}), "sufficient": ev.sufficient}
        gap = None
        if not ev.sufficient:
            gap = ("No documents were retrieved." if not cands else
                   f"Retrieved passages do not cover the question's key terms (best term coverage {ev.best_coverage:.0%}).")
        return {"sufficient": ev.sufficient, "evidence_level": ev.level, "signals": signals, "gap_reason": gap,
                "trace": _trace(st, "assess", t0, **{k: v for k, v in signals.items() if k != "thresholds"})}

    @staticmethod
    def route_after_assess(st: RAGState) -> str:
        return "build_context" if st["sufficient"] else "no_answer"

    async def no_answer(self, st: RAGState) -> RAGState:
        """Nothing relevant found: the LLM writes a helpful, honest reply (never answering from its own knowledge)."""
        t0 = time.perf_counter()
        recorded = not st.get("degraded", False)  # a degraded turn may not even have been a question → no gap
        topics = await self._starters(st["org_id"])
        base = {"sources": [], "record_gap": recorded}
        facts = [f"SEARCHED FOR: {st['standalone']}", "RESULT: no relevant passages were found.",
                 f"GAP RECORDED FOR THE TEAM: {'yes' if recorded else 'no'}"]
        verified = [t for t in topics if t != "What's in the knowledge base?"]
        if verified:
            facts.append("VERIFIED TOPICS (answerable from the knowledge base):\n" + "\n".join(f"- {t}" for t in verified))
        if not self.llm.is_configured():
            return {**base, "answer": replies.no_answer_fallback(recorded), "trace": _trace(st, "no_answer", t0, llm=False)}
        msgs = [Message("system", prompts.NO_ANSWER_SYSTEM + "\n\nFACTS:\n" + "\n".join(facts)),
                *self._history_messages(st["ctx"], 6), Message("user", st["question"])]
        try:
            answer, meta = await self._complete(msgs, st.get("on_token"))
        except LLMError as e:
            return {**base, "answer": replies.no_answer_fallback(recorded), "warnings": [f"LLM unavailable: {e.message[:200]}"],
                    "trace": _trace(st, "no_answer", t0, llm=False)}
        return {**base, "answer": answer.strip(), "llm_meta": meta, "trace": _trace(st, "no_answer", t0, **meta)}

    async def build_context(self, st: RAGState) -> RAGState:
        t0 = time.perf_counter()
        sources = build_context(st["candidates"], st["standalone"])
        warnings = list(st.get("warnings", []))
        for s_ in sources:
            if s_.injection_flags:
                warnings.append(f"Source “{s_.candidate.document_name}” contains instruction-like text "
                                f"({', '.join(s_.injection_flags)}); it was treated as data only.")
        return {"sources": sources, "warnings": warnings,
                "trace": _trace(st, "build_context", t0, sources=len(sources),
                                compressed=sum(s_.compressed for s_ in sources))}

    async def generate(self, st: RAGState) -> RAGState:
        t0 = time.perf_counter()
        sources, ctx, a = st["sources"], st["ctx"], st["analysis"]
        if not self.llm.is_configured():
            body = "\n\n".join(f"**{s_.candidate.document_name}** [{s_.label}]\n{s_.text}" for s_ in sources[:3])
            return {"answer": "_No LLM provider is configured, so this is the evidence retrieved for your "
                              "question (no generated answer):_\n\n" + body,
                    "no_llm": True, "trace": _trace(st, "generate", t0, llm=False)}
        system = prompts.system_for(st["query_class"], partial=st.get("evidence_level") == "partial",
                                    elaborate=a.act == "elaborate", summary=ctx.summary,
                                    goal=a.user_goal or ctx.state.get("user_goal"), topic=a.topic or ctx.state.get("topic"),
                                    user_name=_first_name(ctx.user_name))
        msgs = [Message("system", system), *self._history_messages(ctx, self.s.MAX_HISTORY_TURNS * 2)]
        wording = "" if st["question"].strip().lower() == st["standalone"].strip().lower() else \
            f"\n(The user's own words were: “{st['question']}”)"
        msgs.append(Message("user", f"Sources:\n{render_context(sources)}\n\nQuestion: {st['standalone']}{wording}"))
        await self._status(st, "Writing the answer…")
        try:
            answer, meta = await self._complete(msgs, st.get("on_token"))
        except LLMError as e:
            warnings = [*st.get("warnings", []), f"LLM unavailable: {e.message[:200]}"]
            body = "\n\n".join(f"**{s_.candidate.document_name}** [{s_.label}]\n{s_.text}" for s_ in sources[:3])
            return {"answer": "_The language model could not be reached; here is the retrieved evidence:_\n\n" + body,
                    "warnings": warnings, "no_llm": True,
                    "trace": _trace(st, "generate", t0, llm=False, error=e.message[:120])}
        return {"answer": answer, "llm_meta": meta, "trace": _trace(st, "generate", t0, **meta)}

    async def verify(self, st: RAGState) -> RAGState:
        t0 = time.perf_counter()
        answer = st["answer"].strip()
        if st.get("no_llm"):
            return {"report": None, "trace": _trace(st, "verify", t0, skipped=True)}
        if answer.startswith(prompts.INSUFFICIENT):
            gap = answer.split(":", 1)[1].strip() if ":" in answer else "The sources do not answer the question."
            recorded = not st.get("degraded", False)
            return {"gap_reason": gap, "answer": f"I could not find this in the knowledge base. {gap}", "sources": [],
                    "sufficient": False, "record_gap": recorded,
                    "trace": _trace(st, "verify", t0, model_declared_insufficient=True)}
        answer, report = verify_citations(answer, st["sources"])
        warnings = list(st.get("warnings", []))
        if report.invalid_labels:
            warnings.append(f"Removed citations to unknown sources: {', '.join(report.invalid_labels)}.")
        if report.sentences and report.cited_sentences == 0:
            warnings.append("The answer contains no source citations; treat it with caution.")
        elif report.unsupported:
            warnings.append(f"{len(report.unsupported)} cited statement(s) share little wording with their "
                            "cited source and may be paraphrased or unsupported.")
        return {"answer": answer, "report": report, "warnings": warnings,
                "trace": _trace(st, "verify", t0, citation_coverage=round(report.coverage, 3),
                                support_rate=round(report.support_rate, 3))}

    # ------------------------------------------------------------------------- graph
    def _build(self):
        g = StateGraph(RAGState)
        for name in ("understand", "converse", "clarify", "transform", "retrieve", "assess", "no_answer",
                     "build_context", "generate", "verify"):
            g.add_node(name, getattr(self, name))
        g.add_edge(START, "understand")
        g.add_conditional_edges("understand", self.route_after_understand,
                                {"converse": "converse", "clarify": "clarify", "transform": "transform", "retrieve": "retrieve"})
        g.add_edge("converse", END)
        g.add_edge("clarify", END)
        g.add_edge("transform", "verify")
        g.add_edge("retrieve", "assess")
        g.add_conditional_edges("assess", self.route_after_assess, {"build_context": "build_context", "no_answer": "no_answer"})
        g.add_edge("no_answer", END)
        g.add_edge("build_context", "generate")
        g.add_edge("generate", "verify")
        g.add_edge("verify", END)
        return g.compile()

    async def run(self, *, org_id: str, question: str, ctx: ConversationContext, top_k: int | None = None,
                  filters: RetrievalFilters | None = None, on_token: TokenCallback | None = None,
                  on_status: StatusCallback | None = None) -> RAGResult:
        init: RAGState = {"org_id": org_id, "question": question, "ctx": ctx, "filters": filters or RetrievalFilters(),
                          "on_token": on_token, "on_status": on_status, "warnings": [], "trace": []}
        if top_k:
            init["top_k"] = top_k
        out = await self.graph.ainvoke(init)
        report = out.get("report")
        return RAGResult(
            answer=out.get("answer", ""), act=out["act"], query_class=out["query_class"],
            standalone_query=out["standalone"], sources=out.get("sources", []),
            signals={**out.get("signals", {}),
                     **({"citation_coverage": round(report.coverage, 3),
                         "citation_support_rate": round(report.support_rate, 3)} if report else {})},
            gap_detected=bool(out.get("record_gap")), gap_reason=out.get("gap_reason"),
            warnings=out.get("warnings", []), analysis=out.get("analysis"), degraded=bool(out.get("degraded")),
            llm=out.get("llm_meta", {}), trace=out.get("trace", []), citation_report=report,
            evidence_level=out.get("evidence_level"), record_gap=bool(out.get("record_gap")),
            feedback_negative=bool(out.get("feedback_negative")), is_followup=bool(out.get("is_followup")))
