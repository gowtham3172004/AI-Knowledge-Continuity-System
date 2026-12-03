"""Embedding providers — configured independently of the chat LLM provider.

* ``fastembed``  ONNX models, no torch, runs on CPU (default for production).
* ``ollama``     local embedding models through the Ollama server.
* ``gemini``     Gemini embedding API.
* ``hash``       deterministic feature-hashing vectors. Lexical, NOT semantic: used for tests,
                 offline demos and CI so that retrieval behaviour is reproducible.

Embedders are synchronous (ingestion runs in worker threads); async callers use ``asyncio.to_thread``.
"""
from __future__ import annotations

import hashlib
import math
import re
import threading
from abc import ABC, abstractmethod

import httpx

from app.config import Settings, get_settings
from app.core.errors import ServiceUnavailable

_WORD = re.compile(r"[A-Za-z0-9_]+")


class Embedder(ABC):
    name: str = ""

    @property
    @abstractmethod
    def dim(self) -> int: ...

    @abstractmethod
    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]

    @property
    def collection_suffix(self) -> str:
        slug = re.sub(r"[^a-z0-9]+", "_", self.name.lower()).strip("_")
        return f"{slug}_{self.dim}"


class HashEmbedder(Embedder):
    """Signed feature hashing over unigrams and bigrams, L2-normalised."""

    def __init__(self, dim: int = 384) -> None:
        self._dim = dim
        self.name = "hash"

    @property
    def dim(self) -> int:
        return self._dim

    def _vec(self, text: str) -> list[float]:
        toks = [t.lower() for t in _WORD.findall(text)]
        feats = toks + [f"{a}_{b}" for a, b in zip(toks, toks[1:])]
        v = [0.0] * self._dim
        for f in feats:
            h = hashlib.md5(f.encode()).digest()
            idx = int.from_bytes(h[:4], "little") % self._dim
            sign = 1.0 if h[4] & 1 else -1.0
            v[idx] += sign * (2.0 if "_" in f else 1.0)
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]


class FastEmbedder(Embedder):
    def __init__(self, model: str) -> None:
        self.name = f"fastembed:{model}"
        self._model_name = model
        self._model = None
        self._dim: int | None = None
        self._lock = threading.Lock()

    def _load(self):
        with self._lock:
            if self._model is None:
                try:
                    from fastembed import TextEmbedding
                except ImportError as e:  # pragma: no cover
                    raise ServiceUnavailable("fastembed is not installed") from e
                try:
                    self._model = TextEmbedding(model_name=self._model_name)
                except Exception as e:  # noqa: BLE001 - download/network/model-name errors
                    raise ServiceUnavailable(
                        f"Could not load embedding model '{self._model_name}': {type(e).__name__}: {e}"
                    ) from e
                self._dim = len(next(iter(self._model.embed(["probe"]))))
        return self._model

    @property
    def dim(self) -> int:
        self._load()
        assert self._dim is not None
        return self._dim

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        model = self._load()
        return [v.tolist() for v in model.embed(texts)]


class OllamaEmbedder(Embedder):
    def __init__(self, base_url: str, model: str, timeout: float = 60.0) -> None:
        self.name = f"ollama:{model}"
        self._url = base_url.rstrip("/")
        self._model = model
        self._timeout = timeout
        self._dim: int | None = None

    @property
    def dim(self) -> int:
        if self._dim is None:
            self._dim = len(self.embed_documents(["probe"])[0])
        return self._dim

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        try:
            r = httpx.post(f"{self._url}/api/embed", json={"model": self._model, "input": texts},
                           timeout=self._timeout)
            r.raise_for_status()
            return r.json()["embeddings"]
        except (httpx.HTTPError, KeyError) as e:
            raise ServiceUnavailable(f"Ollama embedding request failed: {type(e).__name__}") from e


class GeminiEmbedder(Embedder):
    def __init__(self, api_key: str, model: str, base_url: str, timeout: float = 60.0) -> None:
        self.name = f"gemini:{model}"
        self._key, self._model, self._url, self._timeout = api_key, model, base_url.rstrip("/"), timeout
        self._dim: int | None = None

    @property
    def dim(self) -> int:
        if self._dim is None:
            self._dim = len(self.embed_documents(["probe"])[0])
        return self._dim

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), 100):
            batch = texts[i : i + 100]
            body = {"requests": [{"model": f"models/{self._model}", "content": {"parts": [{"text": t}]}}
                                 for t in batch]}
            try:
                r = httpx.post(f"{self._url}/models/{self._model}:batchEmbedContents", json=body,
                               headers={"x-goog-api-key": self._key}, timeout=self._timeout)
                r.raise_for_status()
                out.extend(e["values"] for e in r.json()["embeddings"])
            except (httpx.HTTPError, KeyError) as e:
                raise ServiceUnavailable(f"Gemini embedding request failed: {type(e).__name__}") from e
        return out


_cache: dict[str, Embedder] = {}
_cache_lock = threading.Lock()


def build_embedder(settings: Settings | None = None) -> Embedder:
    s = settings or get_settings()
    p = s.EMBEDDING_PROVIDER
    if p == "hash":
        return HashEmbedder()
    if p == "fastembed":
        return FastEmbedder(s.EMBEDDING_MODEL)
    if p == "ollama":
        return OllamaEmbedder(s.OLLAMA_BASE_URL, s.EMBEDDING_OLLAMA_MODEL, s.LLM_TIMEOUT_SECONDS)
    if p == "gemini":
        key = s.GEMINI_API_KEY.get_secret_value()
        if not key:
            raise ServiceUnavailable("EMBEDDING_PROVIDER=gemini requires GEMINI_API_KEY")
        return GeminiEmbedder(key, s.EMBEDDING_GEMINI_MODEL, s.GEMINI_BASE_URL, s.LLM_TIMEOUT_SECONDS)
    raise ServiceUnavailable(f"Unknown embedding provider {p}")


def get_embedder(settings: Settings | None = None) -> Embedder:
    s = settings or get_settings()
    key = f"{s.EMBEDDING_PROVIDER}|{s.EMBEDDING_MODEL}|{s.EMBEDDING_OLLAMA_MODEL}|{s.EMBEDDING_GEMINI_MODEL}"
    with _cache_lock:
        if key not in _cache:
            _cache[key] = build_embedder(s)
        return _cache[key]
