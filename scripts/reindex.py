"""Re-process every document of every organization (re-chunk, re-embed, re-index).

    python scripts/reindex.py            # after changing EMBEDDING_PROVIDER/EMBEDDING_MODEL, or if Qdrant data was lost

Original files come from the configured storage backend; chunks/vectors/extracted knowledge are rebuilt from them.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def main() -> None:
    from sqlalchemy import select

    from app.config import get_settings
    from app.database import init_engine, session_scope
    from app.database.migrate import upgrade_to_head
    from app.ingestion.pipeline import IngestionService
    from app.models import Document
    from app.services.container import build_services, set_services

    settings = get_settings()
    upgrade_to_head(settings)
    init_engine(settings)
    svc = build_services(settings)
    set_services(svc)
    with session_scope() as s:
        ids = [(d.id, d.original_name) for d in s.scalars(select(Document).where(
            Document.is_current.is_(True), Document.status.in_(["indexed", "failed"])))]
    print(f"Re-indexing {len(ids)} document(s) with {svc.embedder.name} ...")
    ing = IngestionService(svc)
    failed = 0
    for doc_id, name in ids:
        await ing.process(doc_id)
        with session_scope() as s:
            status = s.get(Document, doc_id).status
        failed += status != "indexed"
        print(f"  {status:8s} {name}")
    print("Done." + (f" {failed} failed (see the System page)." if failed else ""))
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    asyncio.run(main())
