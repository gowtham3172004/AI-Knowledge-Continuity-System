"""Application configuration. Every value comes from environment variables (or a .env file).

No secret has a hard-coded default. ``SECRET_KEY`` is generated per-process in development
(sessions then do not survive restarts) and is *required* when ``APP_ENV=production``.
"""

from __future__ import annotations

import secrets
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parents[2]

LLMProviderName = Literal["groq", "gemini", "ollama"]
EmbeddingProviderName = Literal["fastembed", "ollama", "gemini", "hash"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ROOT_DIR / ".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=True
    )

    # --- application -------------------------------------------------------------------
    APP_NAME: str = "AI Knowledge Continuity System"
    APP_ENV: Literal["development", "production", "test"] = "development"
    LOG_LEVEL: str = "INFO"
    SECRET_KEY: SecretStr = SecretStr("")
    SESSION_TTL_MINUTES: int = Field(default=60 * 12, ge=5)
    ALLOW_REGISTRATION: bool = True
    AUTO_MIGRATE: bool = True  # run `alembic upgrade head` on startup
    ENABLE_UI: bool = True
    TRUST_PROXY_HEADERS: bool = False  # honour X-Forwarded-For (set true behind Render/Fly/nginx)
    PORT: int = 8080
    CORS_ORIGINS: str = ""  # comma separated; empty = same-origin only

    # --- persistence -------------------------------------------------------------------
    DATABASE_URL: str = ""  # empty -> SQLite inside DATA_DIR (see _finalise)
    DATA_DIR: Path = ROOT_DIR / "data_store"
    UPLOAD_DIR: Path | None = None  # defaults to DATA_DIR/uploads
    # "local": files on disk under UPLOAD_DIR (mount a persistent volume!).
    # "database": file bytes stored in the application database (survives ephemeral filesystems).
    STORAGE_BACKEND: Literal["local", "database"] = "local"
    MAX_UPLOAD_MB: int = Field(default=25, ge=1, le=500)
    # Fernet key (urlsafe base64, 32 bytes) used to encrypt stored DB-connection credentials.
    CREDENTIAL_ENCRYPTION_KEY: SecretStr = SecretStr("")

    # --- vector store ------------------------------------------------------------------
    QDRANT_URL: str = ""  # e.g. https://xyz.cloud.qdrant.io:6333 ; empty => embedded local mode
    QDRANT_API_KEY: SecretStr = SecretStr("")
    QDRANT_PATH: Path | None = None  # embedded mode path; defaults to DATA_DIR/qdrant
    QDRANT_COLLECTION: str = "aikcs_chunks"

    # --- embeddings (independent from the LLM provider) --------------------------------
    EMBEDDING_PROVIDER: EmbeddingProviderName = "fastembed"
    EMBEDDING_MODEL: str = "BAAI/bge-small-en-v1.5"
    EMBEDDING_OLLAMA_MODEL: str = "nomic-embed-text"
    EMBEDDING_GEMINI_MODEL: str = "text-embedding-004"

    # --- LLM gateway -------------------------------------------------------------------
    LLM_PROVIDER: LLMProviderName = "groq"
    LLM_FALLBACK_PROVIDERS: str = ""  # comma separated, tried in order when primary fails
    LLM_TIMEOUT_SECONDS: float = Field(default=60.0, gt=0)
    LLM_MAX_RETRIES: int = Field(default=2, ge=0, le=10)
    LLM_TEMPERATURE: float = Field(default=0.2, ge=0, le=2)
    LLM_MAX_TOKENS: int = Field(default=1024, ge=16)
    KEY_COOLDOWN_SECONDS: float = Field(default=60.0, ge=1)

    GROQ_API_KEYS: SecretStr = SecretStr("")  # comma separated; any number of keys
    GROQ_MODEL: str = ""
    GROQ_BASE_URL: str = "https://api.groq.com/openai/v1"

    GEMINI_API_KEY: SecretStr = SecretStr("")
    GEMINI_MODEL: str = ""
    GEMINI_BASE_URL: str = "https://generativelanguage.googleapis.com/v1beta"

    OLLAMA_BASE_URL: str = "http://localhost:11434"
    OLLAMA_MODEL: str = ""

    # --- retrieval ---------------------------------------------------------------------
    CHUNK_SIZE: int = Field(default=900, ge=100, le=4000)
    CHUNK_OVERLAP: int = Field(default=150, ge=0, le=1000)
    RETRIEVAL_TOP_K: int = Field(default=6, ge=1, le=30)
    RETRIEVAL_CANDIDATES: int = Field(default=24, ge=2, le=200)
    STALE_DOCUMENT_DAYS: int = Field(default=365, ge=1)
    # Evidence-sufficiency thresholds (tunable; calibrate with the evaluation harness, docs/TESTING.md).
    # A question is "answerable" if some retrieved chunk covers >= EVIDENCE_MIN_COVERAGE of the
    # IDF-weighted query terms OR has dense cosine similarity >= EVIDENCE_MIN_DENSE.
    EVIDENCE_MIN_COVERAGE: float = Field(default=0.5, ge=0, le=1)
    EVIDENCE_MIN_DENSE: float = Field(default=0.6, ge=0, le=1)
    EVIDENCE_PARTIAL_COVERAGE: float = Field(default=0.25, ge=0, le=1)  # in [this, MIN_COVERAGE): answer partially
    MAX_HISTORY_TURNS: int = Field(default=10, ge=0, le=30)

    # --- structured data / external databases ------------------------------------------
    QUERY_MAX_ROWS: int = Field(default=1000, ge=1, le=100_000)
    QUERY_TIMEOUT_SECONDS: float = Field(default=15.0, gt=0)
    ALLOW_PRIVATE_DB_HOSTS: bool = True  # set false on a public deployment to block SSRF to RFC1918 hosts

    # --- rate limiting -----------------------------------------------------------------
    RATE_LIMIT_PER_MINUTE: int = Field(default=120, ge=1)
    AUTH_RATE_LIMIT_PER_MINUTE: int = Field(default=10, ge=1)
    LLM_RATE_LIMIT_PER_MINUTE: int = Field(default=30, ge=1)

    @field_validator("CORS_ORIGINS", "LLM_FALLBACK_PROVIDERS")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    @model_validator(mode="after")
    def _finalise(self) -> Settings:
        if not self.SECRET_KEY.get_secret_value():
            if self.APP_ENV == "production":
                raise ValueError("SECRET_KEY must be set when APP_ENV=production")
            object.__setattr__(self, "SECRET_KEY", SecretStr(secrets.token_urlsafe(48)))
        if not self.DATABASE_URL:
            object.__setattr__(self, "DATABASE_URL", f"sqlite:///{(self.DATA_DIR / 'aikcs.db').as_posix()}")
        key = self.CREDENTIAL_ENCRYPTION_KEY.get_secret_value()
        if key:
            try:
                from cryptography.fernet import Fernet
                Fernet(key.encode())
            except Exception as e:  # noqa: BLE001 - any malformed key
                raise ValueError("CREDENTIAL_ENCRYPTION_KEY is not a valid Fernet key "
                                 "(generate one with: python -c \"from cryptography.fernet import Fernet;"
                                 "print(Fernet.generate_key().decode())\")") from e
        if self.APP_ENV == "production" and len(self.SECRET_KEY.get_secret_value()) < 32:
            raise ValueError("SECRET_KEY must be at least 32 characters in production")
        if self.UPLOAD_DIR is None:
            object.__setattr__(self, "UPLOAD_DIR", self.DATA_DIR / "uploads")
        if self.QDRANT_PATH is None:
            object.__setattr__(self, "QDRANT_PATH", self.DATA_DIR / "qdrant")
        if self.CHUNK_OVERLAP >= self.CHUNK_SIZE:
            raise ValueError("CHUNK_OVERLAP must be smaller than CHUNK_SIZE")
        return self

    # --- helpers -----------------------------------------------------------------------
    @property
    def groq_keys(self) -> list[str]:
        return [k.strip() for k in self.GROQ_API_KEYS.get_secret_value().split(",") if k.strip()]

    @property
    def fallback_providers(self) -> list[str]:
        return [p.strip().lower() for p in self.LLM_FALLBACK_PROVIDERS.split(",") if p.strip()]

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    @property
    def max_upload_bytes(self) -> int:
        return self.MAX_UPLOAD_MB * 1024 * 1024

    @property
    def is_sqlite(self) -> bool:
        return self.DATABASE_URL.startswith("sqlite")


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
