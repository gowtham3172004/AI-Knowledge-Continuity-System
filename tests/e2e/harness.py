"""Builds an isolated app world (DB, vector store, fake LLM) for NiceGUI user-simulation tests."""
from __future__ import annotations

import tempfile
from pathlib import Path

import httpx
from qdrant_client import QdrantClient

from app.config import Settings
from app.database import init_engine
from app.llm.gateway import LLMGateway
from app.rag.embeddings import HashEmbedder
from app.rag.vectorstore import VectorStore
from app.retrieval.hybrid import bm25_cache
from app.services.container import Services, set_services
from app.services.storage import LocalStorage
from tests.llm_fake import FakeLLM

FAKE = FakeLLM()
CURRENT: dict = {}


def build_world(*, llm_configured: bool = True) -> Services:
    tmp = Path(tempfile.mkdtemp(prefix="aikcs-ui-"))
    kw = dict(GROQ_API_KEYS="gsk_ui_test_key", GROQ_MODEL="ui-model", LLM_PROVIDER="groq") if llm_configured else {}
    from tests.dbsetup import reset_database, test_database_url
    settings = Settings(APP_ENV="test", SECRET_KEY="u" * 48, DATABASE_URL=test_database_url() or f"sqlite:///{(tmp / 'ui.db').as_posix()}",
                        DATA_DIR=tmp, EMBEDDING_PROVIDER="hash", LLM_MAX_RETRIES=0, **kw)
    reset_database(settings, init_engine(settings, create_tables=True))
    bm25_cache.clear()
    FAKE.__init__()  # fresh scripted behaviour for every test world
    emb = HashEmbedder()
    gw = LLMGateway(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(FAKE.handler)))
    svc = Services(settings=settings, gateway=gw, embedder=emb, vectors=VectorStore(emb, settings, client=QdrantClient(":memory:")),
                   storage=LocalStorage(tmp / "uploads"))
    set_services(svc)
    CURRENT["services"], CURRENT["settings"] = svc, settings
    return svc
