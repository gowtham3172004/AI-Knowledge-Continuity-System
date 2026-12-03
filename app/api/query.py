from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.api.deps import llm_limited, principal_dep, services_dep
from app.core.errors import AppError
from app.retrieval.hybrid import RetrievalFilters
from app.services.auth import Principal
from app.services.container import Services
from app.services.knowledge import KnowledgeService
from app.services.qa import Answer, QAService

router = APIRouter(tags=["query"])


class QueryIn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = None
    top_k: int | None = Field(default=None, ge=1, le=20)
    knowledge_types: list[str] | None = None
    document_ids: list[str] | None = None
    department: str | None = None
    since: datetime | None = None


def _filters(b: QueryIn) -> RetrievalFilters:
    since = b.since.astimezone(timezone.utc) if b.since and b.since.tzinfo else (
        b.since.replace(tzinfo=timezone.utc) if b.since else None)
    return RetrievalFilters(knowledge_types=b.knowledge_types, document_ids=b.document_ids,
                            department=b.department, since=since)


def answer_out(a: Answer) -> dict:
    return {"conversation_id": a.conversation_id, "message_id": a.message_id, "answer": a.answer,
            "query_class": a.query_class, "standalone_query": a.standalone_query, "citations": a.citations,
            "evidence": a.signals, "knowledge_gap": {"detected": a.gap_detected, "reason": a.gap_reason},
            "warnings": a.warnings, "llm": a.llm, "trace": a.trace, "latency_ms": a.latency_ms,
            "act": a.act, "evidence_level": a.evidence_level, "suggestions": a.suggestions, "topic": a.topic,
            "degraded": a.degraded}


class FeedbackIn(BaseModel):
    rating: str = Field(pattern="^(up|down)$")
    comment: str = Field(default="", max_length=1000)


@router.get("/assistant/starters")
def starters(p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    """Conversation starters and a summary of what the knowledge base contains (both derived from real records)."""
    return QAService.of(svc).starters(p)


@router.get("/messages/{message_id}/suggestions")
async def message_suggestions(message_id: str, p: Principal = Depends(llm_limited),
                              svc: Services = Depends(services_dep)) -> dict:
    """Next questions worth asking after an answer (verified answerable, chosen by the LLM for this user's goal).
    Computed after the answer is shown, so it never delays the answer itself."""
    return {"suggestions": await QAService.of(svc).suggest(p, message_id)}


@router.post("/messages/{message_id}/feedback", status_code=204)
def message_feedback(message_id: str, body: FeedbackIn, p: Principal = Depends(principal_dep),
                     svc: Services = Depends(services_dep)) -> None:
    QAService.of(svc).feedback(p, message_id, body.rating, body.comment)


@router.post("/query")
async def query(body: QueryIn, p: Principal = Depends(llm_limited), svc: Services = Depends(services_dep)) -> dict:
    a = await QAService.of(svc).ask(p, body.question, conversation_id=body.conversation_id,
                                 filters=_filters(body), top_k=body.top_k)
    return answer_out(a)


@router.post("/query/stream")
async def query_stream(body: QueryIn, p: Principal = Depends(llm_limited),
                       svc: Services = Depends(services_dep)) -> StreamingResponse:
    """Server-sent events: ``status`` (what the assistant is doing), ``token`` while writing, then one ``final`` event."""
    q: asyncio.Queue = asyncio.Queue()

    async def on_token(t: str) -> None:
        await q.put(("token", t))

    async def on_status(text: str) -> None:
        await q.put(("status", text))

    async def run() -> None:
        try:
            a = await QAService.of(svc).ask(p, body.question, conversation_id=body.conversation_id,
                                         filters=_filters(body), top_k=body.top_k, on_token=on_token,
                                            on_status=on_status)
            await q.put(("final", answer_out(a)))
        except AppError as e:
            await q.put(("error", {"code": e.code, "message": e.message}))
        except Exception:  # noqa: BLE001
            await q.put(("error", {"code": "internal_error", "message": "An unexpected error occurred."}))
        finally:
            await q.put(("end", None))

    task = asyncio.create_task(run())

    async def gen() -> AsyncIterator[str]:
        try:
            while True:
                kind, data = await q.get()
                if kind == "end":
                    break
                yield f"event: {kind}\ndata: {json.dumps(data, default=str)}\n\n"
        finally:
            task.cancel()

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@router.get("/conversations")
def conversations(p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> list[dict]:
    return [{**c, "updated_at": c["updated_at"].isoformat()} for c in QAService.of(svc).list_conversations(p)]


@router.get("/conversations/{conv_id}")
def conversation(conv_id: str, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> list[dict]:
    return [{**m, "created_at": m["created_at"].isoformat()} for m in QAService.of(svc).get_messages(p, conv_id)]


@router.delete("/conversations/{conv_id}", status_code=204)
def delete_conversation(conv_id: str, p: Principal = Depends(principal_dep),
                        svc: Services = Depends(services_dep)) -> None:
    QAService.of(svc).delete_conversation(p, conv_id)


@router.get("/conversations/{conv_id}/export", response_class=PlainTextResponse)
def export_conversation(conv_id: str, p: Principal = Depends(principal_dep),
                        svc: Services = Depends(services_dep)) -> str:
    return KnowledgeService(svc).conversation_markdown(p, conv_id)


@router.get("/sources/{chunk_id}")
def inspect_source(chunk_id: str, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    r = QAService.of(svc).inspect_chunk(p, chunk_id)
    r["document"]["uploaded_at"] = r["document"]["uploaded_at"].isoformat()
    return r
