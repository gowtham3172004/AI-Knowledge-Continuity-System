"""Dataset service: CSV/Excel upload, profiling, SQL + natural-language analytics, history, export."""
from __future__ import annotations

import io
import threading
from collections import OrderedDict
from pathlib import Path

import pandas as pd
from sqlalchemy import select

from app.analytics import export
from app.analytics.engine import DuckEngine, QueryResult
from app.analytics.nlquery import NLResult, generate_and_run
from app.analytics.profile import find_trend_anomalies, profile_dataframe, quality_report
from app.analytics.tabular import SheetFrame, load_tabular, safe_identifier
from app.core.errors import NotFound, ValidationFailed
from app.database import session_scope
from app.models import Dataset, QueryHistory
from app.security.rbac import Perm
from app.security.uploads import TABULAR_EXTS, validate_upload
from app.services import audit
from app.services.auth import Principal
from app.services.container import Services
from app.services.llm_prefs import use_org_llm

_CACHE_MAX = 8


class _FrameCache:
    def __init__(self) -> None:
        self._d: OrderedDict[tuple[str, str], pd.DataFrame] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            if key in self._d:
                self._d.move_to_end(key)
                return self._d[key]
        return None

    def put(self, key, df):
        with self._lock:
            self._d[key] = df
            self._d.move_to_end(key)
            while len(self._d) > _CACHE_MAX:
                self._d.popitem(last=False)

    def drop(self, key):
        with self._lock:
            self._d.pop(key, None)


_frames = _FrameCache()


def _to_parquet(df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    try:
        df.to_parquet(buf, index=False)
    except Exception:  # noqa: BLE001 - mixed-type object columns: stringify and retry
        d2 = df.copy()
        for c in d2.columns:
            if d2[c].dtype == object:
                d2[c] = d2[c].astype(str)
        buf = io.BytesIO()
        d2.to_parquet(buf, index=False)
    return buf.getvalue()


class DatasetService:
    def __init__(self, services: Services) -> None:
        self.svc = services

    # ------------------------------------------------------------------- upload
    def upload(self, principal: Principal, filename: str, data: bytes) -> list[Dataset]:
        principal.require(Perm.CONTRIBUTE)
        v = validate_upload(filename, data, max_bytes=self.svc.settings.max_upload_bytes,
                            allowed=TABULAR_EXTS)
        stem = Path(v.original_name).stem
        sheets: list[SheetFrame] = load_tabular(v.extension, data, file_stem=stem)
        created: list[Dataset] = []
        with session_scope() as s:
            taken = {t for t in s.scalars(select(Dataset.name).where(Dataset.org_id == principal.org_id))}
            for sh in sheets:
                label = stem if (v.extension == ".csv" or len(sheets) == 1) else f"{stem}_{sh.name}"
                name = safe_identifier(label, taken)
                prof = profile_dataframe(sh.df)
                key = self.svc.storage.put(principal.org_id, f"ds_{name}_{v.storage_name}.parquet",
                                           _to_parquet(sh.df))
                ds = Dataset(
                    org_id=principal.org_id, owner_id=principal.user_id, name=name,
                    source_file=v.original_name, sheet=sh.name if v.extension != ".csv" else None,
                    storage_key=key, n_rows=prof["rows"], n_cols=prof["columns"],
                    columns=[{"name": c, "label": sh.original_columns[c], "type": prof["column_profiles"][c]["type"],
                              "dtype": prof["column_profiles"][c]["dtype"]} for c in sh.df.columns],
                    profile=prof)
                s.add(ds)
                s.flush()
                _frames.put((principal.org_id, ds.id), sh.df)
                created.append(ds)
            audit.record(s, action="dataset.upload", org_id=principal.org_id, user_id=principal.user_id,
                         target_type="dataset", details={"file": v.original_name, "sheets": len(sheets)})
        return created

    # -------------------------------------------------------------------- access
    def list(self, p: Principal) -> list[Dataset]:
        p.require(Perm.QUERY)
        with session_scope() as s:
            return list(s.scalars(select(Dataset).where(Dataset.org_id == p.org_id)
                                  .order_by(Dataset.created_at.desc())))

    def get(self, p: Principal, dataset_id: str) -> Dataset:
        p.require(Perm.QUERY)
        with session_scope() as s:
            ds = s.scalar(select(Dataset).where(Dataset.id == dataset_id, Dataset.org_id == p.org_id))
            if ds is None:
                raise NotFound("Dataset not found.")
            return ds

    def frame(self, p: Principal, ds: Dataset) -> pd.DataFrame:
        key = (p.org_id, ds.id)
        df = _frames.get(key)
        if df is None:
            df = pd.read_parquet(io.BytesIO(self.svc.storage.get(p.org_id, ds.storage_key)))
            _frames.put(key, df)
        return df

    def delete(self, p: Principal, dataset_id: str) -> None:
        ds = self.get(p, dataset_id)
        if ds.owner_id != p.user_id:
            p.require(Perm.MANAGE_CONTENT)
        else:
            p.require(Perm.DELETE_OWN)
        self.svc.storage.delete(p.org_id, ds.storage_key)
        _frames.drop((p.org_id, ds.id))
        with session_scope() as s:
            row = s.get(Dataset, ds.id)
            if row is not None and row.org_id == p.org_id:
                s.delete(row)
            audit.record(s, action="dataset.delete", org_id=p.org_id, user_id=p.user_id,
                         target_type="dataset", target_id=dataset_id)

    def preview(self, p: Principal, dataset_id: str, rows: int = 50) -> pd.DataFrame:
        return self.frame(p, self.get(p, dataset_id)).head(rows)

    def quality(self, p: Principal, dataset_id: str) -> dict:
        ds = self.get(p, dataset_id)
        df = self.frame(p, ds)
        return {"quality": quality_report(df, ds.profile), "anomalies": find_trend_anomalies(df)}

    # --------------------------------------------------------------------- queries
    def _engine(self, p: Principal, dataset_ids: list[str]) -> tuple[DuckEngine, list[Dataset]]:
        if not dataset_ids:
            raise ValidationFailed("Select at least one dataset.")
        sets = [self.get(p, d) for d in dict.fromkeys(dataset_ids)]
        return DuckEngine({d.name: self.frame(p, d) for d in sets}), sets

    def run_sql(self, p: Principal, dataset_ids: list[str], sql: str, *, question: str = "") -> QueryResult:
        p.require(Perm.QUERY)
        engine, sets = self._engine(p, dataset_ids)
        s_ = self.svc.settings
        try:
            res = engine.execute(sql, max_rows=s_.QUERY_MAX_ROWS, timeout=s_.QUERY_TIMEOUT_SECONDS)
        except Exception as e:
            self._history(p, sets[0].id, question, sql, "rejected" if e.__class__.__name__ == "UnsafeQuery"
                          else "error", 0, 0.0, getattr(e, "message", str(e)))
            raise
        self._history(p, sets[0].id, question, res.sql, "ok", len(res.df), res.duration_ms, None)
        return res

    async def ask(self, p: Principal, dataset_ids: list[str], question: str) -> tuple[NLResult, QueryResult]:
        p.require(Perm.QUERY)
        question = (question or "").strip()
        if not question:
            raise ValidationFailed("Please enter a question.")
        engine, sets = self._engine(p, dataset_ids)
        s_ = self.svc.settings
        tables = []
        for d in sets:
            df = engine.tables[d.name]
            cols = []
            for c in d.columns:
                entry = {"name": c["name"], "type": c["dtype"]}
                if c["type"] == "categorical":
                    entry["samples"] = [str(v) for v in df[c["name"]].dropna().unique()[:8]]
                cols.append(entry)
            tables.append({"name": d.name, "columns": cols})

        def run(sql: str) -> QueryResult:
            return engine.execute(sql, max_rows=s_.QUERY_MAX_ROWS, timeout=s_.QUERY_TIMEOUT_SECONDS)

        with use_org_llm(p.org_id):
            nl, res = await generate_and_run(self.svc.gateway, question=question, tables=tables,
                                             dialect="duckdb", run=run)
        self._history(p, sets[0].id, question, res.sql, "ok", len(res.df), res.duration_ms, None)
        return nl, res

    def _history(self, p: Principal, source_id: str, question: str, sql: str, status: str, rows: int,
                 ms: float, error: str | None) -> None:
        with session_scope() as s:
            s.add(QueryHistory(org_id=p.org_id, user_id=p.user_id, source_type="dataset", source_id=source_id,
                               question=question[:2000], sql=sql[:8000], status=status, error=(error or "")[:500] or None,
                               row_count=rows, duration_ms=ms))

    def history(self, p: Principal, limit: int = 50) -> list[QueryHistory]:
        p.require(Perm.QUERY)
        with session_scope() as s:
            q = select(QueryHistory).where(QueryHistory.org_id == p.org_id, QueryHistory.source_type == "dataset")
            if p.role not in ("owner", "admin"):
                q = q.where(QueryHistory.user_id == p.user_id)
            return list(s.scalars(q.order_by(QueryHistory.created_at.desc()).limit(limit)))

    # ---------------------------------------------------------------------- export
    @staticmethod
    def export_csv(df: pd.DataFrame) -> bytes:
        return export.to_csv_bytes(df)

    @staticmethod
    def export_xlsx(df: pd.DataFrame, name: str = "result") -> bytes:
        return export.to_xlsx_bytes({name: df})

