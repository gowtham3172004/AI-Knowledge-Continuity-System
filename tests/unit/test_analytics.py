"""CSV / Excel loading, profiling, DuckDB execution, exports and chart selection."""
from __future__ import annotations

import io
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.analytics import export
from app.analytics.charts import make_figure, suggest_spec
from app.analytics.engine import DuckEngine, build_aggregate_sql, build_join_sql
from app.analytics.profile import find_trend_anomalies, profile_dataframe, quality_report
from app.analytics.tabular import load_tabular, safe_identifier
from app.core.errors import UnsafeQuery, ValidationFailed

DS = Path(__file__).resolve().parents[2] / "examples" / "datasets"


def fin():
    return load_tabular(".csv", (DS / "department_finance.csv").read_bytes(), file_stem="fin")[0]


def test_csv_types_and_safe_names():
    sh = load_tabular(".csv", b"Order ID,Total ($),Date,Paid\n1,\"1,200.50\",2024-01-05,yes\n2,300,2024-02-10,no\n",
                      file_stem="orders")[0]
    assert list(sh.df.columns) == ["order_id", "total", "date", "paid"]
    assert sh.original_columns["total"] == "Total ($)"
    assert pd.api.types.is_numeric_dtype(sh.df["total"]) and sh.df["total"].iloc[0] == 1200.5
    assert pd.api.types.is_datetime64_any_dtype(sh.df["date"]) and sh.df["paid"].tolist() == [True, False]


def test_semicolon_csv_and_latin1():
    sh = load_tabular(".csv", "name;city\nJosé;Zürich\n".encode("cp1252"), file_stem="x")[0]
    assert sh.df["city"].iloc[0] == "Zürich" and list(sh.df.columns) == ["name", "city"]


def test_large_csv_uses_polars_path():
    rows = "\n".join(f"{i},{i * 2},name{i}" for i in range(300_000))
    data = ("a,b,c\n" + rows).encode()
    assert len(data) > 5 * 1024 * 1024
    sh = load_tabular(".csv", data, file_stem="big")[0]
    assert len(sh.df) == 300_000 and sh.df["b"].iloc[10] == 20


def test_excel_multiple_sheets():
    sheets = load_tabular(".xlsx", (DS / "product_sales.xlsx").read_bytes(), file_stem="ps")
    assert [s.name for s in sheets] == ["Products", "Sales"]
    assert len(sheets[1].df) == 400


def test_bad_inputs_rejected():
    for ext, data in [(".csv", b""), (".xlsx", b"not a zip"), (".csv", b"a,b\n,\n,\n")]:
        with pytest.raises(ValidationFailed):
            load_tabular(ext, data, file_stem="x")


def test_duplicate_headers_are_deduplicated():
    sh = load_tabular(".csv", b"a,a,A\n1,2,3\n", file_stem="x")[0]
    assert list(sh.df.columns) == ["a", "a_1", "a_2"]
    assert safe_identifier("1st col", set()) == "c_1st_col"


def test_profile_and_quality_find_the_planted_problems():
    df = fin().df
    prof = profile_dataframe(df)
    assert prof["rows"] == 121 and prof["duplicate_rows"] == 1
    assert prof["column_profiles"]["expenditure"]["missing"] == 1
    kinds = {(i["kind"], i["column"]) for i in quality_report(df, prof)["issues"]}
    assert ("duplicate_rows", None) in kinds
    assert ("missing_values", "expenditure") in kinds
    assert ("inconsistent_values", "department") in kinds      # 'Engineering' vs 'engineering '


def test_trend_anomaly_detection_flags_planted_spike():
    an = find_trend_anomalies(fin().df)
    assert any(a["column"] == "expenditure" and a["period"] == "2024-06" and a["direction"] == "spike" for a in an)


def test_duckdb_results_match_pandas_exactly():
    df = fin().df
    eng = DuckEngine({"fin": df})
    res = eng.execute("SELECT department, SUM(expenditure) AS total FROM fin GROUP BY department ORDER BY total DESC")
    expected = df.groupby("department")["expenditure"].sum().sort_values(ascending=False)
    assert res.df.iloc[0]["department"] == expected.index[0]
    assert res.df.iloc[0]["total"] == pytest.approx(expected.iloc[0])
    avg = eng.execute("SELECT AVG(revenue) AS a FROM fin WHERE revenue > 0").df["a"].iloc[0]
    assert avg == pytest.approx(df.loc[df.revenue > 0, "revenue"].mean())


def test_engine_enforces_limits_and_blocks_file_access(tmp_path):
    secret = tmp_path / "secret.csv"
    secret.write_text("x\n1\n")
    eng = DuckEngine({"t": pd.DataFrame({"a": range(5000)})})
    res = eng.execute("SELECT * FROM t", max_rows=100)
    assert len(res.df) == 100 and res.truncated
    for sql in [f"SELECT * FROM read_csv('{secret.as_posix()}')", "COPY t TO 'x.csv'", "ATTACH 'x.db'",
                "INSTALL httpfs", "SELECT * FROM t; DROP TABLE t", "SELECT * FROM other"]:
        with pytest.raises(UnsafeQuery):
            eng.execute(sql)


def test_engine_timeout():
    eng = DuckEngine({"t": pd.DataFrame({"a": range(6000)})})
    with pytest.raises(UnsafeQuery, match="time limit"):
        eng.execute("SELECT COUNT(*) FROM t a, t b, t c WHERE a.a + b.a + c.a = 7", timeout=0.5)


def test_quarter_comparison_and_join():
    sheets = load_tabular(".xlsx", (DS / "product_sales.xlsx").read_bytes(), file_stem="ps")
    eng = DuckEngine({"products": sheets[0].df, "sales": sheets[1].df})
    q = eng.execute("SELECT quarter, SUM(units) AS u FROM sales GROUP BY quarter ORDER BY quarter").df
    assert q["u"].sum() == sheets[1].df["units"].sum() and len(q) == 4
    sql = build_join_sql("sales", "products", [("product", "product")])
    j = eng.execute(sql).df
    assert "category" in j.columns and len(j) == 400


def test_aggregate_builder_quotes_and_rejects_unknown_columns():
    cols = {"department": "VARCHAR", "expenditure": "DOUBLE"}
    sql = build_aggregate_sql("fin", cols, group_by=["department"], measure="expenditure", agg="sum",
                              filters=[("department", "=", "R&D'; DROP TABLE fin; --")], limit=5)
    assert "DROP TABLE fin" in sql and "''; DROP" in sql          # escaped inside a literal
    eng = DuckEngine({"fin": fin().df})
    assert eng.execute(sql).df.empty                              # no such department; and nothing was dropped
    with pytest.raises(ValidationFailed):
        build_aggregate_sql("fin", cols, group_by=["nope"], measure=None, agg="count")
    with pytest.raises(ValidationFailed):
        build_aggregate_sql("fin", cols, group_by=[], measure="expenditure", agg="exec")


def test_export_neutralizes_formulas_and_roundtrips():
    df = pd.DataFrame({"name": ["=HYPERLINK(\"http://evil\")", "+cmd|calc", "ok"], "n": [1, 2, 3]})
    csv_text = export.to_csv_bytes(df).decode("utf-8-sig")
    assert "'=HYPERLINK" in csv_text and "'+cmd" in csv_text
    back = pd.read_excel(io.BytesIO(export.to_xlsx_bytes({"r": df})))
    assert back["name"].iloc[0].startswith("'=") and back["n"].tolist() == [1, 2, 3]


def test_chart_selection():
    ts = pd.DataFrame({"m": pd.date_range("2024-01-01", periods=5, freq="MS"), "v": np.arange(5)})
    assert suggest_spec(ts)["type"] == "line"
    cat = pd.DataFrame({"d": list("abcdefgh"), "v": range(8)})
    assert suggest_spec(cat)["type"] == "bar"
    assert make_figure(cat, {"type": "bar", "x": "nope", "y": "v"}) is not None   # bad spec -> auto
    assert make_figure(pd.DataFrame({"a": ["x"]})) is None                          # table is better
