"""Load the example documents and datasets into a demo organization (for local demos / screenshots).

    python scripts/seed_demo.py --email demo@example-org.io --password 'DemoPassw0rd!x'

Runs against whatever DATABASE_URL / QDRANT_URL / EMBEDDING_PROVIDER the environment configures, so the server can
be started afterwards and the data is there. Re-running is safe (duplicates are skipped).
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", default="demo@example-org.io")
    ap.add_argument("--password", default="DemoPassw0rd!x")
    ap.add_argument("--org", default="Demo Organization")
    args = ap.parse_args()

    from app.config import get_settings
    from app.core.errors import Conflict
    from app.database import init_engine, session_scope
    from app.database.migrate import upgrade_to_head
    from app.ingestion.pipeline import IngestionService
    from app.services import auth
    from app.services.container import build_services, set_services
    from app.services.datasets import DatasetService

    settings = get_settings()
    upgrade_to_head(settings)
    init_engine(settings)
    svc = build_services(settings)
    set_services(svc)
    try:
        with session_scope() as s:
            auth.register(s, email=args.email, password=args.password, full_name="Demo User", org_name=args.org,
                          settings=settings)
    except Conflict:
        pass
    with session_scope() as s:
        _, principal = auth.login(s, email=args.email, password=args.password, settings=settings)
    ing = IngestionService(svc)
    for f in sorted((ROOT / "examples" / "documents").iterdir()):
        try:
            with session_scope() as s:
                doc_id = ing.register_upload(s, principal, f.name, f.read_bytes()).id
        except Conflict:
            print("skip (already uploaded):", f.name)
            continue
        await ing.process(doc_id)
        print("indexed:", f.name)
    for f in sorted((ROOT / "examples" / "datasets").iterdir()):
        try:
            sets = DatasetService(svc).upload(principal, f.name, f.read_bytes())
            print("dataset:", ", ".join(d.name for d in sets))
        except Exception as e:  # noqa: BLE001
            print("dataset skipped:", f.name, type(e).__name__)
    print(f"\nDone. Sign in as {args.email} / {args.password}")


if __name__ == "__main__":
    asyncio.run(main())
