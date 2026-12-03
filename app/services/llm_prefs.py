"""Per-organization LLM provider preference (stored non-secretly in org_settings)."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import select

from app.core.errors import ValidationFailed
from app.database import session_scope
from app.llm.gateway import preferred_provider
from app.models import OrgSetting
from app.security.rbac import Perm
from app.services import audit
from app.services.auth import Principal
from app.services.container import Services

KEY = "llm.provider"


def get_org_provider(org_id: str) -> str | None:
    with session_scope() as s:
        row = s.scalar(select(OrgSetting).where(OrgSetting.org_id == org_id, OrgSetting.key == KEY))
        return (row.value or {}).get("provider") if row else None


def set_org_provider(svc: Services, p: Principal, provider: str | None) -> None:
    p.require(Perm.MANAGE_SETTINGS)
    if provider and provider not in svc.gateway.providers:
        raise ValidationFailed("Unknown provider.")
    if provider and not svc.gateway.providers[provider].is_configured():
        raise ValidationFailed(f"Provider '{provider}' is not configured on this server.")
    with session_scope() as s:
        row = s.scalar(select(OrgSetting).where(OrgSetting.org_id == p.org_id, OrgSetting.key == KEY))
        if row is None:
            row = OrgSetting(org_id=p.org_id, key=KEY, value={})
            s.add(row)
        row.value = {"provider": provider}
        audit.record(s, action="settings.llm_provider", org_id=p.org_id, user_id=p.user_id,
                     details={"provider": provider})


@contextmanager
def use_org_llm(org_id: str) -> Iterator[None]:
    token = preferred_provider.set(get_org_provider(org_id))
    try:
        yield
    finally:
        preferred_provider.reset(token)
