from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from app.api.deps import llm_limited, principal_dep, services_dep
from app.schemas.out import gap_out, iso
from app.services.auth import Principal
from app.services.container import Services
from app.services.gaps import GapService
from app.services.knowledge import KnowledgeService

router = APIRouter(tags=["knowledge"])


class DecisionIn(BaseModel):
    title: str = Field(min_length=3, max_length=300)
    selected_solution: str = Field(min_length=1, max_length=5000)
    context: str = ""
    problem: str = ""
    alternatives: list[str] = []
    reasons: str = ""
    tradeoffs: list[str] = []
    consequences: str = ""
    author: str | None = None
    decided_on: datetime | None = None


class ContributionIn(BaseModel):
    title: str = Field(min_length=3, max_length=300)
    content: str = Field(min_length=30, max_length=20000)
    kind: str = "lesson"


class ReviewIn(BaseModel):
    approve: bool
    note: str = Field(default="", max_length=1000)


class GapStatusIn(BaseModel):
    status: str = Field(pattern="^(open|resolved|dismissed)$")


@router.get("/dashboard")
def dashboard(p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    return KnowledgeService(svc).dashboard(p)


@router.get("/knowledge/tacit")
def tacit(kind: str | None = None, origin: str | None = None, search: str | None = None,
          p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> list[dict]:
    return KnowledgeService(svc).list_tacit(p, kind=kind, origin=origin, search=search)


@router.post("/knowledge/tacit/{item_id}/verify", status_code=204)
def verify(item_id: str, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> None:
    KnowledgeService(svc).verify_item(p, item_id)


@router.get("/knowledge/decisions")
def decisions(search: str | None = None, p: Principal = Depends(principal_dep),
              svc: Services = Depends(services_dep)) -> list[dict]:
    return [{**d, "date": iso(d["date"])} for d in KnowledgeService(svc).list_decisions(p, search=search)]


@router.post("/knowledge/decisions", status_code=201)
def create_decision(body: DecisionIn, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    return {"id": KnowledgeService(svc).create_decision(p, **body.model_dump())}


@router.get("/knowledge/graph")
def graph(p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    return KnowledgeService(svc).entity_graph(p)


@router.get("/knowledge/connections")
def connections(p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> list[dict]:
    return KnowledgeService(svc).discover_connections(p)


@router.get("/knowledge/freshness")
def freshness(p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    return KnowledgeService(svc).freshness(p)


@router.post("/knowledge/contradictions")
async def contradictions(p: Principal = Depends(llm_limited), svc: Services = Depends(services_dep)) -> dict:
    return await KnowledgeService(svc).detect_contradictions(p)


@router.get("/knowledge/report", response_class=PlainTextResponse)
def report(p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> str:
    return KnowledgeService(svc).build_report(p)


# ---- gaps
@router.get("/gaps")
def gaps(status: str | None = "open", kind: str | None = None, p: Principal = Depends(principal_dep),
         svc: Services = Depends(services_dep)) -> list[dict]:
    return [gap_out(g) for g in GapService(svc).list(p, status=status or None, kind=kind)]


@router.get("/gaps/stats")
def gap_stats(p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    return GapService(svc).stats(p)


@router.post("/gaps/refresh")
async def refresh_gaps(p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    from app.security.rbac import Perm
    p.require(Perm.MANAGE_CONTENT)
    return await GapService(svc).refresh(p.org_id)


@router.post("/gaps/{gap_id}/status", status_code=204)
def set_gap_status(gap_id: str, body: GapStatusIn, p: Principal = Depends(principal_dep),
                   svc: Services = Depends(services_dep)) -> None:
    GapService(svc).set_status(p, gap_id, body.status)


# ---- contributions
@router.post("/contributions", status_code=201)
def submit(body: ContributionIn, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    return {"id": KnowledgeService(svc).submit_contribution(p, title=body.title, content=body.content, kind=body.kind)}


@router.get("/contributions")
def list_contributions(status: str | None = None, p: Principal = Depends(principal_dep),
                       svc: Services = Depends(services_dep)) -> list[dict]:
    return [{"id": c.id, "title": c.title, "kind": c.kind, "content": c.content, "status": c.status,
             "author_id": c.author_id, "review_note": c.review_note, "document_id": c.document_id,
             "created_at": iso(c.created_at), "reviewed_at": iso(c.reviewed_at)}
            for c in KnowledgeService(svc).list_contributions(p, status=status)]


@router.post("/contributions/{cid}/review", status_code=204)
async def review(cid: str, body: ReviewIn, p: Principal = Depends(principal_dep),
                 svc: Services = Depends(services_dep)) -> None:
    await KnowledgeService(svc).review_contribution(p, cid, approve=body.approve, note=body.note)
