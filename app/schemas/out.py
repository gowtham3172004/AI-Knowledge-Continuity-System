"""Serializers: ORM/service objects -> JSON-safe dicts (never include secrets or password hashes)."""
from __future__ import annotations

import pandas as pd

from app.models import Dataset, Document, KnowledgeGap, QueryHistory, User


def iso(dt) -> str | None:
    return dt.isoformat() if dt else None


def user_out(u: User) -> dict:
    return {"id": u.id, "email": u.email, "full_name": u.full_name, "role": u.role, "is_active": u.is_active,
            "created_at": iso(u.created_at), "last_login_at": iso(u.last_login_at)}


def doc_out(d: Document) -> dict:
    return {"id": d.id, "name": d.original_name, "type": d.file_type, "size_bytes": d.size_bytes, "status": d.status,
            "error": d.error, "knowledge_type": d.knowledge_type, "version": d.version, "is_current": d.is_current,
            "chunk_count": d.chunk_count, "department": d.department, "injection_flags": d.injection_flags or [],
            "source_date": iso(d.source_date), "uploaded_at": iso(d.uploaded_at), "indexed_at": iso(d.indexed_at),
            "classification_signals": d.classification_signals or {}}


def gap_out(g: KnowledgeGap) -> dict:
    return {"id": g.id, "kind": g.kind, "title": g.title, "description": g.description, "severity": g.severity,
            "status": g.status, "evidence": g.evidence or {}, "document_ids": g.document_ids or [],
            "detected_by": g.detected_by, "occurrences": g.occurrences, "created_at": iso(g.created_at),
            "resolved_at": iso(g.resolved_at)}


def dataset_out(d: Dataset, *, full: bool = False) -> dict:
    out = {"id": d.id, "name": d.name, "source_file": d.source_file, "sheet": d.sheet, "rows": d.n_rows,
           "columns": d.n_cols, "created_at": iso(d.created_at),
           "schema": [{"name": c["name"], "label": c.get("label"), "type": c["type"]} for c in d.columns or []]}
    if full:
        out["profile"] = d.profile
    return out


def history_out(h: QueryHistory) -> dict:
    return {"id": h.id, "source_type": h.source_type, "source_id": h.source_id, "question": h.question,
            "sql": h.sql, "status": h.status, "error": h.error, "row_count": h.row_count,
            "duration_ms": h.duration_ms, "created_at": iso(h.created_at), "user_id": h.user_id}


def frame_out(df: pd.DataFrame, limit: int = 1000) -> dict:
    """DataFrame -> JSON rows (timestamps as ISO strings, NaN as null)."""
    safe = df.head(limit).copy()
    for c in safe.columns:
        if pd.api.types.is_datetime64_any_dtype(safe[c]):
            safe[c] = safe[c].dt.strftime("%Y-%m-%dT%H:%M:%S")
    safe = safe.astype(object).where(safe.notna(), None)
    return {"columns": [str(c) for c in safe.columns], "rows": safe.values.tolist(), "row_count": int(len(df))}
