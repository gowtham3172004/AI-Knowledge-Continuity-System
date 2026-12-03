"""Deterministic analytics over uploaded datasets using DuckDB.

The LLM never computes numbers: it may *propose* SQL, which is validated (sqlsafe) and executed here.
DuckDB runs with external access disabled and configuration locked, so even a query that slipped past
the validator could not read files, load extensions or write anything.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import duckdb
import pandas as pd

from app.core.errors import UnsafeQuery, ValidationFailed
from app.integrations.sqlsafe import validate_select


@dataclass
class QueryResult:
    df: pd.DataFrame
    sql: str                # SQL actually executed (validated + limited)
    original_sql: str
    truncated: bool
    duration_ms: float
    tables: list[str]


class DuckEngine:
    def __init__(self, tables: dict[str, pd.DataFrame]) -> None:
        self.tables = tables

    def execute(self, sql: str, *, max_rows: int = 1000, timeout: float = 15.0) -> QueryResult:
        v = validate_select(sql, "duckdb", allowed_tables={t.lower() for t in self.tables},
                            max_rows=max_rows + 1)
        con = duckdb.connect(":memory:")
        try:
            for name, df in self.tables.items():
                con.register(name, df)
            con.execute("SET enable_external_access=false")
            con.execute("SET lock_configuration=true")
            timer = threading.Timer(timeout, con.interrupt)
            timer.start()
            started = time.perf_counter()
            try:
                out = con.execute(v.sql).fetchdf()
            except duckdb.InterruptException as e:
                raise UnsafeQuery(f"Query exceeded the {timeout:.0f}s time limit.") from e
            except duckdb.Error as e:
                raise ValidationFailed(f"Query failed: {str(e).splitlines()[0][:300]}") from e
            finally:
                timer.cancel()
            ms = (time.perf_counter() - started) * 1000
        finally:
            con.close()
        truncated = len(out) > max_rows
        return QueryResult(out.head(max_rows), v.sql, v.original, truncated, round(ms, 1), sorted(v.tables))


# ------------------------------------------------------------- deterministic query builders
def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


AGGS = {"sum": "SUM", "avg": "AVG", "min": "MIN", "max": "MAX", "count": "COUNT", "median": "MEDIAN",
        "count_distinct": "COUNT(DISTINCT"}


def build_aggregate_sql(table: str, columns: dict[str, str], *, group_by: list[str], measure: str | None,
                        agg: str, filters: list[tuple[str, str, object]] | None = None,
                        order_desc: bool = True, limit: int = 20) -> str:
    """Build SQL from structured choices (UI query builder). Identifiers are validated against the schema
    and quoted; values are inlined only as escaped literals/numbers."""
    for c in [*group_by, *( [measure] if measure else [])]:
        if c not in columns:
            raise ValidationFailed(f"Unknown column: {c}")
    if agg not in AGGS:
        raise ValidationFailed(f"Unknown aggregation: {agg}")
    fn = AGGS[agg]
    if measure:
        expr = f"{fn} ({_q(measure)}))" if agg == "count_distinct" else f"{fn}({_q(measure)})"
    else:
        expr = "COUNT(*)"
    parts = [f"SELECT {', '.join(_q(g) for g in group_by)}{', ' if group_by else ''}{expr} AS value",
             f"FROM {_q(table)}"]
    where = []
    for col, op, val in filters or []:
        if col not in columns:
            raise ValidationFailed(f"Unknown column: {col}")
        if op not in {"=", "!=", ">", ">=", "<", "<=", "contains"}:
            raise ValidationFailed(f"Unsupported operator: {op}")
        if op == "contains":
            lit = "'%" + str(val).replace("'", "''").replace("%", "\\%") + "%'"
            where.append(f"CAST({_q(col)} AS VARCHAR) ILIKE {lit}")
        elif isinstance(val, (int, float)) and not isinstance(val, bool):
            where.append(f"{_q(col)} {op} {val}")
        else:
            where.append(f"{_q(col)} {op} '" + str(val).replace("'", "''") + "'")
    if where:
        parts.append("WHERE " + " AND ".join(where))
    if group_by:
        parts.append("GROUP BY " + ", ".join(_q(g) for g in group_by))
        parts.append(f"ORDER BY value {'DESC' if order_desc else 'ASC'}")
    parts.append(f"LIMIT {int(limit)}")
    return "\n".join(parts)


def build_join_sql(left: str, right: str, keys: list[tuple[str, str]], how: str = "inner",
                   limit: int = 1000) -> str:
    if how not in {"inner", "left", "right", "full"}:
        raise ValidationFailed("Unsupported join type.")
    if not keys:
        raise ValidationFailed("Choose at least one join key pair.")
    on = " AND ".join(f"l.{_q(a)} = r.{_q(b)}" for a, b in keys)
    return (f"SELECT l.*, r.* EXCLUDE ({', '.join(_q(b) for _, b in keys)})\n"
            f"FROM {_q(left)} AS l {how.upper()} JOIN {_q(right)} AS r ON {on}\nLIMIT {int(limit)}")
