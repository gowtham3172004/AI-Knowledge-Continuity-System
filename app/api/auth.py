from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.api.deps import client_ip, principal_dep, services_dep
from app.database import session_scope
from app.schemas.out import user_out
from app.services import auth
from app.services.auth import Principal
from app.services.container import Services

router = APIRouter(tags=["auth"])


class RegisterIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=256)
    full_name: str = Field(default="", max_length=200)
    organization: str = Field(min_length=2, max_length=200)


class LoginIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=256)


class PasswordIn(BaseModel):
    old_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


class UserCreateIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=256)
    full_name: str = Field(default="", max_length=200)
    role: str = "member"


class UserUpdateIn(BaseModel):
    role: str | None = None
    is_active: bool | None = None


def _principal_out(p: Principal) -> dict:
    return {"id": p.user_id, "org_id": p.org_id, "email": p.email, "full_name": p.full_name, "role": p.role}


@router.post("/auth/register", status_code=201)
def register(body: RegisterIn, request: Request, svc: Services = Depends(services_dep)) -> dict:
    svc.limiter_auth.check(f"auth:{client_ip(request)}")
    with session_scope() as s:
        user = auth.register(s, email=body.email, password=body.password, full_name=body.full_name,
                             org_name=body.organization, settings=svc.settings, ip=client_ip(request))
        return user_out(user)


@router.post("/auth/login")
def login(body: LoginIn, request: Request, svc: Services = Depends(services_dep)) -> dict:
    svc.limiter_auth.check(f"auth:{client_ip(request)}")
    with session_scope() as s:
        token, principal = auth.login(s, email=body.email, password=body.password, settings=svc.settings,
                                      ip=client_ip(request), user_agent=request.headers.get("user-agent"))
    return {"access_token": token, "token_type": "bearer", "user": _principal_out(principal)}


@router.post("/auth/logout", status_code=204)
def logout(p: Principal = Depends(principal_dep)) -> None:
    with session_scope() as s:
        auth.logout(s, p)


@router.get("/auth/me")
def me(p: Principal = Depends(principal_dep)) -> dict:
    return _principal_out(p)


@router.post("/auth/change-password", status_code=204)
def change_password(body: PasswordIn, p: Principal = Depends(principal_dep)) -> None:
    with session_scope() as s:
        auth.change_password(s, p, body.old_password, body.new_password)


@router.get("/users")
def list_users(p: Principal = Depends(principal_dep)) -> list[dict]:
    with session_scope() as s:
        return [user_out(u) for u in auth.list_users(s, p)]


@router.post("/users", status_code=201)
def create_user(body: UserCreateIn, p: Principal = Depends(principal_dep)) -> dict:
    with session_scope() as s:
        return user_out(auth.create_user(s, p, email=body.email, password=body.password,
                                         full_name=body.full_name, role=body.role))


@router.patch("/users/{user_id}")
def update_user(user_id: str, body: UserUpdateIn, p: Principal = Depends(principal_dep)) -> dict:
    with session_scope() as s:
        return user_out(auth.update_user(s, p, user_id, role=body.role, is_active=body.is_active))
