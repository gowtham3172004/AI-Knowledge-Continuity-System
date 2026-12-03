"""Runs the evaluation set against the retriever (LLM-free) and the full QA pipeline."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field

from app.evaluation import metrics as m
from app.evaluation.dataset import EvalCase
from app.llm.types import Message
from app.retrieval.hybrid import HybridRetriever
from app.services.auth import Principal
from app.services.container import Services
from app.services.qa import QAService


@dataclass
class RetrievalResult:
    case_id: str
    hit_at_k: float
    mrr: float
    ndcg_at_k: float
    context_precision: float
    context_recall: float
    first_relevant_doc: str | None = None


@dataclass
class AnswerResult:
    case_id: str
    answerable: bool
    gap_detected: bool
    abstention_correct: bool
    faithfulness_lexical: float | None = None
    llm_faithfulness: float | None = None
    citation_precision: float | None = None
    citation_recall: float | None = None
    keyword_recall: float | None = None
    citation_support_rate: float | None = None
    answer: str = ""


@dataclass
class EvalReport:
    k: int
    retrieval: list[RetrievalResult] = field(default_factory=list)
    answers: list[AnswerResult] = field(default_factory=list)

    def summary(self) -> dict:
        r, a = self.retrieval, self.answers
        ans = [x for x in a if x.answerable]
        return {
            "k": self.k, "answerable_cases": len(r), "total_cases": len(a) or len(r),
            "retrieval": {
                "hit_rate": m.mean([x.hit_at_k for x in r]), "mrr": m.mean([x.mrr for x in r]),
                "ndcg": m.mean([x.ndcg_at_k for x in r]), "context_precision": m.mean([x.context_precision for x in r]),
                "context_recall": m.mean([x.context_recall for x in r]),
            },
            "answers": {
                "abstention_accuracy": m.mean([1.0 if x.abstention_correct else 0.0 for x in a]),
                "faithfulness_lexical": m.mean([x.faithfulness_lexical for x in ans]),
                "llm_faithfulness": m.mean([x.llm_faithfulness for x in ans]),
                "citation_precision": m.mean([x.citation_precision for x in ans]),
                "citation_recall": m.mean([x.citation_recall for x in ans]),
                "keyword_recall": m.mean([x.keyword_recall for x in ans]),
            } if a else None,
        }

    def to_json(self) -> str:
        return json.dumps({"summary": self.summary(), "retrieval": [asdict(x) for x in self.retrieval],
                           "answers": [asdict(x) for x in self.answers]}, indent=2)

    def to_markdown(self) -> str:
        s = self.summary()
        f = lambda v: "n/a" if v is None else f"{v:.3f}"  # noqa: E731
        lines = [f"# RAG evaluation (k={self.k})", "", "## Retrieval", "| metric | value |", "|---|---|"]
        lines += [f"| {k} | {f(v)} |" for k, v in s["retrieval"].items()]
        if s["answers"]:
            lines += ["", "## Answers", "| metric | value |", "|---|---|"]
            lines += [f"| {k} | {f(v)} |" for k, v in s["answers"].items()]
        misses = [x.case_id for x in self.retrieval if not x.hit_at_k]
        lines += ["", f"Retrieval misses: {', '.join(misses) or 'none'}"]
        return "\n".join(lines)


def evaluate_retrieval(retriever: HybridRetriever, org_id: str, cases: list[EvalCase], *, k: int = 5,
                       candidates: int = 24) -> EvalReport:
    rep = EvalReport(k=k)
    for c in (x for x in cases if x.answerable):
        hits = retriever.retrieve(org_id, c.question, top_k=k, candidates=candidates)
        flags = m.relevance_flags([h.text for h in hits], c.gold)
        first = next((h.document_name for h, fl in zip(hits, flags) if fl), None)
        rep.retrieval.append(RetrievalResult(c.id, m.hit_at_k(flags, k), m.mrr(flags), m.ndcg_at_k(flags, k, len(c.gold) or 1),
                                             m.context_precision(flags), m.context_recall([h.text for h in hits], c.gold), first))
    return rep


JUDGE_SYSTEM = ("You are a strict fact-checking judge. Given SOURCES and an ANSWER, list each factual claim in the ANSWER "
                "and decide whether SOURCES support it. Return JSON: {\"claims\": [{\"claim\": str, \"supported\": bool}]}.")


async def _llm_faithfulness(svc: Services, answer: str, contexts: list[str]) -> float | None:
    if not svc.gateway.is_configured():
        return None
    data = await svc.gateway.complete_json([Message("system", JUDGE_SYSTEM),
                                            Message("user", "SOURCES:\n" + "\n---\n".join(contexts)[:6000] + "\n\nANSWER:\n" + answer)],
                                           temperature=0.0, max_tokens=600)
    claims = data.get("claims", []) if isinstance(data, dict) else []
    return (sum(1 for c in claims if isinstance(c, dict) and c.get("supported")) / len(claims)) if claims else None


async def evaluate_answers(svc: Services, principal: Principal, cases: list[EvalCase], *, k: int = 5,
                           use_llm_judge: bool = False) -> EvalReport:
    qa = QAService.of(svc)
    rep = evaluate_retrieval(qa.retriever, principal.org_id, cases, k=k)
    for c in cases:
        a = await qa.ask(principal, c.question, top_k=k)
        ctx = [x["snippet"] for x in a.citations]
        res = AnswerResult(c.id, c.answerable, a.gap_detected, a.gap_detected == (not c.answerable), answer=a.answer)
        if c.answerable and not a.gap_detected:
            cited = [x["document_name"] for x in a.citations if f"[{x['label']}]" in a.answer]
            res.faithfulness_lexical = m.faithfulness_lexical(a.answer, ctx)
            res.citation_precision, res.citation_recall = m.citation_scores(cited, c.docs)
            res.keyword_recall = m.keyword_recall(a.answer, c.keywords)
            res.citation_support_rate = a.signals.get("citation_support_rate")
            if use_llm_judge:
                res.llm_faithfulness = await _llm_faithfulness(svc, a.answer, ctx)
        elif c.answerable:  # abstained although an answer existed: counts against recall-type scores
            res.faithfulness_lexical = res.citation_precision = None
            res.citation_recall, res.keyword_recall = 0.0, 0.0
        rep.answers.append(res)
    return rep
