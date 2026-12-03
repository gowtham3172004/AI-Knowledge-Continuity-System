"""Downloadable analytical results (CSV / XLSX) with spreadsheet-formula-injection protection."""
from __future__ import annotations

import io

import pandas as pd

_DANGEROUS = ("=", "+", "-", "@", "\t", "\r")


def _neutralize(v):
    if isinstance(v, str) and v.startswith(_DANGEROUS):
        return "'" + v
    return v


def sanitize_frame(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for c in out.columns:
        if out[c].dtype == object or pd.api.types.is_string_dtype(out[c]):
            out[c] = out[c].map(_neutralize)
    out.columns = [_neutralize(str(c)) for c in out.columns]
    return out


def to_csv_bytes(df: pd.DataFrame) -> bytes:
    return sanitize_frame(df).to_csv(index=False).encode("utf-8-sig")


def to_xlsx_bytes(sheets: dict[str, pd.DataFrame]) -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        for name, df in sheets.items():
            safe = "".join(ch for ch in name if ch not in "[]:*?/\\")[:31] or "Sheet"
            frame = sanitize_frame(df)
            for c in frame.columns:  # tz-aware datetimes are not supported by Excel
                if pd.api.types.is_datetime64tz_dtype(frame[c]):
                    frame[c] = frame[c].dt.tz_localize(None)
            frame.to_excel(xw, sheet_name=safe, index=False)
    return buf.getvalue()
