"""Signed session tokens (JWT, HS256). Revocation is enforced server-side via the sessions table."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import jwt

from app.config import Settings, get_settings
from app.core.errors import AuthenticationError

ALGO = "HS256"
ISSUER = "aikcs"


def create_token(user_id: str, org_id: str, role: str, settings: Settings | None = None,
                 ttl_minutes: int | None = None) -> tuple[str, str, datetime]:
    """Returns (token, jti, expires_at)."""
    s = settings or get_settings()
    now = datetime.now(timezone.utc)
    exp = now + timedelta(minutes=ttl_minutes or s.SESSION_TTL_MINUTES)
    jti = uuid.uuid4().hex
    payload = {"sub": user_id, "org": org_id, "role": role, "jti": jti, "iss": ISSUER,
               "iat": int(now.timestamp()), "exp": int(exp.timestamp())}
    return jwt.encode(payload, s.SECRET_KEY.get_secret_value(), algorithm=ALGO), jti, exp


def decode_token(token: str, settings: Settings | None = None) -> dict:
    s = settings or get_settings()
    try:
        return jwt.decode(token, s.SECRET_KEY.get_secret_value(), algorithms=[ALGO], issuer=ISSUER,
                          options={"require": ["exp", "sub", "jti", "iss"]})
    except jwt.ExpiredSignatureError as e:
        raise AuthenticationError("Session expired. Please sign in again.") from e
    except jwt.PyJWTError as e:
        raise AuthenticationError("Invalid session token.") from e
