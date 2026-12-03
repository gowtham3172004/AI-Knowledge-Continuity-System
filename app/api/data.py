"""Datasets (CSV/Excel) and external database connections."""
from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Depends, File, Form, Response, UploadFile
from pydantic import BaseModel, Field

from app.api.documents import read_limited
from app.api.deps import llm_limited, principal_dep, services_dep
from app.analytics.charts import suggest_spec
from app.schemas.out import dataset_out, frame_out, history_out, iso
from app.services.auth import Principal
from app.services.connections import ConnectionService
from app.services.container import Services
from app.services.datasets import DatasetService

router = APIRouter(tags=["data"])


class SqlIn(BaseModel):
    dataset_ids: list[str] = Field(min_length=1, max_length=10)
    sql: str = Field(min_length=1, max_length=8000)


class AskDataIn(BaseModel):
    dataset_ids: list[str] = Field(min_length=1, max_length=10)
    question: str = Field(min_length=1, max_length=2000)


class ExportIn(SqlIn):
    format: str = Field(default="csv", pattern="^(csv|xlsx)$")


class ConnectionIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    dialect: str
    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    database: str = ""
    username: str | None = None
    password: str | None = Field(default=None, max_length=500)
    allowed_schemas: list[str] = []
    allowed_tables: list[str] = []


class ConnSqlIn(BaseModel):
    sql: str = Field(min_length=1, max_length=8000)


class ConnAskIn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


def _result_out(res, nl=None) -> dict:
    out = {"sql": res.sql, "truncated": res.truncated, "duration_ms": res.duration_ms, "tables": res.tables,
           "chart": (nl.chart if nl and nl.chart else suggest_spec(res.df)), **frame_out(res.df)}
    if nl:
        out.update({"explanation": nl.explanation, "attempts": nl.attempts, "repair_errors": nl.errors})
    return out


# ------------------------------------------------------------------------------ datasets
@router.post("/datasets/upload", status_code=201)
async def upload_dataset(file: UploadFile = File(...), p: Principal = Depends(principal_dep),
                         svc: Services = Depends(services_dep)) -> list[dict]:
    data = await read_limited(file, svc.settings.max_upload_bytes)
    import asyncio
    sets = await asyncio.to_thread(DatasetService(svc).upload, p, file.filename or "data.csv", data)
    return [dataset_out(d) for d in sets]


@router.get("/datasets")
def list_datasets(p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> list[dict]:
    return [dataset_out(d) for d in DatasetService(svc).list(p)]


@router.get("/datasets/history")
def dataset_history(p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> list[dict]:
    return [history_out(h) for h in DatasetService(svc).history(p)]


@router.get("/datasets/{dataset_id}")
def get_dataset(dataset_id: str, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    return dataset_out(DatasetService(svc).get(p, dataset_id), full=True)


@router.get("/datasets/{dataset_id}/preview")
def preview_dataset(dataset_id: str, rows: int = 50, p: Principal = Depends(principal_dep),
                    svc: Services = Depends(services_dep)) -> dict:
    return frame_out(DatasetService(svc).preview(p, dataset_id, min(max(rows, 1), 500)))


@router.get("/datasets/{dataset_id}/quality")
def dataset_quality(dataset_id: str, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    return DatasetService(svc).quality(p, dataset_id)


@router.delete("/datasets/{dataset_id}", status_code=204)
def delete_dataset(dataset_id: str, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> None:
    DatasetService(svc).delete(p, dataset_id)


@router.post("/datasets/query")
def dataset_sql(body: SqlIn, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    return _result_out(DatasetService(svc).run_sql(p, body.dataset_ids, body.sql))


@router.post("/datasets/ask")
async def dataset_ask(body: AskDataIn, p: Principal = Depends(llm_limited), svc: Services = Depends(services_dep)) -> dict:
    nl, res = await DatasetService(svc).ask(p, body.dataset_ids, body.question)
    return _result_out(res, nl)


@router.post("/datasets/export")
def dataset_export(body: ExportIn, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> Response:
    ds = DatasetService(svc)
    res = ds.run_sql(p, body.dataset_ids, body.sql)
    if body.format == "xlsx":
        return Response(ds.export_xlsx(res.df), media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            headers={"Content-Disposition": 'attachment; filename="result.xlsx"'})
    return Response(ds.export_csv(res.df), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="result.csv"'})


# --------------------------------------------------------------------------- connections
@router.get("/connections")
def list_connections(p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> list[dict]:
    return [{**asdict(c), "last_tested_at": iso(c.last_tested_at)} for c in ConnectionService(svc).list(p)]


@router.post("/connections", status_code=201)
def create_connection(body: ConnectionIn, p: Principal = Depends(principal_dep),
                      svc: Services = Depends(services_dep)) -> dict:
    c = ConnectionService(svc).create(p, **body.model_dump())
    return {**asdict(c), "last_tested_at": iso(c.last_tested_at)}


@router.post("/connections/sqlite", status_code=201)
async def upload_sqlite(name: str = Form(...), file: UploadFile = File(...), p: Principal = Depends(principal_dep),
                        svc: Services = Depends(services_dep)) -> dict:
    data = await read_limited(file, svc.settings.max_upload_bytes)
    c = ConnectionService(svc).upload_sqlite(p, name=name, filename=file.filename or "db.sqlite", data=data)
    return {**asdict(c), "last_tested_at": iso(c.last_tested_at)}


@router.post("/connections/{conn_id}/test")
def test_connection(conn_id: str, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> dict:
    return ConnectionService(svc).test(p, conn_id)


@router.get("/connections/{conn_id}/schema")
def connection_schema(conn_id: str, refresh: bool = False, p: Principal = Depends(principal_dep),
                      svc: Services = Depends(services_dep)) -> list[dict]:
    return [{"schema": t.schema, "name": t.name, "columns": t.columns, "foreign_keys": t.foreign_keys}
            for t in ConnectionService(svc).schema(p, conn_id, refresh=refresh)]


@router.post("/connections/{conn_id}/query")
def connection_sql(conn_id: str, body: ConnSqlIn, p: Principal = Depends(principal_dep),
                   svc: Services = Depends(services_dep)) -> dict:
    return _result_out(ConnectionService(svc).run_sql(p, conn_id, body.sql))


@router.post("/connections/{conn_id}/ask")
async def connection_ask(conn_id: str, body: ConnAskIn, p: Principal = Depends(llm_limited),
                         svc: Services = Depends(services_dep)) -> dict:
    nl, res = await ConnectionService(svc).ask(p, conn_id, body.question)
    return _result_out(res, nl)


@router.get("/connections/{conn_id}/history")
def connection_history(conn_id: str, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> list[dict]:
    return [history_out(h) for h in ConnectionService(svc).history(p, conn_id)]


@router.delete("/connections/{conn_id}", status_code=204)
def delete_connection(conn_id: str, p: Principal = Depends(principal_dep), svc: Services = Depends(services_dep)) -> None:
    ConnectionService(svc).delete(p, conn_id)
