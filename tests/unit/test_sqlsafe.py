"""SQL validation: every destructive / exfiltrating construct must be rejected."""
from __future__ import annotations

import pytest

from app.core.errors import UnsafeQuery
from app.integrations.sqlsafe import validate_select

ALLOWED = {"orders", "public.orders", "customers", "public.customers"}


def v(sql, dialect="postgresql", **kw):
    return validate_select(sql, dialect, allowed_tables=kw.pop("allowed", ALLOWED), max_rows=100,
                           default_schema=kw.pop("default_schema", "public"), **kw)


@pytest.mark.parametrize("sql", [
    "select * from orders",
    "SELECT a, sum(b) FROM public.orders o JOIN customers c ON c.id = o.cid GROUP BY a",
    "with x as (select 1 a) select * from x",
    "select * from orders union all select * from orders",
    "select count(*) from orders where created > now() - interval '7 days'",
    "select 1",
])
def test_safe_queries_pass_and_get_limited(sql):
    out = v(sql)
    assert out.sql.upper().startswith("SELECT * FROM (") and out.sql.upper().rstrip().endswith("LIMIT 100")


@pytest.mark.parametrize("sql", [
    "drop table orders", "delete from orders", "update orders set a=1", "insert into orders values (1)",
    "truncate table orders", "alter table orders add column x int", "create table t(a int)",
    "select * from orders; drop table orders", "select * into newt from orders",
    "select * from orders for update", "copy orders to '/tmp/x'", "pragma table_info(orders)",
    "set role admin", "grant all on orders to public", "call dangerous()", "vacuum",
    "select pg_sleep(10)", "select pg_read_file('/etc/passwd')", "select load_file('/etc/passwd')",
    "select * from read_csv('/etc/passwd')", "select * from secrets",
    "select * from information_schema.tables", "select * from pg_catalog.pg_user",
    "select * from other_schema.orders", "select lo_import('/etc/passwd')",
    "select * from orders where id = 1; select pg_sleep(1)", "", "   ;  ",
])
def test_dangerous_queries_are_rejected(sql):
    with pytest.raises(UnsafeQuery):
        v(sql)


def test_comment_tricks_do_not_hide_statements():
    for sql in ["select 1 /* */; drop table orders", "select 1 -- x\n; delete from orders",
                "SELECT * FROM orders WHERE 1=1; /*!50000 DROP TABLE orders*/"]:
        with pytest.raises(UnsafeQuery):
            v(sql, dialect="mysql")


def test_cte_names_are_not_mistaken_for_tables_but_real_tables_are_checked():
    with pytest.raises(UnsafeQuery):
        v("with x as (select * from secrets) select * from x")


def test_sqlite_and_mysql_dialects():
    assert v("select * from orders", "sqlite", allowed={"orders"}, default_schema=None)
    assert v("select * from `orders`", "mysql", allowed={"orders"}, default_schema=None)
    with pytest.raises(UnsafeQuery):
        v("select * from sqlite_master", "sqlite", allowed={"orders"}, default_schema=None)
    with pytest.raises(UnsafeQuery):
        v("select load_extension('x')", "sqlite", allowed={"orders"}, default_schema=None)


def test_unsupported_dialect_and_length():
    with pytest.raises(UnsafeQuery):
        v("select 1", "oracle")
    with pytest.raises(UnsafeQuery):
        v("select " + "1," * 5000 + "1")


def test_injection_strings_inside_literals_are_harmless():
    out = v("select * from orders where note = '''; drop table orders; --'")
    assert "drop table" in out.sql.lower()  # still just a literal inside a single SELECT
