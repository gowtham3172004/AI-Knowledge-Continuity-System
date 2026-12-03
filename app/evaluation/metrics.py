"""RAG evaluation metrics. All are computed from retrieved text/answers against gold evidence —
nothing is estimated by a model unless explicitly noted (``llm_faithfulness`` in runner.py).

Definitions
-----------
* A retrieved chunk is **relevant** if it contains at least one gold evidence phrase (whitespace/case-insensitive).
* hit@k      1 if any of the first k chunks is relevant.
* MRR        1/rank of the first relevant chunk (0 if none).
* nDCG@k     binary-relevance normalised discounted cumulative gain.
* context precision@k   relevant chunks / k_retrieved (how much of the context is useful).
* context recall        gold phrases found in the union of retrieved chunks / total gold phrases.
* faithfulness (lexical)   share of answer sentences whose content words are >= `threshold` covered by the
                           retrieved context. A transparent proxy for "is the answer grounded"; use the
                           optional LLM judge for semantic grounding.
* citation precision   cited sources that are relevant / cited sources.
* citation recall      1 if at least one gold document is cited.
* keyword recall       expected keywords present in the answer / expected keywords.
"""
from __future__ import annotations

import math
import re

from app.core.textnorm import norm_match
from app.retrieval.hybrid import tokenize

_MARK = re.compile(r"\[S\d+\]")
_SENT = re.compile(r"(?<=[.!?])\s+|\n+")


def contains_gold(text: str, gold: list[str]) -> bool:
    t = norm_match(text)
    return any(norm_match(g) in t for g in gold)


def relevance_flags(chunks: list[str], gold: list[str]) -> list[bool]:
    return [contains_gold(c, gold) for c in chunks]


def hit_at_k(flags: list[bool], k: int) -> float:
    return 1.0 if any(flags[:k]) else 0.0


def mrr(flags: list[bool]) -> float:
    for i, f in enumerate(flags, 1):
        if f:
            return 1.0 / i
    return 0.0


def ndcg_at_k(flags: list[bool], k: int, n_relevant_total: int | None = None) -> float:
    gains = [1.0 if f else 0.0 for f in flags[:k]]
    dcg = sum(g / math.log2(i + 2) for i, g in enumerate(gains))
    ideal_n = min(k, n_relevant_total if n_relevant_total is not None else sum(flags))
    idcg = sum(1.0 / math.log2(i + 2) for i in range(ideal_n))
    return dcg / idcg if idcg else 0.0


def context_precision(flags: list[bool]) -> float:
    return sum(flags) / len(flags) if flags else 0.0


def context_recall(chunks: list[str], gold: list[str]) -> float:
    if not gold:
        return 1.0
    joined = norm_match(" ".join(chunks))
    return sum(1 for g in gold if norm_match(g) in joined) / len(gold)


def faithfulness_lexical(answer: str, context: list[str], threshold: float = 0.6) -> float | None:
    """Share of substantive answer sentences grounded in ``context``; None if the answer has no claims."""
    ctx_words = set()
    for c in context:
        ctx_words |= set(tokenize(c))
    n = ok = 0
    for sent in _SENT.split(_MARK.sub("", answer)):
        words = set(tokenize(sent))
        if len(words) < 4:
            continue
        n += 1
        if len(words & ctx_words) / len(words) >= threshold:
            ok += 1
    return ok / n if n else None


def citation_scores(cited_docs: list[str], gold_docs: list[str]) -> tuple[float | None, float]:
    """(precision, recall-at-least-one). precision is None when nothing was cited."""
    if not cited_docs:
        return None, 0.0
    uniq = list(dict.fromkeys(cited_docs))
    precision = sum(1 for d in uniq if d in gold_docs) / len(uniq)
    recall = 1.0 if any(d in gold_docs for d in uniq) else 0.0
    return precision, recall


def keyword_recall(answer: str, keywords: list[str]) -> float:
    if not keywords:
        return 1.0
    a = norm_match(answer)
    return sum(1 for k in keywords if k.lower() in a) / len(keywords)


def mean(xs: list[float | None]) -> float | None:
    vals = [x for x in xs if x is not None]
    return sum(vals) / len(vals) if vals else None
