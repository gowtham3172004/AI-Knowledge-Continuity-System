"""Load CSV / Excel files into typed DataFrames (all sheets) with SQL-safe column names."""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass

import pandas as pd

from app.core.errors import ValidationFailed

POLARS_THRESHOLD_BYTES = 5 * 1024 * 1024  # large CSVs are parsed with Polars (multi-threaded)
MAX_ROWS = 2_000_000
MAX_COLS = 500


@dataclass
class SheetFrame:
    name: str                       # sheet name (or file stem for CSV)
    df: pd.DataFrame                # columns renamed to SQL-safe identifiers
    original_columns: dict[str, str]  # safe -> original label


def safe_identifier(label: object, taken: set[str]) -> str:
    base = re.sub(r"[^0-9a-zA-Z_]+", "_", str(label).strip()).strip("_").lower() or "col"
    if base[0].isdigit():
        base = "c_" + base
    name, i = base, 2
    while name in taken:
        name, i = f"{base}_{i}", i + 1
    taken.add(name)
    return name


def table_name(label: str) -> str:
    return safe_identifier(label, set())


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _read_csv(data: bytes) -> pd.DataFrame:
    sample = _decode(data[:65536])
    try:
        sep = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except csv.Error:
        sep = ","
    if len(data) >= POLARS_THRESHOLD_BYTES:
        import polars as pl
        try:
            return pl.read_csv(io.BytesIO(data), separator=sep, infer_schema_length=10_000,
                               ignore_errors=True, encoding="utf8-lossy").to_pandas()
        except Exception:  # noqa: BLE001 - fall back to pandas on any polars parsing edge case
            pass
    try:
        return pd.read_csv(io.BytesIO(data), sep=sep, encoding="utf-8-sig", low_memory=False)
    except UnicodeDecodeError:
        return pd.read_csv(io.BytesIO(data), sep=sep, encoding="cp1252", low_memory=False)
    except pd.errors.EmptyDataError as e:
        raise ValidationFailed("The CSV file is empty.") from e
    except pd.errors.ParserError as e:
        raise ValidationFailed(f"The CSV file could not be parsed: {str(e)[:150]}") from e


def _coerce_types(df: pd.DataFrame) -> pd.DataFrame:
    """Convert object columns that are really numbers / dates / booleans (>=90% parse success)."""
    for col in df.columns:
        s = df[col]
        if not (pd.api.types.is_object_dtype(s) or pd.api.types.is_string_dtype(s)):
            continue
        non_null = s.dropna()
        if non_null.empty:
            continue
        txt = non_null.astype(str).str.strip()
        low = txt.str.lower()
        if low.isin({"true", "false", "yes", "no", "y", "n"}).all():
            df[col] = s.astype(str).str.strip().str.lower().map(
                {"true": True, "yes": True, "y": True, "false": False, "no": False, "n": False})
            continue
        cleaned = txt.str.replace(r"[,\s$€£₹]", "", regex=True).str.replace(r"%$", "", regex=True)
        num = pd.to_numeric(cleaned, errors="coerce")
        if num.notna().mean() >= 0.9:
            df[col] = pd.to_numeric(s.astype(str).str.replace(r"[,\s$€£₹]", "", regex=True)
                                    .str.replace(r"%$", "", regex=True), errors="coerce")
            continue
        if txt.str.contains(r"\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}|\d{4}-\d{2}", regex=True).mean() >= 0.9:
            dt = pd.to_datetime(s, errors="coerce", format="mixed")
            if dt.notna().sum() / max(len(non_null), 1) >= 0.9:
                df[col] = dt
    return df


def _finalise(name: str, df: pd.DataFrame) -> SheetFrame | None:
    df = df.dropna(how="all").dropna(axis=1, how="all")
    if df.empty:
        return None
    if df.shape[1] > MAX_COLS:
        raise ValidationFailed(f"Sheet '{name}' has more than {MAX_COLS} columns.")
    if len(df) > MAX_ROWS:
        raise ValidationFailed(f"Sheet '{name}' has more than {MAX_ROWS:,} rows.")
    taken: set[str] = set()
    mapping: dict[str, str] = {}
    new_cols = []
    for c in df.columns:
        safe = safe_identifier(c, taken)
        mapping[safe] = str(c)
        new_cols.append(safe)
    df = df.copy()
    df.columns = new_cols
    return SheetFrame(name, _coerce_types(df).reset_index(drop=True), mapping)


def load_tabular(extension: str, data: bytes, *, file_stem: str) -> list[SheetFrame]:
    ext = extension.lower()
    sheets: list[SheetFrame] = []
    if ext == ".csv":
        frame = _finalise(file_stem, _read_csv(data))
        if frame:
            sheets.append(frame)
    elif ext in {".xlsx", ".xlsm", ".xls"}:
        engine = "xlrd" if ext == ".xls" else "openpyxl"
        try:
            book = pd.read_excel(io.BytesIO(data), sheet_name=None, engine=engine)
        except Exception as e:  # noqa: BLE001 - openpyxl/xlrd raise many different types for bad files
            raise ValidationFailed(f"The spreadsheet could not be read: {type(e).__name__}") from e
        for sheet_name, df in book.items():
            frame = _finalise(str(sheet_name), df)
            if frame:
                sheets.append(frame)
    else:
        raise ValidationFailed(f"Unsupported tabular format: {ext}")
    if not sheets:
        raise ValidationFailed("The file contains no data rows.")
    return sheets
