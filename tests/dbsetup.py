"""Test database preparation. By default tests use a throw-away SQLite file per test.

Set ``TEST_DATABASE_URL`` (e.g. ``postgresql://user:pass@host/db`` — the database must exist and be disposable) to run the whole
suite against a real server instead: the schema is built once per process by **Alembic migrations** (so the migrations themselves
are exercised) and every test starts from truncated tables.
"""
from __future__ import annotations

import os

from sqlalchemy import text

_migrated = False


def test_database_url() -> str | None:
    return os.environ.get("TEST_DATABASE_URL") or None


def reset_database(settings, engine) -> None:
    """Call right after ``init_engine``. No-op for SQLite (a fresh file per test already gives isolation)."""
    global _migrated
    if not test_database_url():
        return
    if not _migrated:
        from app.database.migrate import upgrade_to_head
        upgrade_to_head(settings)
        _migrated = True
    with engine.begin() as conn:
        tables = [r[0] for r in conn.execute(text(
            "select tablename from pg_tables where schemaname = 'public' and tablename <> 'alembic_version'"))]
        if tables:
            conn.execute(text("TRUNCATE " + ", ".join(f'"{t}"' for t in tables) + " RESTART IDENTITY CASCADE"))
