"""Persist LLM usage records (called from the gateway's usage hook; must never raise)."""
from __future__ import annotations

from app.core.logging import get_logger
from app.database import session_scope
from app.models import LLMUsage

log = get_logger(__name__)


def persist_usage_record(record: dict) -> None:
    try:
        with session_scope() as s:
            s.add(LLMUsage(
                org_id=record.get("org_id"), provider=record.get("provider", "?"),
                model=str(record.get("model", ""))[:120], ok=bool(record.get("ok")),
                prompt_tokens=int(record.get("prompt_tokens", 0) or 0),
                completion_tokens=int(record.get("completion_tokens", 0) or 0),
                latency_ms=float(record.get("latency_ms", 0.0) or 0.0),
                key_id=record.get("key_id"), error=(record.get("error") or None)))
    except Exception:  # noqa: BLE001 - telemetry must not break requests
        log.warning("could not persist LLM usage record", exc_info=True)
