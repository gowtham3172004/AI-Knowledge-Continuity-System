"""Deployment-readiness behaviour: configuration defaults and validation, migrations over existing data, index recovery."""
from __future__ import annotations

import sqlite3

import pytest
from cryptography.fernet import Fernet

from app.config import Settings
from app.config.checks import config_issues
from tests.conftest import api_login, api_register, wait_indexed, wait_until


def S(**kw) -> Settings:
    base = {"APP_ENV": "test", "SECRET_KEY": "k" * 48}
    base.update(kw)
    return Settings(**base)


# ------------------------------------------------------------------------------ configuration
def test_default_database_lives_inside_data_dir(tmp_path):
    """In a container only DATA_DIR is writable; the default database must follow it (it used to point at the app directory)."""
    s = S(DATA_DIR=tmp_path, DATABASE_URL="")   # (the test environment sets DATABASE_URL globally)
    assert s.DATABASE_URL == f"sqlite:///{(tmp_path / 'aikcs.db').as_posix()}"
    assert s.UPLOAD_DIR == tmp_path / "uploads" and s.QDRANT_PATH == tmp_path / "qdrant"
    assert S(DATA_DIR=tmp_path, DATABASE_URL="postgresql://u:p@h/db").DATABASE_URL == "postgresql://u:p@h/db"


def test_malformed_encryption_key_is_rejected_at_startup_not_at_first_use():
    with pytest.raises(ValueError, match="valid Fernet key"):
        S(CREDENTIAL_ENCRYPTION_KEY="not-a-fernet-key")
    assert S(CREDENTIAL_ENCRYPTION_KEY=Fernet.generate_key().decode())


def test_production_requires_a_long_secret_key():
    with pytest.raises(ValueError, match="at least 32"):
        Settings(APP_ENV="production", SECRET_KEY="short")
    with pytest.raises(ValueError, match="must be set"):
        Settings(APP_ENV="production", SECRET_KEY="")
    assert Settings(APP_ENV="production", SECRET_KEY="s" * 40).APP_ENV == "production"


def test_development_defaults_are_not_flagged_but_a_sloppy_production_config_is():
    assert [i.code for i in config_issues(S(EMBEDDING_PROVIDER="fastembed"), llm_configured=True)] == []
    sloppy = {i.code: i for i in config_issues(Settings(APP_ENV="production", SECRET_KEY="s" * 40), llm_configured=False)}
    assert {"no_llm", "sqlite", "embedded_qdrant", "local_storage", "proxy_headers", "derived_encryption_key",
            "open_registration", "private_db_hosts"} <= set(sloppy)
    assert sloppy["sqlite"].level == "warning" and sloppy["open_registration"].level == "info"


def test_a_well_configured_production_deployment_has_no_warnings():
    good = Settings(APP_ENV="production", SECRET_KEY="s" * 40, DATABASE_URL="postgresql://u:p@h/db", QDRANT_URL="https://q:6333",
                    STORAGE_BACKEND="database", TRUST_PROXY_HEADERS=True, ALLOW_PRIVATE_DB_HOSTS=False, ALLOW_REGISTRATION=False,
                    CREDENTIAL_ENCRYPTION_KEY=Fernet.generate_key().decode(), EMBEDDING_PROVIDER="fastembed")
    assert config_issues(good, llm_configured=True) == []


def test_hash_embeddings_are_flagged(tmp_path):
    assert any(i.code == "hash_embeddings" for i in config_issues(S(EMBEDDING_PROVIDER="hash"), llm_configured=True))


# ------------------------------------------------------------------------------- migrations
def test_migration_0002_upgrades_a_database_that_already_has_conversations(tmp_path):
    """The realistic upgrade: existing rows must get safe defaults for the new NOT NULL memory columns."""
    from alembic import command

    from app.database.migrate import alembic_config
    db = tmp_path / "up.db"
    s = S(DATABASE_URL=f"sqlite:///{db.as_posix()}", DATA_DIR=tmp_path)
    cfg = alembic_config(s)
    command.upgrade(cfg, "0001")
    con = sqlite3.connect(db)
    con.execute("insert into organizations(id,name,slug,created_at) values('o','O','o','2026-01-01')")
    con.execute("insert into conversations(id,org_id,user_id,title,created_at,updated_at) values('c','o','u','t','2026-01-01','2026-01-01')")
    con.commit()
    con.close()
    command.upgrade(cfg, "head")
    con = sqlite3.connect(db)
    assert con.execute("select summary, summary_upto, state from conversations").fetchall() == [("", 0, "{}")]
    command.downgrade(cfg, "0001")                                                  # and the migration is reversible
    cols = {r[1] for r in sqlite3.connect(db).execute("pragma table_info(conversations)")}
    assert not {"summary", "summary_upto", "state"} & cols


# ----------------------------------------------------------------------------- index recovery
def test_lost_vector_index_is_detected_and_rebuilt_by_reindex(client, services, examples_dir):
    h = api_register(client)
    for name in ("architecture_decisions.md", "employee_exit_knowledge.txt"):
        with open(examples_dir / name, "rb") as f:
            wait_indexed(client, h, client.post("/api/v1/documents", headers=h, files={"file": (name, f)}).json()["id"])
    health = client.get("/api/v1/system/status", headers=h).json()["index_health"]
    assert health["in_sync"] and health["sql_chunks"] > 0 and not health["needs_reindex"]

    org_id = client.get("/api/v1/auth/me", headers=h).json()["org_id"]
    services.vectors.delete_org(org_id)                                              # e.g. an expired free Qdrant cluster
    lost = client.get("/api/v1/system/status", headers=h).json()["index_health"]
    assert lost["needs_reindex"] and lost["vectors"] == 0 and lost["sql_chunks"] == health["sql_chunks"]

    assert client.post("/api/v1/system/reindex", headers=h).json() == {"queued": 2}
    healed = wait_until(lambda: (lambda x: x if x["in_sync"] and not x["indexing_in_progress"] else None)(
        client.get("/api/v1/system/status", headers=h).json()["index_health"]))
    assert healed["vectors"] == healed["sql_chunks"] == health["sql_chunks"]


def test_reindex_is_owner_only_and_audited(client):
    h = api_register(client)
    client.post("/api/v1/users", headers=h, json={"email": "a@acme-corp.io", "password": "AdminPass#1234", "role": "admin"})
    admin = api_login(client, "a@acme-corp.io", "AdminPass#1234")
    assert client.post("/api/v1/system/reindex", headers=admin).status_code == 403
    assert client.post("/api/v1/system/reindex", headers=h).status_code == 202
    assert any(a["action"] == "system.reindex" for a in client.get("/api/v1/system/audit", headers=h).json())


def test_system_status_reports_config_issues_for_operators(client):
    h = api_register(client)
    issues = client.get("/api/v1/system/status", headers=h).json()["config_issues"]
    assert any(i["code"] == "hash_embeddings" for i in issues)                       # the test world uses the lexical embedder
