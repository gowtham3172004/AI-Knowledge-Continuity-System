"""External SQL database access: read-only engines, schema discovery, bounded execution.

Supported dialects: PostgreSQL, MySQL/MariaDB, SQLite. Add a dialect by registering a ``DialectSpec``
(driver, URL builder, session flags) — the validator, schema discovery and executor are dialect-agnostic.
"""
from __future__ import annotations

import decimal
import ipaddress
import re
import socket
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd
from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError, OperationalError, SQLAlchemyError
from sqlalchemy.pool import NullPool

from app.core.errors import UnsafeQuery, ValidationFailed

CONNECT_TIMEOUT = 10


@dataclass(frozen=True)
class DialectSpec:
    name: str
    driver_url: str
    default_port: int | None
    network: bool


DIALECTS: dict[str, DialectSpec] = {
    "postgresql": DialectSpec("postgresql", "postgresql+psycopg2", 5432, True),
    "mysql": DialectSpec("mysql", "mysql+pymysql", 3306, True),
    "sqlite": DialectSpec("sqlite", "sqlite", None, False),
}


@dataclass
class ConnParams:
    dialect: str
    host: str | None
    port: int | None
    database: str            # for sqlite: absolute path of the (materialised) file
    username: str | None
    password: str | None


# --------------------------------------------------------------------------- network safety
def check_host(host: str, *, allow_private: bool) -> None:
    """SSRF guard: refuse metadata endpoints always, and private/loopback ranges when configured."""
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise ValidationFailed(f"Host could not be resolved: {host}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip in ipaddress.ip_network("169.254.0.0/16") or ip == ipaddress.ip_address("fd00:ec2::254"):
            raise ValidationFailed("Connections to link-local / cloud-metadata addresses are not allowed.")
        if not allow_private and (ip.is_private or ip.is_loopback or ip.is_reserved or ip.is_link_local
                                  or ip.is_multicast or ip.is_unspecified):
            raise ValidationFailed("Connections to private or loopback addresses are disabled on this deployment.")


# ------------------------------------------------------------------------------- engines
def build_url(p: ConnParams) -> URL:
    spec = DIALECTS.get(p.dialect)
    if spec is None:
        raise ValidationFailed(f"Unsupported database type: {p.dialect}")
    if p.dialect == "sqlite":
        return URL.create("sqlite", database=f"file:{Path(p.database).resolve().as_posix()}",
                          query={"mode": "ro", "uri": "true"})
    return URL.create(spec.driver_url, username=p.username, password=p.password, host=p.host,
                      port=p.port or spec.default_port, database=p.database)


def make_engine(p: ConnParams, *, timeout: float) -> Engine:
    """New short-lived engine with read-only session flags and a statement timeout."""
    ms = int(timeout * 1000)
    url = build_url(p)
    if p.dialect == "postgresql":
        engine = create_engine(url, poolclass=NullPool, connect_args={
            "connect_timeout": CONNECT_TIMEOUT,
            "options": f"-c default_transaction_read_only=on -c statement_timeout={ms} "
                       f"-c idle_in_transaction_session_timeout={ms}"})
    elif p.dialect == "mysql":
        engine = create_engine(url, poolclass=NullPool, connect_args={
            "connect_timeout": CONNECT_TIMEOUT, "read_timeout": int(timeout) + 5,
            "init_command": f"SET SESSION TRANSACTION READ ONLY, SESSION max_execution_time={ms}"})
    else:
        engine = create_engine(url, poolclass=NullPool, connect_args={"timeout": CONNECT_TIMEOUT})

        deadline = [0.0]
        engine._aikcs_deadline = deadline  # type: ignore[attr-defined]  # set per query by execute_readonly

        @event.listens_for(engine, "connect")
        def _ro(dbapi_conn: sqlite3.Connection, _rec: Any) -> None:
            dbapi_conn.execute("PRAGMA query_only=ON")
            dbapi_conn.set_progress_handler(
                lambda: 1 if deadline[0] and time.monotonic() > deadline[0] else 0, 10_000)
    return engine


# --------------------------------------------------------------------------- discovery
@dataclass
class TableInfo:
    schema: str | None
    name: str
    columns: list[dict]
    foreign_keys: list[str]

    @property
    def qualified(self) -> str:
        return f"{self.schema}.{self.name}" if self.schema else self.name


def discover_schema(engine: Engine, dialect: str, *, allowed_schemas: list[str],
                    allowed_tables: list[str], max_tables: int = 300) -> list[TableInfo]:
    insp = inspect(engine)
    if dialect == "postgresql":
        schemas: list[str | None] = [s for s in (allowed_schemas or ["public"])]
    elif dialect == "mysql":
        schemas = [None]  # database is fixed by the connection
    else:
        schemas = [None]
    wanted = {t.lower() for t in allowed_tables}
    out: list[TableInfo] = []
    for sch in schemas:
        for tname in sorted(insp.get_table_names(schema=sch)):
            if wanted and tname.lower() not in wanted and f"{sch}.{tname}".lower() not in wanted:
                continue
            cols = []
            pk = set(insp.get_pk_constraint(tname, schema=sch).get("constrained_columns") or [])
            for c in insp.get_columns(tname, schema=sch):
                cols.append({"name": c["name"], "type": str(c["type"]), "nullable": bool(c.get("nullable", True)),
                             "primary_key": c["name"] in pk})
            fks = [f"{','.join(fk['constrained_columns'])} -> "
                   f"{(fk.get('referred_schema') + '.') if fk.get('referred_schema') else ''}{fk['referred_table']}"
                   f"({','.join(fk['referred_columns'])})" for fk in insp.get_foreign_keys(tname, schema=sch)]
            out.append(TableInfo(sch, tname, cols, fks))
            if len(out) >= max_tables:
                return out
    return out


def allowed_names(tables: list[TableInfo]) -> set[str]:
    names: set[str] = set()
    for t in tables:
        names.add(t.name.lower())
        if t.schema:
            names.add(f"{t.schema}.{t.name}".lower())
    return names


# ---------------------------------------------------------------------------- execution
def _clean(v: Any) -> Any:
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        return f"<{len(bytes(v))} bytes>"
    return v


def execute_readonly(engine: Engine, dialect: str, sql: str, *, max_rows: int, timeout: float) -> pd.DataFrame:
    """Run an already-validated SELECT. Returns up to ``max_rows`` rows (caller passes limit+1 to detect truncation)."""
    try:
        with engine.connect() as conn:
            if dialect == "postgresql":
                conn.execute(text("SET TRANSACTION READ ONLY"))
            elif dialect == "sqlite":
                dl = getattr(engine, "_aikcs_deadline", None)
                if dl is not None:
                    dl[0] = time.monotonic() + timeout
            result = conn.execute(text(sql))
            rows = result.fetchmany(max_rows)
            cols = list(result.keys())
    except OperationalError as e:
        msg = str(getattr(e, "orig", e))
        if re.search(r"timeout|interrupted|canceling statement|max_execution_time", msg, re.I):
            raise UnsafeQuery(f"Query exceeded the {timeout:.0f}s time limit.") from e
        raise ValidationFailed(f"Database error: {msg.splitlines()[0][:300]}") from e
    except (DBAPIError, SQLAlchemyError) as e:
        raise ValidationFailed(f"Database error: {str(getattr(e, 'orig', e)).splitlines()[0][:300]}") from e
    return pd.DataFrame([[_clean(v) for v in r] for r in rows], columns=cols)


def privilege_warnings(engine: Engine, dialect: str) -> list[str]:
    """Best-effort check that the DB account itself is not over-privileged (read-only should be a DB grant)."""
    warns: list[str] = []
    try:
        with engine.connect() as conn:
            if dialect == "postgresql":
                row = conn.execute(text(
                    "SELECT rolsuper, rolcreatedb, rolcreaterole, "
                    "has_schema_privilege(current_user, current_schema(), 'CREATE') FROM pg_roles "
                    "WHERE rolname = current_user")).first()
                if row and row[0]:
                    warns.append("The database user is a SUPERUSER. Create a dedicated read-only role.")
                if row and (row[1] or row[2]):
                    warns.append("The database user can create databases/roles.")
                if row and row[3]:
                    warns.append("The database user can CREATE objects in the current schema.")
            elif dialect == "mysql":
                grants = " ".join(str(r[0]) for r in conn.execute(text("SHOW GRANTS")).fetchall())
                if re.search(r"ALL PRIVILEGES|INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|GRANT OPTION", grants, re.I):
                    warns.append("The database user holds write/DDL privileges. Grant SELECT only.")
    except SQLAlchemyError:
        warns.append("Could not verify the database user's privileges.")
    return warns
