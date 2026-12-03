"""Plotly chart construction from a result DataFrame (+ optional LLM/UI chart spec)."""
from __future__ import annotations

from typing import Any

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go

PALETTE = ["#2563eb", "#10b981", "#f59e0b", "#ef4444", "#8b5cf6", "#14b8a6", "#ec4899", "#64748b"]


def _is_num(s: pd.Series) -> bool:
    return pd.api.types.is_numeric_dtype(s) and not pd.api.types.is_bool_dtype(s)


def suggest_spec(df: pd.DataFrame) -> dict[str, Any]:
    if df.empty or df.shape[1] == 0:
        return {"type": "table"}
    cols = list(df.columns)
    num = [c for c in cols if _is_num(df[c])]
    dt = [c for c in cols if pd.api.types.is_datetime64_any_dtype(df[c])]
    cat = [c for c in cols if c not in num and c not in dt]
    if dt and num:
        return {"type": "line", "x": dt[0], "y": num[0]}
    if cat and num:
        kind = "pie" if len(df) <= 6 and df[cat[0]].is_unique else "bar"
        return {"type": kind, "x": cat[0], "y": num[0]}
    if len(num) >= 2:
        return {"type": "scatter", "x": num[0], "y": num[1]}
    if len(num) == 1 and len(df) > 5:
        return {"type": "hist", "x": num[0]}
    return {"type": "table"}


def make_figure(df: pd.DataFrame, spec: dict[str, Any] | None = None, *, dark: bool = False) -> go.Figure | None:
    """Returns None when a table is the right presentation. Invalid column references fall back to auto."""
    spec = dict(spec or {})
    cols = set(df.columns)
    if spec.get("type") not in {"bar", "line", "pie", "scatter", "hist"} or any(
            spec.get(k) and spec[k] not in cols for k in ("x", "y")):
        spec = suggest_spec(df)
    kind, x, y = spec.get("type"), spec.get("x"), spec.get("y")
    if kind == "table" or df.empty:
        return None
    work = df.head(500)
    template = "plotly_dark" if dark else "plotly_white"
    kw = dict(template=template, color_discrete_sequence=PALETTE)
    if kind == "bar" and x and y:
        fig = px.bar(work, x=x, y=y, **kw)
    elif kind == "line" and x and y:
        fig = px.line(work.sort_values(x), x=x, y=y, markers=True, **kw)
    elif kind == "pie" and x and y:
        fig = px.pie(work, names=x, values=y, template=template, color_discrete_sequence=PALETTE)
    elif kind == "scatter" and x and y:
        fig = px.scatter(work, x=x, y=y, **kw)
    elif kind == "hist" and x:
        fig = px.histogram(work, x=x, **kw)
    else:
        return None
    from app.charts_theme import neutralize
    neutralize(fig)
    fig.update_layout(margin=dict(l=10, r=10, t=30, b=10), height=360)
    return fig
