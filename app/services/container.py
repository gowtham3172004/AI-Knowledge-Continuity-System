"""Service container (dependency injection root). Built once per process; tests build their own."""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any

from app.config import Settings, get_settings
from app.core.ratelimit import RateLimiter
from app.llm.gateway import LLMGateway
from app.rag.embeddings import Embedder, get_embedder
from app.rag.vectorstore import VectorStore
from app.services.storage import Storage, get_storage


@dataclass
class Services:
    settings: Settings
    gateway: LLMGateway
    embedder: Embedder
    vectors: VectorStore
    storage: Storage
    worker: Any = None  # IngestWorker, set by the app lifespan
    qa: Any = None      # QAService singleton (see QAService.of)
    limiter_api: RateLimiter = field(init=False)
    limiter_auth: RateLimiter = field(init=False)
    limiter_llm: RateLimiter = field(init=False)

    def __post_init__(self) -> None:
        s = self.settings
        self.limiter_api = RateLimiter(s.RATE_LIMIT_PER_MINUTE)
        self.limiter_auth = RateLimiter(s.AUTH_RATE_LIMIT_PER_MINUTE)
        self.limiter_llm = RateLimiter(s.LLM_RATE_LIMIT_PER_MINUTE)


_services: Services | None = None
_lock = threading.Lock()


def build_services(settings: Settings | None = None, **overrides) -> Services:
    s = settings or get_settings()
    from app.services.usage import persist_usage_record

    embedder = overrides.get("embedder") or get_embedder(s)
    return Services(
        settings=s,
        gateway=overrides.get("gateway") or LLMGateway(s, usage_hook=persist_usage_record),
        embedder=embedder,
        vectors=overrides.get("vectors") or VectorStore(embedder, s),
        storage=overrides.get("storage") or get_storage(s),
    )


def get_services() -> Services:
    global _services
    with _lock:
        if _services is None:
            _services = build_services()
        return _services


def set_services(services: Services | None) -> None:
    global _services
    with _lock:
        _services = services
