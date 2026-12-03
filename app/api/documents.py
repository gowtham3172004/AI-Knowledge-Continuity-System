from __future__ import annotations


from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import select

from app.api.deps import principal_dep, services_dep
from app.core.errors import ValidationFailed
from app.database import session_scope
from app.ingestion.pipeline import IngestionService
from app.models import Document
from app.schemas.out import doc_out
from app.security.rbac import Perm
from app.services import audit
from app.services.auth import Principal
from app.services.container import Services
from app.services.documents import DocumentService

router = APIRouter(prefix="/documents", tags=["documents"])


async def read_limited(file: UploadFile, max_bytes: int) -> bytes:
    data = await file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValidationFailed(f"File is larger than the {max_bytes // (1024 * 1024)} MB limit.")
    return data


@router.post("", status_code=202)
async def upload(request: Request, file: UploadFile = File(...), department: str | None = Form(None),
                 p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    data = await read_limited(file, svc.settings.max_upload_bytes)
    ing = IngestionService(svc)
    with session_scope() as s:
        doc = ing.register_upload(s, p, file.filename or "upload", data, department=(department or None))
        out = doc_out(doc)
    worker = getattr(request.app.state, "worker", None)
    if worker is not None:
        worker.submit(out["id"])
    else:  # no background worker (e.g. scripts): process inline
        await ing.process(out["id"])
    return out


@router.get("")
def list_documents(search: str | None = None, status: str | None = None, knowledge_type: str | None = None,
                   include_history: bool = False, p: Principal = Depends(principal_dep),
                   svc: Services = Depends(services_dep)) -> list[dict]:
    return [doc_out(d) for d in DocumentService(svc).list(
        p, search=search, status=status, knowledge_type=knowledge_type, include_history=include_history)]


@router.get("/stats")
def stats(p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    return DocumentService(svc).stats(p)


@router.get("/{doc_id}")
def get_document(doc_id: str, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    ds = DocumentService(svc)
    d = ds.get(p, doc_id)
    return {**doc_out(d), "versions": [doc_out(v) for v in ds.versions(p, doc_id)]}


@router.get("/{doc_id}/preview")
def preview(doc_id: str, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    pv = DocumentService(svc).preview(p, doc_id)
    return {"document": doc_out(pv["document"]), "chunks": pv["chunks"], "knowledge_items": pv["knowledge_items"]}


@router.get("/{doc_id}/download")
def download(doc_id: str, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> Response:
    name, data = DocumentService(svc).download(p, doc_id)
    safe = name.replace('"', "")
    return Response(data, media_type="application/octet-stream", headers={
        "Content-Disposition": f'attachment; filename="{safe}"', "X-Content-Type-Options": "nosniff"})


@router.delete("/{doc_id}", status_code=204)
async def delete_document(doc_id: str, p: Principal = Depends(principal_dep),
                          svc: Services = Depends(services_dep)) -> None:
    await IngestionService(svc).delete_document(p, doc_id)


@router.post("/{doc_id}/reprocess", status_code=202)
async def reprocess(doc_id: str, request: Request, p: Principal = Depends(principal_dep),
                    svc: Services = Depends(services_dep)) -> dict:
    p.require(Perm.MANAGE_CONTENT)
    with session_scope() as s:
        d = s.scalar(select(Document).where(Document.id == doc_id, Document.org_id == p.org_id))
        if d is None:
            from app.core.errors import NotFound
            raise NotFound("Document not found.")
        d.status = "queued"
        audit.record(s, action="document.reprocess", org_id=p.org_id, user_id=p.user_id,
                     target_type="document", target_id=doc_id)
    worker = getattr(request.app.state, "worker", None)
    if worker:
        worker.submit(doc_id)
    else:
        await IngestionService(svc).process(doc_id)
    return {"id": doc_id, "status": "queued"}


