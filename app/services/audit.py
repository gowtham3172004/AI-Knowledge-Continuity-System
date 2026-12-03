"""Audit logging. Never records secrets or message bodies, only who did what to which object."""
from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.core.logging import get_logger, redact
from app.models import AuditLog

log = get_logger("audit")


def record(session: Session, *, action: str, org_id: str | None = None, user_id: str | None = None,
           target_type: str | None = None, target_id: str | None = None, ip: str | None = None,
           details: dict[str, Any] | None = None) -> None:
    safe = {k: (redact(v) if isinstance(v, str) else v) for k, v in (details or {}).items()}
    session.add(AuditLog(org_id=org_id, user_id=user_id, action=action, target_type=target_type,
                         target_id=target_id, ip=ip, details=safe))
    log.info("audit action=%s org=%s user=%s target=%s/%s", action, org_id, user_id, target_type, target_id)
