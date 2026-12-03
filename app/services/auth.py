"""Registration, login, sessions and user management."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta

from email_validator import EmailNotValidError, validate_email
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.errors import (AuthenticationError, Conflict, NotFound, PermissionDenied,
                             ValidationFailed)
from app.models import Organization, User, UserSession, utcnow
from app.security.passwords import (DUMMY_HASH, hash_password, needs_rehash,
                                    validate_password_strength, verify_password)
from app.security.rbac import Perm, Role, require_permission
from app.security.tokens import create_token, decode_token
from app.services import audit

MAX_FAILED = 5
LOCK_MINUTES = 15


@dataclass(frozen=True)
class Principal:
    user_id: str
    org_id: str
    role: str
    email: str
    full_name: str
    session_id: str

    def require(self, perm: Perm) -> None:
        require_permission(self.role, perm)


def _norm_email(email: str) -> str:
    try:
        return validate_email(email.strip(), check_deliverability=False).normalized.lower()
    except EmailNotValidError as e:
        raise ValidationFailed(f"Invalid e-mail address: {e}") from e


def _slugify(name: str, session: Session) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "org"
    slug, n = base, 1
    while session.scalar(select(Organization.id).where(Organization.slug == slug)):
        n += 1
        slug = f"{base}-{n}"
    return slug


def register(session: Session, *, email: str, password: str, full_name: str, org_name: str,
             settings: Settings | None = None, ip: str | None = None) -> User:
    s = settings or get_settings()
    if not s.ALLOW_REGISTRATION:
        raise PermissionDenied("Self-registration is disabled on this deployment.")
    email = _norm_email(email)
    validate_password_strength(password)
    org_name = org_name.strip()
    if not (2 <= len(org_name) <= 200):
        raise ValidationFailed("Organization name must be 2-200 characters.")
    if session.scalar(select(User.id).where(User.email == email)):
        raise Conflict("An account with this e-mail already exists.")
    org = Organization(name=org_name, slug=_slugify(org_name, session))
    session.add(org)
    session.flush()
    user = User(org_id=org.id, email=email, full_name=full_name.strip()[:200],
                password_hash=hash_password(password), role=Role.OWNER.value)
    session.add(user)
    session.flush()
    audit.record(session, action="auth.register", org_id=org.id, user_id=user.id, ip=ip)
    return user


def login(session: Session, *, email: str, password: str, settings: Settings | None = None,
          ip: str | None = None, user_agent: str | None = None) -> tuple[str, Principal]:
    s = settings or get_settings()
    email_n = email.strip().lower()
    user = session.scalar(select(User).where(User.email == email_n))
    now = utcnow()
    if user is None:
        verify_password(password, DUMMY_HASH)  # equalise timing
        raise AuthenticationError("Invalid e-mail or password.")
    if user.locked_until and user.locked_until > now:
        audit.record(session, action="auth.login_locked", org_id=user.org_id, user_id=user.id, ip=ip)
        raise AuthenticationError("Account temporarily locked after repeated failed sign-ins. Try later.")
    if not verify_password(password, user.password_hash) or not user.is_active:
        user.failed_logins += 1
        if user.failed_logins >= MAX_FAILED:
            user.locked_until = now + timedelta(minutes=LOCK_MINUTES)
            user.failed_logins = 0
        audit.record(session, action="auth.login_failed", org_id=user.org_id, user_id=user.id, ip=ip)
        session.commit()  # persist the counter even though we raise
        raise AuthenticationError("Invalid e-mail or password.")
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    user.failed_logins = 0
    user.locked_until = None
    user.last_login_at = now
    token, jti, exp = create_token(user.id, user.org_id, user.role, s)
    session.add(UserSession(id=jti, user_id=user.id, expires_at=exp, ip=ip,
                            user_agent=(user_agent or "")[:300]))
    audit.record(session, action="auth.login", org_id=user.org_id, user_id=user.id, ip=ip)
    return token, Principal(user.id, user.org_id, user.role, user.email, user.full_name, jti)


def authenticate(session: Session, token: str, settings: Settings | None = None) -> Principal:
    claims = decode_token(token, settings)
    sess = session.get(UserSession, claims["jti"])
    if sess is None or sess.revoked or sess.expires_at <= utcnow():
        raise AuthenticationError("Session is no longer valid. Please sign in again.")
    user = session.get(User, claims["sub"])
    if user is None or not user.is_active:
        raise AuthenticationError("Account is disabled.")
    # role/org always come from the database, never from the token body
    return Principal(user.id, user.org_id, user.role, user.email, user.full_name, sess.id)


def logout(session: Session, principal: Principal) -> None:
    sess = session.get(UserSession, principal.session_id)
    if sess:
        sess.revoked = True
    audit.record(session, action="auth.logout", org_id=principal.org_id, user_id=principal.user_id)


def change_password(session: Session, principal: Principal, old: str, new: str) -> None:
    user = session.get(User, principal.user_id)
    if user is None or not verify_password(old, user.password_hash):
        raise AuthenticationError("Current password is incorrect.")
    validate_password_strength(new)
    user.password_hash = hash_password(new)
    for sess in session.scalars(select(UserSession).where(UserSession.user_id == user.id)):
        if sess.id != principal.session_id:
            sess.revoked = True
    audit.record(session, action="auth.password_changed", org_id=user.org_id, user_id=user.id)


# ---------------------------------------------------------------- user administration
def list_users(session: Session, principal: Principal) -> list[User]:
    principal.require(Perm.MANAGE_USERS)
    return list(session.scalars(select(User).where(User.org_id == principal.org_id)
                                .order_by(User.created_at)))


def create_user(session: Session, principal: Principal, *, email: str, password: str, full_name: str,
                role: str) -> User:
    principal.require(Perm.MANAGE_USERS)
    try:
        role_v = Role(role)
    except ValueError as e:
        raise ValidationFailed("Unknown role.") from e
    if role_v is Role.OWNER and principal.role != Role.OWNER.value:
        raise PermissionDenied("Only owners can create owners.")
    email = _norm_email(email)
    validate_password_strength(password)
    if session.scalar(select(User.id).where(User.email == email)):
        raise Conflict("An account with this e-mail already exists.")
    user = User(org_id=principal.org_id, email=email, full_name=full_name.strip()[:200],
                password_hash=hash_password(password), role=role_v.value)
    session.add(user)
    session.flush()
    audit.record(session, action="user.create", org_id=principal.org_id, user_id=principal.user_id,
                 target_type="user", target_id=user.id, details={"role": role_v.value})
    return user


def update_user(session: Session, principal: Principal, user_id: str, *, role: str | None = None,
                is_active: bool | None = None) -> User:
    principal.require(Perm.MANAGE_USERS)
    user = session.scalar(select(User).where(User.id == user_id, User.org_id == principal.org_id))
    if user is None:
        raise NotFound("User not found.")
    if role is not None:
        try:
            new_role = Role(role)
        except ValueError as e:
            raise ValidationFailed("Unknown role.") from e
        if user.role == Role.OWNER.value and new_role is not Role.OWNER:
            owners = session.scalar(select(func.count()).select_from(User).where(
                User.org_id == principal.org_id, User.role == Role.OWNER.value, User.is_active))
            if owners <= 1:
                raise ValidationFailed("An organization must keep at least one owner.")
        if (new_role is Role.OWNER or user.role == Role.OWNER.value) and principal.role != Role.OWNER.value:
            raise PermissionDenied("Only owners can change owner roles.")
        user.role = new_role.value
    if is_active is not None:
        if user.id == principal.user_id and not is_active:
            raise ValidationFailed("You cannot deactivate yourself.")
        user.is_active = is_active
        if not is_active:
            for sess in session.scalars(select(UserSession).where(UserSession.user_id == user.id)):
                sess.revoked = True
    audit.record(session, action="user.update", org_id=principal.org_id, user_id=principal.user_id,
                 target_type="user", target_id=user.id, details={"role": role, "is_active": is_active})
    return user


