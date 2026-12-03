"""FastAPI dependencies: service container, authentication, client IP, rate limiting."""
from __future__ import annotations

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.errors import AuthenticationError
from app.database import session_scope
from app.services import auth
from app.services.auth import Principal
from app.services.container import Services, get_services

_bearer = HTTPBearer(auto_error=False)


def services_dep(request: Request) -> Services:
    return getattr(request.app.state, "services", None) or get_services()


def client_ip(request: Request) -> str:
    if getattr(request.app.state, "trust_proxy", False):
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def bearer_token(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> str:
    if creds is None or not creds.credentials:
        raise AuthenticationError("Authentication required.")
    return creds.credentials


def principal_dep(token: str = Depends(bearer_token), svc: Services = Depends(services_dep)) -> Principal:
    with session_scope() as s:
        return auth.authenticate(s, token, svc.settings)


def llm_limited(request: Request, p: Principal = Depends(principal_dep),
                svc: Services = Depends(services_dep)) -> Principal:
    svc.limiter_llm.check(f"llm:{p.user_id}")
    return p
