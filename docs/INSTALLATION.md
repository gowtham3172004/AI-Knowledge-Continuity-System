# Installation

Requirements: Python 3.11+ (developed and tested on 3.12), ~1 GB free RAM, internet access on first run (downloads the ~130 MB embedding model unless you
use `EMBEDDING_PROVIDER=ollama|gemini`).

## Local (SQLite + embedded Qdrant)

```bash
python -m venv .venv
.venv\Scripts\activate            # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt   # exact tested versions: requirements.lock.txt
copy .env.example .env            # Linux/macOS: cp
```

Edit `.env`: choose an LLM provider ([LLM_PROVIDERS.md](LLM_PROVIDERS.md)). Then:

```bash
python scripts/seed_demo.py                       # optional demo data (documents + spreadsheets)
python -m uvicorn app.main:get_app --factory --port 8080
```

Open <http://localhost:8080>. The first start applies the database migrations automatically (`AUTO_MIGRATE=true`) and creates `data_store/`.
Sign in with the seeded demo user (`demo@example-org.io` / `DemoPassw0rd!x`) or register a new workspace.

Embedded Qdrant allows **one process** per data directory. Use `QDRANT_URL` (Docker/Qdrant Cloud) for several workers.

## Docker Compose (PostgreSQL + Qdrant + app)

```bash
cp .env.example .env              # set SECRET_KEY and an LLM provider
docker compose up --build         # http://localhost:8080
docker compose --profile ollama up --build    # adds a local Ollama server (then: docker compose exec ollama ollama pull <model>)
```

> The Docker image and compose file are provided but were **not built or run** in the environment this project was developed in (no Docker
> available there). Treat the first `docker compose up --build` as the verification step and report any issue.

## Development

```bash
pip install -r requirements-dev.txt
pytest                      # ~3 minutes: unit + integration + UI workflow tests, all offline
# against real services: TEST_DATABASE_URL=postgresql://… TEST_QDRANT_URL=http://localhost:6333 pytest   (see docs/TESTING.md)
ruff check app tests scripts
python scripts/evaluate_rag.py --embedding fastembed     # retrieval quality on the sample set
python scripts/evaluate_conversation.py                  # how well YOUR LLM drives the conversation (needs keys)
python scripts/reindex.py                                # rebuild vectors after a model change / lost Qdrant data
```

## Upgrading

Migrations run on startup; to run them explicitly: `python scripts/migrate.py`. Back up the database first (see [DATABASE.md](DATABASE.md)).
