"""Evidence assessment: how well do the retrieved passages cover a question? (measured, not guessed)"""
from __future__ import annotations

from dataclasses import dataclass

from app.config import Settings
from app.retrieval.hybrid import Candidate, tokenize


@dataclass
class Evidence:
    level: str            # strong | partial | none
    best_coverage: float  # share of the question's (stemmed, stop-word-free) terms found in the best passage
    best_dense: float
    best_hits: int
    n_chunks: int

    @property
    def sufficient(self) -> bool:
        return self.level != "none"


def assess_evidence(cands: list[Candidate], query: str, settings: Settings) -> Evidence:
    """strong: a passage covers >= EVIDENCE_MIN_COVERAGE of the query terms OR has dense similarity >= EVIDENCE_MIN_DENSE.
    partial: coverage >= EVIDENCE_PARTIAL_COVERAGE with at least two matching terms (one shared word is noise).
    none: otherwise."""
    q_terms = set(tokenize(query))
    best_cov, best_dense, best_hits = 0.0, 0.0, 0
    for c in cands:
        if q_terms:
            hits = len(q_terms & set(tokenize(c.text)))
            best_hits = max(best_hits, hits)
            best_cov = max(best_cov, hits / len(q_terms))
        best_dense = max(best_dense, c.dense_score or 0.0)
    strong = bool(cands) and (best_cov >= settings.EVIDENCE_MIN_COVERAGE or best_dense >= settings.EVIDENCE_MIN_DENSE)
    partial = bool(cands) and best_cov >= settings.EVIDENCE_PARTIAL_COVERAGE and best_hits >= 2
    level = "strong" if strong else ("partial" if partial else "none")
    return Evidence(level, best_cov, best_dense, best_hits, len(cands))


def assess_multi(cands: list[Candidate], queries: list[str], settings: Settings) -> Evidence:
    """Evidence for a (possibly multi-part) question.

    With one query this is ``assess_evidence``. With sub-questions every part is assessed separately against the retrieved
    passages: all parts strongly covered → strong; some parts covered → *partial* (the answer must say what is missing);
    no part covered → none. Judging a compound question as a whole would under-count each half.
    """
    whole = assess_evidence(cands, queries[0], settings)
    if len(queries) < 2:
        return whole
    parts = [assess_evidence(cands, q, settings) for q in queries[1:]]
    best = max(parts + [whole], key=lambda e: (e.best_coverage, e.best_dense))
    if all(e.level == "strong" for e in parts):
        level = "strong"
    elif any(e.level != "none" for e in parts + [whole]):
        level = "partial" if whole.level != "strong" else "strong"
    else:
        level = "none"
    return Evidence(level, best.best_coverage, best.best_dense, best.best_hits, len(cands))
