"""SQL validation for LLM-generated or user-typed queries (defence layer 1 of 3).

Layer 1 (this module): parse with sqlglot; allow exactly one read-only SELECT/UNION/CTE statement;
reject any DML/DDL/command nodes, locking clauses, ``SELECT ... INTO``, dangerous functions and any
table that is not in the caller-supplied allow-list; force a row limit.
Layer 2: the connection itself is read-only (DB-level session flags / mode=ro).
Layer 3: statement timeout + row cap enforced by the executor.
"""
from __future__ import annotations

from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

from app.core.errors import UnsafeQuery

MAX_SQL_CHARS = 8000

_DIALECTS = {"postgresql": "postgres", "postgres": "postgres", "mysql": "mysql", "sqlite": "sqlite",
             "duckdb": "duckdb"}

# Function names (lower-case) that read files, sleep, call out, or change server state.
DENY_FUNCTIONS = frozenset("""
pg_sleep pg_read_file pg_read_binary_file pg_ls_dir pg_stat_file lo_import lo_export lo_get lo_put
dblink dblink_exec dblink_connect pg_terminate_backend pg_cancel_backend set_config pg_reload_conf
pg_file_write copy_to query_to_xml table_to_xml pg_logical_emission_message current_setting
load_file sleep benchmark get_lock release_lock sys_exec sys_eval into_outfile into_dumpfile
read_csv read_csv_auto read_parquet read_json read_json_auto read_text read_blob glob read_ndjson
parquet_scan csv_scan sniff_csv httpfs_get http_get iceberg_scan delta_scan sqlite_scan postgres_scan
mysql_scan load_extension readfile writefile edit fts3_tokenizer
""".split())

_BAD_NODES: tuple[type[exp.Expression], ...] = tuple(
    getattr(exp, n) for n in (
        "Insert", "Update", "Delete", "Drop", "Create", "Alter", "AlterTable", "Merge", "Command",
        "TruncateTable", "Set", "Grant", "Revoke", "Copy", "Use", "Pragma", "Attach", "Detach",
        "Transaction", "Commit", "Rollback", "LoadData", "Into", "Lock", "Analyze", "Kill",
    ) if hasattr(exp, n))


@dataclass
class ValidatedQuery:
    sql: str                 # final SQL to execute (row limit applied)
    original: str
    tables: set[str]         # referenced base tables (lower-case, schema-qualified where given)
    limit_applied: int


def _dialect(name: str) -> str:
    try:
        return _DIALECTS[name.lower()]
    except KeyError as e:
        raise UnsafeQuery(f"Unsupported SQL dialect: {name}") from e


def _qualified(t: exp.Table) -> str:
    parts = [p for p in (t.args.get("catalog"), t.args.get("db"), t.this) if p is not None]
    return ".".join((p.name if isinstance(p, exp.Identifier) else str(p)).lower() for p in parts)


def validate_select(sql: str, dialect: str, *, allowed_tables: set[str] | None, max_rows: int,
                    default_schema: str | None = None) -> ValidatedQuery:
    """Validate and rewrite ``sql``. Raises UnsafeQuery with a user-readable reason.

    ``allowed_tables`` holds lower-case names, either ``table`` or ``schema.table``. ``None`` disables the
    table allow-list (never use that for external databases).
    """
    d = _dialect(dialect)
    text = (sql or "").strip().rstrip(";").strip()
    if not text:
        raise UnsafeQuery("The query is empty.")
    if len(text) > MAX_SQL_CHARS:
        raise UnsafeQuery("The query is too long.")
    try:
        statements = sqlglot.parse(text, read=d)
    except (ParseError, TokenError) as e:
        raise UnsafeQuery(f"The query could not be parsed: {str(e)[:200]}") from e
    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        raise UnsafeQuery("Only a single SQL statement is allowed.")
    tree = statements[0]
    if not isinstance(tree, exp.Query):
        raise UnsafeQuery("Only read-only SELECT queries are allowed.")
    for node in tree.walk():
        if isinstance(node, _BAD_NODES):
            raise UnsafeQuery(f"Statement type not allowed: {type(node).__name__.upper()}.")
        if isinstance(node, exp.Select) and node.args.get("into"):
            raise UnsafeQuery("SELECT ... INTO is not allowed.")
        if isinstance(node, exp.Lock) or (isinstance(node, exp.Select) and node.args.get("locks")):
            raise UnsafeQuery("Locking clauses (FOR UPDATE/SHARE) are not allowed.")
        if isinstance(node, (exp.Func, exp.Anonymous)):
            name = (node.name if isinstance(node, exp.Anonymous) else node.sql_name()).lower()
            if name in DENY_FUNCTIONS:
                raise UnsafeQuery(f"Function not allowed: {name}().")
        if isinstance(node, exp.Table) and not isinstance(node.this, exp.Identifier):
            raise UnsafeQuery("Table functions are not allowed.")

    cte_names = {c.alias.lower() for c in tree.find_all(exp.CTE)}
    referenced: set[str] = set()
    for t in tree.find_all(exp.Table):
        name = _qualified(t)
        if not t.args.get("db") and name in cte_names:
            continue
        referenced.add(name)
    if allowed_tables is not None:
        for name in referenced:
            candidates = {name}
            if "." not in name and default_schema:
                candidates.add(f"{default_schema.lower()}.{name}")
            if not candidates & allowed_tables:
                raise UnsafeQuery(f"Table not available: {name}. Only tables listed in the schema may be queried.")

    limited = exp.select("*").from_(tree.subquery("_q")).limit(max_rows)
    return ValidatedQuery(limited.sql(dialect=d), text, referenced, max_rows)
