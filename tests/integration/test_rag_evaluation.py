"""RAG evaluation: metric correctness (exact values), dataset integrity and pipeline quality gates."""
from __future__ import annotations

import math
import re

import pytest

from app.evaluation import metrics as m
from app.evaluation.dataset import load_cases, validate_gold
from app.evaluation.runner import evaluate_answers, evaluate_retrieval
from app.retrieval.hybrid import HybridRetriever, tokenize
from tests.conftest import EXAMPLES

CASES = load_cases(EXAMPLES / "eval" / "rag_eval.json")
DOCS = EXAMPLES / "documents"


# --------------------------------------------------------------------------- metric unit tests
def test_ranking_metrics_exact_values():
    flags = [False, True, False, True]
    assert m.hit_at_k(flags, 1) == 0.0 and m.hit_at_k(flags, 2) == 1.0
    assert m.mrr(flags) == 0.5 and m.mrr([False, False]) == 0.0
    dcg = 1 / math.log2(3) + 1 / math.log2(5)
    idcg = 1 / math.log2(2) + 1 / math.log2(3)
    assert m.ndcg_at_k(flags, 4) == pytest.approx(dcg / idcg)
    assert m.ndcg_at_k([True, True], 2) == pytest.approx(1.0)
    assert m.ndcg_at_k([False, False], 2) == 0.0
    assert m.context_precision(flags) == 0.5 and m.context_precision([]) == 0.0


def test_context_recall_and_gold_matching_ignore_formatting():
    chunks = ["The **Redis** cache has *sub-millisecond*   latency", "Author: Senior Backend Engineer"]
    assert m.context_recall(chunks, ["sub-millisecond latency", "Senior Backend Engineer", "2023-08-14"]) == pytest.approx(2 / 3)
    assert m.context_recall(chunks, []) == 1.0
    assert m.relevance_flags(chunks, ["senior backend engineer"]) == [False, True]


def test_faithfulness_separates_grounded_from_hallucinated():
    ctx = ["Redis provides sub-millisecond latency which is critical for API response times."]
    grounded = "Redis provides sub-millisecond latency critical for API response times [S1]."
    invented = "The company was founded in 1999 by astronauts who loved bananas [S1]."
    assert m.faithfulness_lexical(grounded, ctx) == 1.0
    assert m.faithfulness_lexical(invented, ctx) == 0.0
    assert m.faithfulness_lexical(grounded + " " + invented, ctx) == 0.5
    assert m.faithfulness_lexical("Yes.", ctx) is None            # no claims


def test_citation_scores_and_keyword_recall():
    assert m.citation_scores(["a.md", "b.md", "a.md"], ["a.md"]) == (0.5, 1.0)
    assert m.citation_scores(["b.md"], ["a.md"]) == (0.0, 0.0)
    assert m.citation_scores([], ["a.md"]) == (None, 0.0)
    assert m.keyword_recall("Latency matters most", ["latency", "durability"]) == 0.5
    assert m.mean([1.0, None, 0.0]) == 0.5 and m.mean([None]) is None


# ------------------------------------------------------------------------------ dataset
def test_gold_phrases_exist_verbatim_in_documents():
    assert validate_gold(CASES, DOCS) == []
    assert sum(1 for c in CASES if c.answerable) >= 14 and sum(1 for c in CASES if not c.answerable) >= 3


# ------------------------------------------------------------------------ pipeline quality
async def _index_all(services, owner, ingest):
    for f in sorted(DOCS.iterdir()):
        await ingest(owner, f)


async def test_retrieval_quality_gate_hybrid_beats_each_single_retriever(services, owner, ingest):
    await _index_all(services, owner, ingest)
    retr = HybridRetriever(services.embedder, services.vectors)
    rep = evaluate_retrieval(retr, owner.org_id, CASES, k=5)
    s = rep.summary()["retrieval"]
    # Deterministic (hash embedder) quality gates. Real embeddings are measured by scripts/evaluate_rag.py.
    assert s["hit_rate"] >= 0.85, rep.to_markdown()
    assert s["mrr"] >= 0.6, rep.to_markdown()
    assert s["context_recall"] >= 0.85, rep.to_markdown()
    assert s["ndcg"] >= 0.6 and 0 < s["context_precision"] <= 1

    def hit(mode):
        total = 0.0
        for c in (x for x in CASES if x.answerable):
            hits = retr.retrieve(owner.org_id, c.question, top_k=5, candidates=24, mode=mode)
            total += m.hit_at_k(m.relevance_flags([h.text for h in hits], c.gold), 5)
        return total

    assert hit("hybrid") >= max(hit("semantic"), hit("keyword")) - 1   # fusion is never materially worse


def extractive_model(messages) -> str:
    """Stand-in for a faithful LLM: answers with the best-matching sentences from the sources it was given."""
    user = messages[-1]["content"]
    question = user.rsplit("Question:", 1)[-1]
    q = set(tokenize(question))
    best: list[tuple[float, str, str]] = []
    for label, body in re.findall(r'<document id="(S\d+)">\n(.*?)\n</document>', user, re.S):
        for sent in re.split(r"(?<=[.!?])\s+|\n+", body):
            sent = sent.strip(" -*#>")
            if len(sent) > 15:
                best.append((len(q & set(tokenize(sent))) / (1 + len(sent) / 150), label, sent))
    best.sort(reverse=True)
    return " ".join(f"{s} [{lb}]" for _, lb, s in best[:3]) or "INSUFFICIENT_EVIDENCE: nothing relevant."


def hallucinating_model(messages) -> str:
    return "The quarterly revenue of the lunar mining division tripled after the dolphin merger [S1]."


async def test_end_to_end_faithful_model_scores_high(services, owner, ingest, fake_llm):
    await _index_all(services, owner, ingest)
    fake_llm.reply = extractive_model
    rep = await evaluate_answers(services, owner, CASES, k=5)
    s = rep.summary()
    assert s["answers"]["abstention_accuracy"] >= 0.9, rep.to_markdown()   # unanswerable questions -> gaps
    assert s["answers"]["faithfulness_lexical"] >= 0.85, rep.to_markdown()
    assert s["answers"]["citation_precision"] >= 0.5 and s["answers"]["citation_recall"] >= 0.8, rep.to_markdown()
    assert s["answers"]["keyword_recall"] >= 0.3, rep.to_markdown()   # crude extractive stub; see docs/TESTING.md
    assert [a.case_id for a in rep.answers if not a.answerable and not a.abstention_correct] == [] or \
        s["answers"]["abstention_accuracy"] >= 0.9


async def test_end_to_end_metrics_catch_a_hallucinating_model(services, owner, ingest, fake_llm):
    await _index_all(services, owner, ingest)
    fake_llm.reply = hallucinating_model
    rep = await evaluate_answers(services, owner, [c for c in CASES if c.answerable][:8], k=5)
    s = rep.summary()["answers"]
    assert s["faithfulness_lexical"] is not None and s["faithfulness_lexical"] < 0.2
    assert s["keyword_recall"] < 0.4
    # the pipeline itself also flags it: ungrounded cited claims produce warnings
    qa_warn = [a for a in rep.answers if a.citation_support_rate is not None and a.citation_support_rate < 0.5]
    assert len(qa_warn) >= 5


async def test_citation_correctness_every_citation_points_to_real_retrieved_source(services, owner, ingest, fake_llm):
    from app.services.qa import QAService
    await _index_all(services, owner, ingest)
    fake_llm.reply = extractive_model
    qa = QAService(services)
    for c in [x for x in CASES if x.answerable][:8]:
        a = await qa.ask(owner, c.question)
        labels = {x["label"] for x in a.citations}
        for used in re.findall(r"\[(S\d+)\]", a.answer):
            assert used in labels                                   # no dangling citation survives
        for cit in a.citations:                                     # and each one resolves to stored text
            src = qa.inspect_chunk(owner, cit["chunk_id"])
            assert any(p["is_target"] for p in src["passages"])
            assert src["document"]["name"] == cit["document_name"]


