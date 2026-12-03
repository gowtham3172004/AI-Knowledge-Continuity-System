"""Deployment sanity checks: configuration that is legal but likely wrong for a production deployment.

Fatal problems (missing/short SECRET_KEY, malformed encryption key) are rejected when ``Settings`` is built; everything here is
advice that is logged at startup and shown on the System page, so a misconfigured deployment is visible immediately.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.config.settings import Settings


@dataclass(frozen=True)
class ConfigIssue:
    level: str      # warning | info
    code: str
    message: str


def config_issues(s: Settings, *, llm_configured: bool) -> list[ConfigIssue]:
    issues: list[ConfigIssue] = []
    prod = s.APP_ENV == "production"

    def add(level: str, code: str, msg: str) -> None:
        issues.append(ConfigIssue(level, code, msg))

    if not llm_configured:
        add("warning", "no_llm", "No LLM provider is configured: answers fall back to showing retrieved evidence only, and "
            "conversation understanding is disabled. Set LLM_PROVIDER plus the provider's key/model variables.")
    if s.EMBEDDING_PROVIDER == "hash":
        add("warning" if prod else "info", "hash_embeddings", "EMBEDDING_PROVIDER=hash is lexical (tests/offline demos). Use "
            "fastembed, ollama or gemini for semantic search.")
    if not prod:
        return issues
    if s.is_sqlite:
        add("warning", "sqlite", "SQLite is single-node and unsuitable for production scale; use PostgreSQL (DATABASE_URL).")
    if not s.QDRANT_URL:
        add("warning", "embedded_qdrant", "Using embedded Qdrant (single process, local disk). Set QDRANT_URL to a Qdrant server "
            "or Qdrant Cloud for production.")
    if s.STORAGE_BACKEND == "local":
        add("warning", "local_storage", "STORAGE_BACKEND=local keeps uploads on the local disk. On hosts with ephemeral "
            "filesystems (Render free, Hugging Face Spaces) they are lost on restart: mount a persistent volume or use "
            "STORAGE_BACKEND=database.")
    if not s.TRUST_PROXY_HEADERS:
        add("warning", "proxy_headers", "TRUST_PROXY_HEADERS=false: behind a reverse proxy every request appears to come from "
            "the proxy, so IP rate limits and audit IPs are wrong. Set it to true when a trusted proxy fronts the app.")
    if not s.CREDENTIAL_ENCRYPTION_KEY.get_secret_value():
        add("warning", "derived_encryption_key", "CREDENTIAL_ENCRYPTION_KEY is not set: stored database-connection passwords are "
            "encrypted with a key derived from SECRET_KEY, so rotating SECRET_KEY would make them undecryptable.")
    if s.ALLOW_PRIVATE_DB_HOSTS:
        add("info", "private_db_hosts", "ALLOW_PRIVATE_DB_HOSTS=true lets users connect the app to private/loopback addresses. "
            "Set false on a public deployment unless that is intended.")
    if s.ALLOW_REGISTRATION:
        add("info", "open_registration", "ALLOW_REGISTRATION=true: anyone who can reach the app can create a workspace. Set "
            "false for private instances.")
    return issues
