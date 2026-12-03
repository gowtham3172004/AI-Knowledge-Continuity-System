"""Column profiling, missing values, duplicates, statistics and data-quality reporting."""
from __future__ import annotations

import math
import re
from typing import Any

import numpy as np
import pandas as pd


def logical_type(s: pd.Series) -> str:
    if pd.api.types.is_bool_dtype(s):
        return "boolean"
    if pd.api.types.is_integer_dtype(s):
        return "integer"
    if pd.api.types.is_float_dtype(s):
        return "float"
    if pd.api.types.is_datetime64_any_dtype(s):
        return "datetime"
    nunique = s.nunique(dropna=True)
    n = max(s.notna().sum(), 1)
    if nunique <= 50 or nunique / n <= 0.05:
        return "categorical"
    return "text"


def _py(v: Any) -> Any:
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating, float)):
        return None if (isinstance(v, float) and math.isnan(v)) else float(v)
    if isinstance(v, (pd.Timestamp,)):
        return v.isoformat()
    if isinstance(v, np.bool_):
        return bool(v)
    return v


def profile_column(s: pd.Series) -> dict:
    n = len(s)
    missing = int(s.isna().sum())
    lt = logical_type(s)
    out: dict[str, Any] = {
        "dtype": str(s.dtype), "type": lt, "count": n - missing, "missing": missing,
        "missing_pct": round(missing / n * 100, 2) if n else 0.0, "unique": int(s.nunique(dropna=True)),
    }
    if lt in ("integer", "float"):
        x = s.dropna().astype(float)
        if len(x):
            q1, med, q3 = x.quantile([0.25, 0.5, 0.75])
            iqr = q3 - q1
            outliers = int(((x < q1 - 1.5 * iqr) | (x > q3 + 1.5 * iqr)).sum()) if iqr > 0 else 0
            out.update({"min": _py(x.min()), "max": _py(x.max()), "mean": _py(x.mean()),
                        "median": _py(med), "std": _py(x.std()) if len(x) > 1 else None,
                        "q1": _py(q1), "q3": _py(q3), "sum": _py(x.sum()), "outliers_iqr": outliers,
                        "zeros": int((x == 0).sum()), "negatives": int((x < 0).sum())})
    elif lt == "datetime":
        x = s.dropna()
        if len(x):
            out.update({"min": x.min().isoformat(), "max": x.max().isoformat()})
    else:
        vc = s.dropna().astype(str).value_counts().head(5)
        out["top_values"] = [{"value": k, "count": int(v)} for k, v in vc.items()]
        if lt == "text":
            lens = s.dropna().astype(str).str.len()
            out["avg_length"] = round(float(lens.mean()), 1) if len(lens) else 0.0
    return out


def _variant_groups(s: pd.Series) -> list[list[str]]:
    """Values that differ only by case/whitespace/punctuation (e.g. 'Sales', 'sales ', 'SALES')."""
    vals = s.dropna().astype(str).unique()
    if len(vals) > 5000:
        return []
    groups: dict[str, set[str]] = {}
    for v in vals:
        groups.setdefault(re.sub(r"[\W_]+", "", v.lower()), set()).add(v)
    return [sorted(g) for g in groups.values() if len(g) > 1][:5]


def profile_dataframe(df: pd.DataFrame) -> dict:
    cols = {c: profile_column(df[c]) for c in df.columns}
    dup = int(df.duplicated().sum())
    return {"rows": int(len(df)), "columns": int(df.shape[1]), "duplicate_rows": dup,
            "duplicate_pct": round(dup / len(df) * 100, 2) if len(df) else 0.0,
            "missing_cells": int(df.isna().sum().sum()),
            "memory_mb": round(float(df.memory_usage(deep=True).sum()) / 1_048_576, 2),
            "column_profiles": cols}


def quality_report(df: pd.DataFrame, profile: dict | None = None) -> dict:
    """List concrete, reproducible data-quality issues. Nothing here is estimated by an LLM."""
    prof = profile or profile_dataframe(df)
    issues: list[dict] = []

    def add(sev: str, kind: str, col: str | None, msg: str, **extra: Any) -> None:
        issues.append({"severity": sev, "kind": kind, "column": col, "message": msg, **extra})

    if prof["duplicate_rows"]:
        add("medium", "duplicate_rows", None,
            f"{prof['duplicate_rows']} fully duplicated row(s) ({prof['duplicate_pct']}%).")
    for c, p in prof["column_profiles"].items():
        if p["missing_pct"] >= 50:
            add("high", "missing_values", c, f"{p['missing_pct']}% of values are missing.")
        elif p["missing_pct"] >= 5:
            add("medium", "missing_values", c, f"{p['missing_pct']}% of values are missing.")
        elif p["missing"]:
            add("low", "missing_values", c, f"{p['missing']} missing value(s).")
        if p["count"] > 1 and p["unique"] == 1:
            add("low", "constant_column", c, "Column contains a single constant value.")
        if p["type"] in ("integer", "float") and p.get("outliers_iqr"):
            add("low", "outliers", c, f"{p['outliers_iqr']} value(s) outside 1.5×IQR.")
        if p["type"] in ("categorical", "text"):
            groups = _variant_groups(df[c])
            if groups:
                add("medium", "inconsistent_values", c,
                    "Values that differ only by case/spacing/punctuation: "
                    + "; ".join(" / ".join(repr(x) for x in g[:4]) for g in groups[:3]), groups=groups)
        if df[c].dtype == object:
            kinds = {type(v).__name__ for v in df[c].dropna().head(2000)}
            if len(kinds) > 1:
                add("medium", "mixed_types", c, f"Column mixes value types: {sorted(kinds)}.")
        if p["type"] in ("integer", "float") and p.get("negatives") and re.search(
                r"qty|quantity|count|price|amount|revenue|salary|age|units|cost", c, re.I):
            add("medium", "unexpected_negatives", c, f"{p['negatives']} negative value(s) in a column that "
                "is normally non-negative.")
    order = {"high": 0, "medium": 1, "low": 2}
    issues.sort(key=lambda i: order[i["severity"]])
    return {"issues": issues, "n_issues": len(issues),
            "summary": {s: sum(1 for i in issues if i["severity"] == s) for s in ("high", "medium", "low")}}


def find_trend_anomalies(df: pd.DataFrame, *, z_threshold: float = 3.5, max_results: int = 10) -> list[dict]:
    """Unusual period-over-period changes: monthly sums per numeric column over the first datetime column.

    Uses the robust modified z-score (median/MAD), so one spike does not hide itself.
    """
    dt_cols = [c for c in df.columns if pd.api.types.is_datetime64_any_dtype(df[c])]
    num_cols = [c for c in df.columns if pd.api.types.is_numeric_dtype(df[c]) and not pd.api.types.is_bool_dtype(df[c])]
    if not dt_cols or not num_cols:
        return []
    dcol = dt_cols[0]
    out: list[dict] = []
    for m in num_cols[:8]:
        series = df.dropna(subset=[dcol, m]).set_index(dcol)[m].resample("MS").sum()
        if len(series) < 6:
            continue
        change = series.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
        if len(change) < 5:
            continue
        med = change.median()
        mad = (change - med).abs().median()
        if mad == 0:
            continue
        mz = 0.6745 * (change - med) / mad
        for ts, z in mz.items():
            if abs(z) >= z_threshold:
                out.append({"column": m, "period": ts.strftime("%Y-%m"), "value": _py(series[ts]),
                            "change_pct": round(float(change[ts]) * 100, 1), "modified_z": round(float(z), 2),
                            "direction": "spike" if z > 0 else "drop"})
    out.sort(key=lambda r: -abs(r["modified_z"]))
    return out[:max_results]
