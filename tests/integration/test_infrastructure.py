"""Storage backends, vector-store isolation, background worker recovery, embeddings, settings."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from app.config import Settings
from app.core.errors import NotFound
from app.database import session_scope
from app.ingestion.pipeline import IngestionService
from app.models import Document, FileBlob
from app.rag.embeddings import HashEmbedder, build_embedder
from app.services.storage import DatabaseStorage, LocalStorage, get_storage
from app.workers.ingest_worker import IngestWorker


# --------------------------------------------------------------------------------- storage
def test_local_storage_roundtrip_and_traversal_blocked(tmp_path):
    st = LocalStorage(tmp_path)
    key = st.put("org1", "a.txt", b"hello")
    assert key == "org1/a.txt" and st.get("org1", key) == b"hello"
    for bad in ["org2/a.txt", "org1/../org2/a.txt", "../secret", "org1\\..\\x", "/etc/passwd"]:
        with pytest.raises(NotFound):
            st.get("org1", bad)
    st.delete("org1", key)
    with pytest.raises(NotFound):
        st.get("org1", key)
    st.delete("org1", key)  # idempotent


def test_database_storage_persists_and_isolates_tenants(services):
    st = DatabaseStorage()
    key = st.put("orgA", "f.bin", b"\x00\x01payload")
    assert st.get("orgA", key) == b"\x00\x01payload"
    st.put("orgA", "f.bin", b"v2")                       # overwrite
    assert st.get("orgA", key) == b"v2"
    with pytest.raises(NotFound):
        st.get("orgB", key)                              # another tenant cannot read it
    with pytest.raises(NotFound):
        st.delete("orgB", key)                           # ...nor delete it
    assert st.get("orgA", key) == b"v2"
    st.delete("orgA", key)
    with session_scope() as s:
        assert s.scalar(select(FileBlob)) is None


def test_storage_backend_selection(tmp_path):
    assert isinstance(get_storage(Settings(APP_ENV="test", SECRET_KEY="k" * 48, DATA_DIR=tmp_path)), LocalStorage)
    assert isinstance(get_storage(Settings(APP_ENV="test", SECRET_KEY="k" * 48, DATA_DIR=tmp_path,
                                           STORAGE_BACKEND="database")), DatabaseStorage)


async def test_full_ingestion_with_database_storage_backend(services, owner, examples_dir):
    """The whole pipeline works when files live in the database (the setting recommended for ephemeral hosts)."""
    services.storage = DatabaseStorage()
    ing = IngestionService(services)
    with session_scope() as s:
        doc_id = ing.register_upload(s, owner, "architecture_decisions.md",
                                     (examples_dir / "architecture_decisions.md").read_bytes()).id
    await ing.process(doc_id)
    with session_scope() as s:
        assert s.get(Document, doc_id).status == "indexed"
        assert s.scalar(select(FileBlob)) is not None


# ------------------------------------------------------------------------------ vector store
def test_vector_store_org_filter_is_enforced_on_search_and_delete(services):
    vs, emb = services.vectors, services.embedder
    docs = {"orgA": ("c" * 32, "Alpha secret roadmap discussion"), "orgB": ("d" * 32, "Bravo budget secret numbers")}
    for org, (cid, text) in docs.items():
        vs.upsert(org, [(cid, emb.embed_query(text), {"document_id": "doc-" + org, "knowledge_type": "explicit"})])
    q = emb.embed_query("secret")
    assert {h.payload["org_id"] for h in vs.search("orgA", q, 10)} == {"orgA"}
    assert {h.payload["org_id"] for h in vs.search("orgB", q, 10)} == {"orgB"}
    assert vs.search("orgC", q, 10) == []
    vs.delete_document("orgB", "doc-orgA")               # wrong org: must not delete A's vectors
    assert vs.count("orgA") == 1
    vs.delete_document("orgA", "doc-orgA")
    assert vs.count("orgA") == 0 and vs.count("orgB") == 1


def test_vector_store_payload_cannot_override_org_id(services):
    emb = services.embedder
    services.vectors.upsert("orgA", [("e" * 32, emb.embed_query("x"), {"org_id": "orgB", "document_id": "d"})])
    assert services.vectors.count("orgA") == 1 and services.vectors.count("orgB") == 0


def test_collection_name_tracks_embedding_model(services, settings):
    from qdrant_client import QdrantClient

    from app.rag.vectorstore import VectorStore

    class Fake(HashEmbedder):
        def __init__(self):
            super().__init__(dim=64)
            self.name = "other-model"

    client = QdrantClient(":memory:")
    a = VectorStore(HashEmbedder(), settings, client=client)
    b = VectorStore(Fake(), settings, client=client)
    a.ensure()
    b.ensure()
    assert a.collection != b.collection and a.collection.endswith("hash_384") and b.collection.endswith("other_model_64")


# ------------------------------------------------------------------------------- embeddings
def test_hash_embedder_is_deterministic_normalised_and_lexically_meaningful():
    e = HashEmbedder()
    v1, v2 = e.embed_query("redis caching latency"), e.embed_query("redis caching latency")
    assert v1 == v2 and len(v1) == 384 and abs(sum(x * x for x in v1) - 1) < 1e-9
    near, far = e.embed_query("redis caching speed"), e.embed_query("quarterly lunar mining budget")
    dot = lambda a, b: sum(x * y for x, y in zip(a, b))  # noqa: E731
    assert dot(v1, near) > dot(v1, far)


def test_embedding_provider_is_independent_of_llm_provider(tmp_path):
    s = Settings(APP_ENV="test", SECRET_KEY="k" * 48, DATA_DIR=tmp_path, LLM_PROVIDER="groq", EMBEDDING_PROVIDER="hash")
    assert isinstance(build_embedder(s), HashEmbedder)
    g = Settings(APP_ENV="test", SECRET_KEY="k" * 48, DATA_DIR=tmp_path, EMBEDDING_PROVIDER="gemini")
    with pytest.raises(Exception, match="GEMINI_API_KEY"):
        build_embedder(g)


def test_ollama_embedder_uses_configured_endpoint(monkeypatch):
    import httpx

    from app.rag.embeddings import OllamaEmbedder
    seen = {}

    def fake_post(url, json, timeout):
        seen["url"], seen["body"] = url, json
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2, 0.3] for _ in json["input"]]},
                              request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", fake_post)
    e = OllamaEmbedder("http://ollama:11434/", "nomic-embed-text")
    assert e.dim == 3 and e.embed_documents(["a", "b"]) == [[0.1, 0.2, 0.3]] * 2
    assert seen["url"] == "http://ollama:11434/api/embed" and seen["body"]["model"] == "nomic-embed-text"


# ----------------------------------------------------------------------------------- worker
async def test_worker_processes_queue_and_recovers_after_restart(services, owner, examples_dir):
    ing = IngestionService(services)
    ids = []
    with session_scope() as s:                           # documents left "queued"/"processing" by a crash
        for name in ("architecture_decisions.md", "employee_exit_knowledge.txt"):
            ids.append(ing.register_upload(s, owner, name, (examples_dir / name).read_bytes()).id)
        s.get(Document, ids[1]).status = "processing"
    worker = IngestWorker(services)
    await worker.start()                                  # startup recovery re-queues both
    await asyncio.wait_for(worker.join(), 30)
    with session_scope() as s:
        assert [s.get(Document, i).status for i in ids] == ["indexed", "indexed"]
    assert worker.status()["queued"] == 0
    await worker.stop()


async def test_failed_documents_are_recorded_not_raised(services, owner):
    ing = IngestionService(services)
    with session_scope() as s:
        doc = ing.register_upload(s, owner, "broken.txt", b"hello world this is fine text")
        doc_id = doc.id
        key = doc.storage_key
    services.storage.delete(owner.org_id, key)             # simulate lost file
    await ing.process(doc_id)                              # must not raise
    with session_scope() as s:
        d = s.get(Document, doc_id)
        assert d.status == "failed" and "NotFound" in d.error


async def test_reprocessing_does_not_leave_stale_vectors(services, owner, ingest, examples_dir):
    doc_id = await ingest(owner, examples_dir / "architecture_decisions.md")
    with session_scope() as s:
        n = s.get(Document, doc_id).chunk_count
    await IngestionService(services).process(doc_id)
    await IngestionService(services).process(doc_id)
    assert services.vectors.count(owner.org_id) == n
