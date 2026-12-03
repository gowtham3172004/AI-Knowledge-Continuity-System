"""Role-based access control. Roles are per-organization."""
from __future__ import annotations

from enum import Enum

from app.core.errors import PermissionDenied


class Role(str, Enum):
    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"
    VIEWER = "viewer"


class Perm(str, Enum):
    QUERY = "query"                      # ask questions, view knowledge
    CONTRIBUTE = "contribute"            # upload documents/datasets, submit contributions
    DELETE_OWN = "delete_own"
    MANAGE_CONTENT = "manage_content"    # delete any doc, resolve gaps, review contributions
    MANAGE_CONNECTIONS = "manage_connections"
    QUERY_CONNECTIONS = "query_connections"
    MANAGE_USERS = "manage_users"
    VIEW_AUDIT = "view_audit"
    VIEW_SYSTEM = "view_system"
    MANAGE_SETTINGS = "manage_settings"


_MATRIX: dict[Role, set[Perm]] = {
    Role.VIEWER: {Perm.QUERY},
    Role.MEMBER: {Perm.QUERY, Perm.CONTRIBUTE, Perm.DELETE_OWN, Perm.QUERY_CONNECTIONS},
    Role.ADMIN: {Perm.QUERY, Perm.CONTRIBUTE, Perm.DELETE_OWN, Perm.QUERY_CONNECTIONS,
                 Perm.MANAGE_CONTENT, Perm.MANAGE_CONNECTIONS, Perm.VIEW_AUDIT, Perm.VIEW_SYSTEM},
    Role.OWNER: set(Perm),
}


def has_permission(role: str | Role, perm: Perm) -> bool:
    try:
        return perm in _MATRIX[Role(role)]
    except ValueError:
        return False


def require_permission(role: str | Role, perm: Perm) -> None:
    if not has_permission(role, perm):
        raise PermissionDenied(f"Your role does not allow this action ({perm.value}).")
