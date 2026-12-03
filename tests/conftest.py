"""Shared fixtures. Tests never touch real services unless marked ``live``."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import httpx
import pytest

# Force an isolated, deterministic environment BEFORE the app is imported.
_TMP = Path(tempfile.mkdtemp(prefix="aikcs-test-"))
os.environ.update({
    "APP_ENV": "test",
    "SECRET_KEY": "test-secret-key-not-for-production-0123456789",
    "DATABASE_URL": f"sqlite:///{(_TMP / 'test.db').as_posix()}",
    "DATA_DIR": str(_TMP),
    "EMBEDDING_PROVIDER": "hash",
    "QDRANT_URL": "",
    "GROQ_API_KEYS": "", "GROQ_MODEL": "", "GEMINI_API_KEY": "", "GEMINI_MODEL": "",
    "OLLAMA_MODEL": "",
    "RATE_LIMIT_PER_MINUTE": "100000", "AUTH_RATE_LIMIT_PER_MINUTE": "100000",
    "LLM_RATE_LIMIT_PER_MINUTE": "100000",
})

pytest_plugins = ["nicegui.testing.user_plugin"]

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def pytest_collection_modifyitems(config, items):
    if os.environ.get("RUN_LIVE_TESTS") == "1":
        return
    skip = pytest.mark.skip(reason="live test: set RUN_LIVE_TESTS=1 and provider keys")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def settings(tmp_path):
    from app.config import Settings
    from tests.dbsetup import test_database_url
    return Settings(APP_ENV="test", SECRET_KEY="t" * 48, DATABASE_URL=test_database_url() or f"sqlite:///{(tmp_path / 't.db').as_posix()}", DATA_DIR=tmp_path,
                    EMBEDDING_PROVIDER="hash", GROQ_API_KEYS="gsk_test_key_1,gsk_test_key_2",
                    GROQ_MODEL="test-model", LLM_PROVIDER="groq", LLM_MAX_RETRIES=0,
                    RATE_LIMIT_PER_MINUTE=100000, AUTH_RATE_LIMIT_PER_MINUTE=100000)


from tests.llm_fake import FakeLLM  # noqa: E402,F401


@pytest.fixture
def fake_llm():
    return FakeLLM()


@pytest.fixture
def services(settings, fake_llm):
    from qdrant_client import QdrantClient

    from app.database import init_engine
    from app.llm.gateway import LLMGateway
    from app.rag.embeddings import HashEmbedder
    from app.rag.vectorstore import VectorStore
    from app.retrieval.hybrid import bm25_cache
    from app.services.container import Services, set_services
    from app.services.storage import LocalStorage

    from tests.dbsetup import reset_database
    reset_database(settings, init_engine(settings, create_tables=True))
    bm25_cache.clear()
    import uuid
    emb = HashEmbedder()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake_llm.handler))
    gw = LLMGateway(settings, client=client)
    # TEST_QDRANT_URL=http://localhost:6333 runs the suite against a real Qdrant server (one throw-away collection per test)
    remote = os.environ.get("TEST_QDRANT_URL")
    qdrant = QdrantClient(url=remote) if remote else QdrantClient(":memory:")
    if remote:
        settings.QDRANT_COLLECTION = f"aikcs_test_{uuid.uuid4().hex[:10]}"
    vectors = VectorStore(emb, settings, client=qdrant)
    svc = Services(settings=settings, gateway=gw, embedder=emb, vectors=vectors,
                   storage=LocalStorage(settings.DATA_DIR / "uploads"))
    set_services(svc)
    yield svc
    set_services(None)
    if remote:
        try:
            qdrant.delete_collection(vectors.collection)
        except Exception:  # noqa: BLE001 - best-effort cleanup
            pass


def make_user(settings, email="owner@acme-corp.io", org="Acme Corp", role=None, org_of=None):
    """Register (or add to an existing org) and log in. Returns a Principal."""
    from app.database import session_scope
    from app.services import auth
    with session_scope() as s:
        if org_of is None:
            auth.register(s, email=email, password="CorrectHorse9!", full_name=email.split("@")[0],
                          org_name=org, settings=settings)
        else:
            auth.create_user(s, org_of, email=email, password="CorrectHorse9!",
                             full_name=email.split("@")[0], role=role or "member")
    with session_scope() as s:
        _, principal = auth.login(s, email=email, password="CorrectHorse9!", settings=settings)
    return principal


@pytest.fixture
def owner(services, settings):
    return make_user(settings)


@pytest.fixture
def other_org_owner(services, settings):
    return make_user(settings, email="boss@globex-corp.io", org="Globex")


async def ingest_file(services, principal, path: Path, *, name: str | None = None):
    from app.database import session_scope
    from app.ingestion.pipeline import IngestionService
    ing = IngestionService(services)
    with session_scope() as s:
        doc = ing.register_upload(s, principal, name or path.name, path.read_bytes())
        doc_id = doc.id
    await ing.process(doc_id)
    return doc_id


@pytest.fixture
def ingest(services):
    async def _go(principal, path, name=None):
        return await ingest_file(services, principal, Path(path), name=name)
    return _go


@pytest.fixture
def examples_dir():
    return EXAMPLES / "documents"


@pytest.fixture
def client(services, settings):
    """TestClient against the real app (no UI), sharing the fake LLM/in-memory vector store."""
    from fastapi.testclient import TestClient

    from app.main import create_app
    app = create_app(settings, services=services, start_worker=True, mount_ui=False, migrate=False)
    with TestClient(app) as c:
        yield c


def api_register(client, email="owner@acme-corp.io", org="Acme Corp", password="CorrectHorse9!"):
    r = client.post("/api/v1/auth/register", json={"email": email, "password": password, "full_name": "T",
                                                   "organization": org})
    assert r.status_code == 201, r.text
    return api_login(client, email, password)


def api_login(client, email, password="CorrectHorse9!"):
    r = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["access_token"]}


def wait_indexed(client, headers, doc_id, timeout=20.0):
    import time
    end = time.time() + timeout
    while time.time() < end:
        d = client.get(f"/api/v1/documents/{doc_id}", headers=headers).json()
        if d["status"] in ("indexed", "failed"):
            return d
        time.sleep(0.1)
    raise AssertionError("document not processed in time")


def wait_until(predicate, timeout=20.0, interval=0.1):
    """Poll until ``predicate()`` is truthy and return its value. Gap detection runs just after a document is marked
    'indexed', so tests must wait for the condition they assert on instead of assuming timing."""
    import time
    end = time.time() + timeout
    while time.time() < end:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("condition not met in time")
