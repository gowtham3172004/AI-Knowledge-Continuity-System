"""External database connections: management, schema discovery, SQL + natural-language queries."""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import select

from app.analytics.engine import QueryResult
from app.analytics.nlquery import NLResult, generate_and_run
from app.core.errors import AppError, Conflict, NotFound, UnsafeQuery, ValidationFailed
from app.core.logging import get_logger, redact
from app.database import session_scope
from app.integrations import dbconnect as dbc
from app.integrations.sqlsafe import validate_select
from app.models import DBConnection, QueryHistory, utcnow
from app.security.crypto import decrypt_secret, encrypt_secret
from app.security.rbac import Perm
from app.services import audit
from app.services.auth import Principal
from app.services.container import Services
from app.services.llm_prefs import use_org_llm

log = get_logger(__name__)
SCHEMA_TTL = 300.0
SQLITE_MAGIC = b"SQLite format 3\x00"


@dataclass
class ConnectionInfo:
    """Safe view of a connection: never includes the password or its ciphertext."""
    id: str
    name: str
    dialect: str
    host: str | None
    port: int | None
    database: str
    username: str | None
    allowed_schemas: list[str]
    allowed_tables: list[str]
    status: str
    last_tested_at: datetime | None

    @classmethod
    def of(cls, c: DBConnection) -> ConnectionInfo:
        db = c.database if c.dialect != "sqlite" else "(uploaded SQLite file)"
        return cls(c.id, c.name, c.dialect, c.host, c.port, db, c.username, list(c.allowed_schemas or []),
                   list(c.allowed_tables or []), c.status, c.last_tested_at)


class ConnectionService:
    _schema_cache: dict[str, tuple[float, list[dbc.TableInfo]]] = {}

    def __init__(self, services: Services) -> None:
        self.svc = services

    # ------------------------------------------------------------------ management
    def create(self, p: Principal, *, name: str, dialect: str, host: str | None = None, port: int | None = None,
               database: str = "", username: str | None = None, password: str | None = None,
               allowed_schemas: list[str] | None = None, allowed_tables: list[str] | None = None) -> ConnectionInfo:
        p.require(Perm.MANAGE_CONNECTIONS)
        name = name.strip()
        if not (2 <= len(name) <= 120):
            raise ValidationFailed("Connection name must be 2-120 characters.")
        if dialect not in dbc.DIALECTS or dialect == "sqlite":
            raise ValidationFailed("Use 'Upload SQLite file' for SQLite; supported network databases: "
                                   + ", ".join(k for k in dbc.DIALECTS if k != "sqlite"))
        if not host or not database:
            raise ValidationFailed("Host and database name are required.")
        if port is not None and not (1 <= port <= 65535):
            raise ValidationFailed("Invalid port.")
        dbc.check_host(host, allow_private=self.svc.settings.ALLOW_PRIVATE_DB_HOSTS)
        return self._store(p, DBConnection(
            org_id=p.org_id, name=name, dialect=dialect, host=host.strip(), port=port, database=database.strip(),
            username=(username or "").strip() or None, password_enc=encrypt_secret(password, self.svc.settings) if password else None,
            allowed_schemas=[s.strip() for s in (allowed_schemas or []) if s.strip()],
            allowed_tables=[t.strip() for t in (allowed_tables or []) if t.strip()], created_by=p.user_id))

    def upload_sqlite(self, p: Principal, *, name: str, filename: str, data: bytes) -> ConnectionInfo:
        p.require(Perm.MANAGE_CONNECTIONS)
        if not data.startswith(SQLITE_MAGIC):
            raise ValidationFailed("That file is not a SQLite database.")
        if len(data) > self.svc.settings.max_upload_bytes:
            raise ValidationFailed("File exceeds the upload size limit.")
        key = self.svc.storage.put(p.org_id, f"sqlite_{uuid.uuid4().hex}.db", data)
        return self._store(p, DBConnection(org_id=p.org_id, name=name.strip() or Path(filename).stem,
                                           dialect="sqlite", database=key, created_by=p.user_id))

    def _store(self, p: Principal, conn: DBConnection) -> ConnectionInfo:
        with session_scope() as s:
            if s.scalar(select(DBConnection.id).where(DBConnection.org_id == p.org_id, DBConnection.name == conn.name)):
                raise Conflict("A connection with this name already exists.")
            s.add(conn)
            s.flush()
            audit.record(s, action="connection.create", org_id=p.org_id, user_id=p.user_id, target_type="connection",
                         target_id=conn.id, details={"dialect": conn.dialect, "host": conn.host, "database": conn.database
                                                      if conn.dialect != "sqlite" else "(file)"})
            return ConnectionInfo.of(conn)

    def list(self, p: Principal) -> list[ConnectionInfo]:
        p.require(Perm.QUERY_CONNECTIONS)
        with session_scope() as s:
            return [ConnectionInfo.of(c) for c in s.scalars(
                select(DBConnection).where(DBConnection.org_id == p.org_id).order_by(DBConnection.name))]

    def _row(self, p: Principal, conn_id: str) -> DBConnection:
        with session_scope() as s:
            c = s.scalar(select(DBConnection).where(DBConnection.id == conn_id, DBConnection.org_id == p.org_id))
            if c is None:
                raise NotFound("Connection not found.")
            return c

    def delete(self, p: Principal, conn_id: str) -> None:
        p.require(Perm.MANAGE_CONNECTIONS)
        c = self._row(p, conn_id)
        with session_scope() as s:
            row = s.get(DBConnection, c.id)
            if row is not None and row.org_id == p.org_id:
                s.delete(row)
            audit.record(s, action="connection.delete", org_id=p.org_id, user_id=p.user_id, target_type="connection",
                         target_id=conn_id)
        if c.dialect == "sqlite":
            self.svc.storage.delete(p.org_id, c.database)
        self._schema_cache.pop(conn_id, None)

    # --------------------------------------------------------------------- engines
    def _params(self, c: DBConnection) -> dbc.ConnParams:
        if c.dialect == "sqlite":
            cache = self.svc.settings.DATA_DIR / "sqlite_cache" / c.org_id
            cache.mkdir(parents=True, exist_ok=True)
            path = cache / (Path(c.database).name)
            if not path.exists():
                path.write_bytes(self.svc.storage.get(c.org_id, c.database))
            return dbc.ConnParams("sqlite", None, None, str(path), None, None)
        pw = decrypt_secret(c.password_enc, self.svc.settings) if c.password_enc else None
        dbc.check_host(c.host or "", allow_private=self.svc.settings.ALLOW_PRIVATE_DB_HOSTS)
        return dbc.ConnParams(c.dialect, c.host, c.port, c.database, c.username, pw)

    def _engine(self, c: DBConnection):
        return dbc.make_engine(self._params(c), timeout=self.svc.settings.QUERY_TIMEOUT_SECONDS)

    # ----------------------------------------------------------------- test / schema
    def test(self, p: Principal, conn_id: str) -> dict:
        p.require(Perm.MANAGE_CONNECTIONS)
        c = self._row(p, conn_id)
        started = time.perf_counter()
        try:
            engine = self._engine(c)
            tables = dbc.discover_schema(engine, c.dialect, allowed_schemas=c.allowed_schemas or [],
                                         allowed_tables=c.allowed_tables or [])
            warnings = dbc.privilege_warnings(engine, c.dialect)
            ok, message = True, f"Connected. {len(tables)} table(s) accessible."
        except AppError as e:
            ok, message, warnings, tables = False, e.message, [], []
        except Exception as e:  # noqa: BLE001 - driver errors are varied; message is redacted
            ok, message, warnings, tables = False, redact(f"Connection failed: {type(e).__name__}: {str(e).splitlines()[0][:200]}"), [], []
        with session_scope() as s:
            row = s.get(DBConnection, c.id)
            if row is not None and row.org_id == p.org_id:
                row.status, row.last_tested_at = ("ok" if ok else "failed"), utcnow()
            audit.record(s, action="connection.test", org_id=p.org_id, user_id=p.user_id, target_type="connection",
                         target_id=c.id, details={"ok": ok})
        return {"ok": ok, "message": message, "tables": len(tables), "warnings": warnings,
                "latency_ms": round((time.perf_counter() - started) * 1000)}

    def schema(self, p: Principal, conn_id: str, *, refresh: bool = False) -> list[dbc.TableInfo]:
        p.require(Perm.QUERY_CONNECTIONS)
        hit = self._schema_cache.get(conn_id)
        if hit and not refresh and time.monotonic() - hit[0] < SCHEMA_TTL:
            c = self._row(p, conn_id)  # re-check tenant ownership even on cache hit
            return hit[1] if c.id == conn_id else []
        c = self._row(p, conn_id)
        tables = dbc.discover_schema(self._engine(c), c.dialect, allowed_schemas=c.allowed_schemas or [],
                                     allowed_tables=c.allowed_tables or [])
        self._schema_cache[conn_id] = (time.monotonic(), tables)
        return tables

    # -------------------------------------------------------------------- queries
    def run_sql(self, p: Principal, conn_id: str, sql: str, *, question: str = "") -> QueryResult:
        p.require(Perm.QUERY_CONNECTIONS)
        c = self._row(p, conn_id)
        s_ = self.svc.settings
        started = time.perf_counter()
        try:
            tables = self.schema(p, conn_id)
            default_schema = (c.allowed_schemas[0] if c.allowed_schemas else "public") if c.dialect == "postgresql" else None
            v = validate_select(sql, c.dialect, allowed_tables=dbc.allowed_names(tables),
                                max_rows=s_.QUERY_MAX_ROWS + 1, default_schema=default_schema)
            df = dbc.execute_readonly(self._engine(c), c.dialect, v.sql, max_rows=s_.QUERY_MAX_ROWS + 1,
                                      timeout=s_.QUERY_TIMEOUT_SECONDS)
        except AppError as e:
            self._history(p, c.id, question, sql, "rejected" if isinstance(e, UnsafeQuery) else "error", 0, 0.0, e.message)
            raise
        ms = round((time.perf_counter() - started) * 1000, 1)
        truncated = len(df) > s_.QUERY_MAX_ROWS
        self._history(p, c.id, question, v.sql, "ok", min(len(df), s_.QUERY_MAX_ROWS), ms, None)
        return QueryResult(df.head(s_.QUERY_MAX_ROWS), v.sql, v.original, truncated, ms, sorted(v.tables))

    async def ask(self, p: Principal, conn_id: str, question: str) -> tuple[NLResult, QueryResult]:
        p.require(Perm.QUERY_CONNECTIONS)
        question = (question or "").strip()
        if not question:
            raise ValidationFailed("Please enter a question.")
        tables = await asyncio.to_thread(self.schema, p, conn_id)
        if not tables:
            raise ValidationFailed("No accessible tables were found for this connection.")
        c = self._row(p, conn_id)
        desc = [{"name": t.qualified, "columns": [{"name": x["name"], "type": x["type"]} for x in t.columns],
                 "foreign_keys": t.foreign_keys} for t in tables]

        def run(sql: str) -> QueryResult:
            return self.run_sql(p, conn_id, sql, question=question)

        # credentials never reach the LLM: it only sees table/column names and types
        with use_org_llm(p.org_id):
            return await generate_and_run(self.svc.gateway, question=question, tables=desc,
                                          dialect=c.dialect, run=run)

    # ------------------------------------------------------------------- history
    def _history(self, p: Principal, conn_id: str, question: str, sql: str, status: str, rows: int, ms: float,
                 error: str | None) -> None:
        with session_scope() as s:
            s.add(QueryHistory(org_id=p.org_id, user_id=p.user_id, source_type="connection", source_id=conn_id,
                               question=question[:2000], sql=sql[:8000], status=status, row_count=rows,
                               duration_ms=ms, error=(error or "")[:500] or None))

    def history(self, p: Principal, conn_id: str | None = None, limit: int = 50) -> list[QueryHistory]:
        p.require(Perm.QUERY_CONNECTIONS)
        with session_scope() as s:
            q = select(QueryHistory).where(QueryHistory.org_id == p.org_id, QueryHistory.source_type == "connection")
            if conn_id:
                q = q.where(QueryHistory.source_id == conn_id)
            if p.role not in ("owner", "admin"):
                q = q.where(QueryHistory.user_id == p.user_id)
            return list(s.scalars(q.order_by(QueryHistory.created_at.desc()).limit(limit)))


