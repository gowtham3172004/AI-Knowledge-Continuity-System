"""Qdrant vector store with tenant isolation, versioned metadata and incremental updates.

Modes (chosen from settings): remote/cloud (QDRANT_URL), embedded on-disk (QDRANT_PATH),
or in-memory (tests). The collection name embeds the embedding model + dimension, so changing
embedding provider can never write vectors of the wrong size into an existing collection.
Every query and delete is filtered by ``org_id``.
"""
from __future__ import annotations

import threading
import uuid
import warnings
from dataclasses import dataclass
from typing import Any

from qdrant_client import QdrantClient
from qdrant_client.http import models as qm

from app.config import Settings, get_settings
from app.core.errors import ServiceUnavailable
from app.core.logging import get_logger
from app.rag.embeddings import Embedder

log = get_logger(__name__)


@dataclass
class VectorHit:
    chunk_id: str
    score: float
    payload: dict[str, Any]


def _pid(chunk_id: str) -> str:
    return str(uuid.UUID(chunk_id))


class VectorStore:
    def __init__(self, embedder: Embedder, settings: Settings | None = None,
                 client: QdrantClient | None = None) -> None:
        s = settings or get_settings()
        self.embedder = embedder
        self.collection = f"{s.QDRANT_COLLECTION}__{embedder.collection_suffix}"
        if client is not None:
            self.client = client
        elif s.QDRANT_URL:
            self.client = QdrantClient(url=s.QDRANT_URL,
                                       api_key=s.QDRANT_API_KEY.get_secret_value() or None, timeout=30)
        elif s.APP_ENV == "test" or str(s.QDRANT_PATH) == ":memory:":
            self.client = QdrantClient(":memory:")
        else:
            assert s.QDRANT_PATH is not None
            s.QDRANT_PATH.mkdir(parents=True, exist_ok=True)
            self.client = QdrantClient(path=str(s.QDRANT_PATH))
        self._ready = False
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ setup / health
    def ensure(self) -> None:
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            try:
                if not self.client.collection_exists(self.collection):
                    self.client.create_collection(
                        self.collection,
                        vectors_config=qm.VectorParams(size=self.embedder.dim,
                                                       distance=qm.Distance.COSINE),
                    )
                with warnings.catch_warnings():  # local mode warns that indexes are no-ops
                    warnings.simplefilter("ignore", UserWarning)
                    for field in ("org_id", "document_id", "knowledge_type", "department"):
                        self.client.create_payload_index(self.collection, field,
                                                         qm.PayloadSchemaType.KEYWORD)
                    self.client.create_payload_index(self.collection, "doc_date_ts",
                                                     qm.PayloadSchemaType.FLOAT)
            except Exception as e:  # noqa: BLE001
                raise ServiceUnavailable(f"Vector store unavailable: {type(e).__name__}: {e}") from e
            self._ready = True

    def healthy(self) -> bool:
        try:
            self.client.get_collections()
            return True
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------------- writes
    def upsert(self, org_id: str, items: list[tuple[str, list[float], dict[str, Any]]],
               batch: int = 64) -> None:
        """items: (chunk_id, vector, payload). ``org_id`` is forced into every payload."""
        self.ensure()
        points = [
            qm.PointStruct(id=_pid(cid), vector=vec, payload={**payload, "org_id": org_id,
                                                              "chunk_id": cid})
            for cid, vec, payload in items
        ]
        for i in range(0, len(points), batch):
            self.client.upsert(self.collection, points=points[i : i + batch], wait=True)

    def delete_document(self, org_id: str, document_id: str) -> None:
        self.ensure()
        self.client.delete(
            self.collection,
            points_selector=qm.FilterSelector(filter=qm.Filter(must=[
                qm.FieldCondition(key="org_id", match=qm.MatchValue(value=org_id)),
                qm.FieldCondition(key="document_id", match=qm.MatchValue(value=document_id)),
            ])), wait=True)

    def delete_org(self, org_id: str) -> None:
        self.ensure()
        self.client.delete(
            self.collection,
            points_selector=qm.FilterSelector(filter=qm.Filter(must=[
                qm.FieldCondition(key="org_id", match=qm.MatchValue(value=org_id))])), wait=True)

    # -------------------------------------------------------------------------- reads
    def _filter(self, org_id: str, *, knowledge_types: list[str] | None = None,
                document_ids: list[str] | None = None, department: str | None = None,
                since_ts: float | None = None) -> qm.Filter:
        must: list[qm.Condition] = [qm.FieldCondition(key="org_id", match=qm.MatchValue(value=org_id))]
        if knowledge_types:
            must.append(qm.FieldCondition(key="knowledge_type", match=qm.MatchAny(any=knowledge_types)))
        if document_ids:
            must.append(qm.FieldCondition(key="document_id", match=qm.MatchAny(any=document_ids)))
        if department:
            must.append(qm.FieldCondition(key="department", match=qm.MatchValue(value=department)))
        if since_ts is not None:
            must.append(qm.FieldCondition(key="doc_date_ts", range=qm.Range(gte=since_ts)))
        return qm.Filter(must=must)

    def search(self, org_id: str, vector: list[float], limit: int, **filters: Any) -> list[VectorHit]:
        self.ensure()
        res = self.client.query_points(self.collection, query=vector, limit=limit,
                                       query_filter=self._filter(org_id, **filters),
                                       with_payload=True)
        return [VectorHit(h.payload.get("chunk_id", str(h.id)), float(h.score), dict(h.payload or {}))
                for h in res.points]

    def count(self, org_id: str) -> int:
        self.ensure()
        return self.client.count(self.collection, count_filter=self._filter(org_id), exact=True).count

    def count_all(self) -> int:
        self.ensure()
        return self.client.count(self.collection, exact=True).count
