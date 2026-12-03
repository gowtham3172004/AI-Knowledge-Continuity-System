"""A throw-away, fully isolated app world (temp DB, in-memory Qdrant, the example documents indexed) for evaluations."""
from __future__ import annotations

import tempfile
from pathlib import Path

from qdrant_client import QdrantClient

from app.config import Settings
from app.database import init_engine, session_scope
from app.ingestion.pipeline import IngestionService
from app.llm.gateway import LLMGateway
from app.rag.embeddings import get_embedder
from app.rag.vectorstore import VectorStore
from app.services import auth
from app.services.auth import Principal
from app.services.container import Services, set_services
from app.services.storage import LocalStorage

ROOT = Path(__file__).resolve().parents[2]


async def build_eval_world(embedding: str | None = None, *, index_examples: bool = True) -> tuple[Services, Principal]:
    """LLM provider keys come from the environment as usual; everything else is isolated from your real data."""
    tmp = Path(tempfile.mkdtemp(prefix="aikcs-eval-"))
    overrides = dict(APP_ENV="test", DATA_DIR=tmp, DATABASE_URL=f"sqlite:///{(tmp / 'eval.db').as_posix()}",
                     SECRET_KEY="eval-" + "x" * 40, QDRANT_URL="")
    if embedding:
        overrides["EMBEDDING_PROVIDER"] = embedding
    settings = Settings(**overrides)
    init_engine(settings, create_tables=True)
    emb = get_embedder(settings)
    svc = Services(settings=settings, gateway=LLMGateway(settings), embedder=emb,
                   vectors=VectorStore(emb, settings, client=QdrantClient(":memory:")), storage=LocalStorage(tmp / "uploads"))
    set_services(svc)
    with session_scope() as s:
        auth.register(s, email="eval@eval-org.io", password="EvalPassw0rd!x", full_name="Eval", org_name="Eval Org", settings=settings)
    with session_scope() as s:
        _, principal = auth.login(s, email="eval@eval-org.io", password="EvalPassw0rd!x", settings=settings)
    if index_examples:
        ing = IngestionService(svc)
        for f in sorted((ROOT / "examples" / "documents").iterdir()):
            with session_scope() as s:
                doc_id = ing.register_upload(s, principal, f.name, f.read_bytes()).id
            await ing.process(doc_id)
    return svc, principal
