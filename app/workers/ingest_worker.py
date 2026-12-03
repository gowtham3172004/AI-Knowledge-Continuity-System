"""In-process background ingestion queue. Recovers unfinished work after a restart."""
from __future__ import annotations

import asyncio

from sqlalchemy import select

from app.core.logging import get_logger
from app.database import session_scope
from app.ingestion.pipeline import IngestionService
from app.models import Document
from app.services.container import Services

log = get_logger(__name__)


class IngestWorker:
    def __init__(self, services: Services, concurrency: int = 1) -> None:
        self.svc = services
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.concurrency = concurrency
        self._tasks: list[asyncio.Task] = []
        self.ingestion = IngestionService(services)
        self.active: set[str] = set()

    async def start(self) -> None:
        for _ in range(self.concurrency):
            self._tasks.append(asyncio.create_task(self._run(), name="ingest-worker"))
        with session_scope() as s:  # recover documents interrupted by a restart/crash
            pending = list(s.scalars(select(Document.id).where(Document.status.in_(["queued", "processing"]))))
        for doc_id in pending:
            self.queue.put_nowait(doc_id)
        if pending:
            log.info("requeued %d unfinished document(s)", len(pending))

    def submit(self, document_id: str) -> None:
        self.queue.put_nowait(document_id)

    async def _run(self) -> None:
        while True:
            doc_id = await self.queue.get()
            self.active.add(doc_id)
            try:
                await self.ingestion.process(doc_id)  # never raises; failures are stored on the document
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - belt and braces: keep the worker alive
                log.exception("worker error on %s", doc_id)
            finally:
                self.active.discard(doc_id)
                self.queue.task_done()

    async def join(self) -> None:
        await self.queue.join()

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def status(self) -> dict:
        return {"queued": self.queue.qsize(), "active": len(self.active), "workers": len(self._tasks)}
