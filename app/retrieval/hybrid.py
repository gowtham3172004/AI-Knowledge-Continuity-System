"""Hybrid retrieval: dense (Qdrant) + BM25, reciprocal-rank fusion, metadata filters, reranking.

All retrieval is tenant-scoped: Qdrant filters on ``org_id`` and the BM25 index is built per
organization from the SQL ``chunks`` table (only chunks of *current* documents).
"""
from __future__ import annotations

import math
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache

import snowballstemmer
from rank_bm25 import BM25Okapi
from sqlalchemy import select

from app.database import session_scope
from app.models import Chunk, Document
from app.rag.embeddings import Embedder
from app.rag.vectorstore import VectorStore

_TOKEN = re.compile(r"[a-z0-9][a-z0-9_.\-]*")
STOPWORDS = frozenset("""a an the and or of to in on for with is are was were be been it its this that these those
as at by from we our you your i they them their what which who whom how why when where do does did can could should would
will shall may might not no yes if then than so such into about over under per vs via""".split())


_stemmer = snowballstemmer.stemmer("english")


@lru_cache(maxsize=50_000)
def _stem(token: str) -> str:
    return _stemmer.stemWord(token) if token.isalpha() else token


def tokenize(text: str) -> list[str]:
    """Lower-case, drop stop-words, light English stemming (so 'caching' matches 'cache')."""
    toks = [t.strip(".-_") for t in _TOKEN.findall(text.lower())]
    return [_stem(t) for t in toks if t and t not in STOPWORDS]


@dataclass
class Candidate:
    chunk_id: str
    document_id: str
    document_name: str
    text: str
    ordinal: int
    page: int | None
    section: str | None
    knowledge_type: str | None
    version: int
    dense_score: float | None = None   # cosine similarity (0..1)
    bm25_score: float | None = None    # raw BM25
    dense_rank: int | None = None
    bm25_rank: int | None = None
    fused_score: float = 0.0           # RRF
    rerank_score: float = 0.0
    boosted_by: str | None = None
    doc_date: datetime | None = None
    extra: dict = field(default_factory=dict)


@dataclass
class _OrgIndex:
    chunk_ids: list[str]
    bm25: BM25Okapi | None
    rows: dict[str, Candidate]


class BM25Cache:
    """Per-organization BM25 indexes, rebuilt lazily after ``invalidate(org_id)``."""

    def __init__(self) -> None:
        self._idx: dict[str, _OrgIndex] = {}
        self._lock = threading.Lock()

    def invalidate(self, org_id: str) -> None:
        with self._lock:
            self._idx.pop(org_id, None)

    def clear(self) -> None:
        with self._lock:
            self._idx.clear()

    def get(self, org_id: str) -> _OrgIndex:
        with self._lock:
            idx = self._idx.get(org_id)
        if idx is not None:
            return idx
        with session_scope() as s:
            rows = s.execute(
                select(Chunk, Document)
                .join(Document, Document.id == Chunk.document_id)
                .where(Chunk.org_id == org_id, Document.org_id == org_id,
                       Document.is_current.is_(True), Document.status == "indexed")
                .order_by(Document.id, Chunk.ordinal)
            ).all()
            cands: dict[str, Candidate] = {}
            for c, d in rows:
                cands[c.id] = Candidate(
                    chunk_id=c.id, document_id=d.id, document_name=d.original_name, text=c.text,
                    ordinal=c.ordinal, page=c.page, section=c.section,
                    knowledge_type=c.knowledge_type or d.knowledge_type, version=d.version,
                    doc_date=d.source_date or d.uploaded_at, extra={"department": d.department})
        ids = list(cands)
        from app.ingestion.chunking import contextual_text  # same header the embedder saw
        corpus = [tokenize(contextual_text(cands[i].document_name, cands[i].section, cands[i].text)) or ["_"]
                  for i in ids]
        built = _OrgIndex(ids, BM25Okapi(corpus) if corpus else None, cands)
        with self._lock:
            self._idx[org_id] = built
        return built


bm25_cache = BM25Cache()


@dataclass
class RetrievalFilters:
    knowledge_types: list[str] | None = None
    document_ids: list[str] | None = None
    department: str | None = None
    since: datetime | None = None


class HybridRetriever:
    def __init__(self, embedder: Embedder, vectors: VectorStore, cache: BM25Cache | None = None) -> None:
        self.embedder = embedder
        self.vectors = vectors
        self.cache = cache or bm25_cache

    # ------------------------------------------------------------------ individual retrievers
    def dense(self, org_id: str, query: str, limit: int, f: RetrievalFilters) -> list[tuple[str, float]]:
        vec = self.embedder.embed_query(query)
        hits = self.vectors.search(
            org_id, vec, limit, knowledge_types=f.knowledge_types, document_ids=f.document_ids,
            department=f.department, since_ts=f.since.timestamp() if f.since else None)
        return [(h.chunk_id, h.score) for h in hits]

    def sparse(self, org_id: str, query: str, limit: int, f: RetrievalFilters) -> list[tuple[str, float]]:
        idx = self.cache.get(org_id)
        toks = tokenize(query)
        if idx.bm25 is None or not toks:
            return []
        scores = idx.bm25.get_scores(toks)
        ranked = sorted(zip(idx.chunk_ids, scores), key=lambda x: -x[1])
        out: list[tuple[str, float]] = []
        for cid, sc in ranked:
            if sc <= 0:
                break
            c = idx.rows[cid]
            if f.knowledge_types and c.knowledge_type not in f.knowledge_types:
                continue
            if f.document_ids and c.document_id not in f.document_ids:
                continue
            if f.department and c.extra.get("department") != f.department:
                continue
            if f.since and c.doc_date and c.doc_date < f.since:
                continue
            out.append((cid, float(sc)))
            if len(out) >= limit:
                break
        return out

    # ---------------------------------------------------------------------------- full pipeline
    def retrieve(self, org_id: str, query: str, *, top_k: int, candidates: int,
                 filters: RetrievalFilters | None = None, boost_types: list[str] | None = None,
                 mode: str = "hybrid", rrf_k: int = 60) -> list[Candidate]:
        f = filters or RetrievalFilters()
        idx = self.cache.get(org_id)
        dense = self.dense(org_id, query, candidates, f) if mode in ("hybrid", "semantic") else []
        sparse = self.sparse(org_id, query, candidates, f) if mode in ("hybrid", "keyword") else []
        pool: dict[str, Candidate] = {}
        for rank, (cid, sc) in enumerate(dense, 1):
            base = idx.rows.get(cid)
            if base is None:  # vector for a chunk no longer current/indexed -> ignore
                continue
            c = pool.setdefault(cid, _clone(base))
            c.dense_score, c.dense_rank = sc, rank
        for rank, (cid, sc) in enumerate(sparse, 1):
            base = idx.rows.get(cid)
            if base is None:
                continue
            c = pool.setdefault(cid, _clone(base))
            c.bm25_score, c.bm25_rank = sc, rank
        for c in pool.values():
            c.fused_score = (1 / (rrf_k + c.dense_rank) if c.dense_rank else 0.0) + \
                            (1 / (rrf_k + c.bm25_rank) if c.bm25_rank else 0.0)
        return rerank(query, list(pool.values()), top_k=top_k, boost_types=boost_types)


def _clone(c: Candidate) -> Candidate:
    return Candidate(**{**c.__dict__, "extra": dict(c.extra)})


clone_candidate = _clone


def rerank(query: str, cands: list[Candidate], *, top_k: int, boost_types: list[str] | None = None,
           boost: float = 1.25) -> list[Candidate]:
    """Transparent heuristic reranker (no model download needed).

    score = fused rank score (normalised) + IDF-weighted query-term coverage + exact-phrase bonus,
    optionally multiplied by ``boost`` when the chunk's knowledge type matches the query intent.
    Every component is derived from the text/ranks, none is invented.
    """
    if not cands:
        return []
    q_terms = list(dict.fromkeys(tokenize(query)))
    n = len(cands)
    df = {t: sum(1 for c in cands if t in set(tokenize(c.text))) for t in q_terms}
    idf = {t: math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) for t in q_terms}
    idf_total = sum(idf.values()) or 1.0
    max_fused = max(c.fused_score for c in cands) or 1.0
    q_bigrams = {f"{a} {b}" for a, b in zip(q_terms, q_terms[1:])}
    for c in cands:
        toks = set(tokenize(c.text))
        coverage = sum(idf[t] for t in q_terms if t in toks) / idf_total
        low = " ".join(tokenize(c.text))
        phrase = (sum(1 for bg in q_bigrams if bg in low) / len(q_bigrams)) if q_bigrams else 0.0
        c.rerank_score = 0.5 * (c.fused_score / max_fused) + 0.4 * coverage + 0.1 * phrase
        if boost_types and c.knowledge_type in boost_types:
            c.rerank_score *= boost
            c.boosted_by = c.knowledge_type
    cands.sort(key=lambda c: -c.rerank_score)
    return cands[:top_k]
