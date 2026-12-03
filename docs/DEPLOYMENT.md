# Deployment

> **Status honesty — what was and was not verified**
>
> | Verified (run in the development environment) | Not verified |
> |---|---|
> | App starts with `uvicorn` in production mode from an *empty working directory* with only `DATA_DIR` set; nothing is written outside `DATA_DIR` (database, uploads, embedded Qdrant, NiceGUI session storage); real browser sign-in works | Docker image build and `docker-compose` (no Docker available) |
> | Clean-room install: a fresh virtualenv from `requirements-dev.txt` → `pip check` clean → 322 tests pass | A real Render / Hugging Face / Neon / Qdrant Cloud deployment (no accounts) |
> | **Real PostgreSQL 16**: Alembic migrations (zero drift vs models), the whole suite incl. UI, live external-DB connector tests | Remote **Qdrant server** path (embedded/in-memory only) — CI covers it; locally `TEST_QDRANT_URL=http://localhost:6333 pytest tests` |
> | YAML validity of `render.yaml`, `docker-compose.yml`, `.github/workflows/ci.yml`; no secrets in git history or tree | MySQL; any real LLM provider call |
>
> `.github/workflows/ci.yml` closes most of those gaps on your first push: it runs the suite on SQLite **and** on PostgreSQL + a real Qdrant server, then builds the
> Docker image, starts it against PostgreSQL + Qdrant, checks `/api/v1/ready`, and asserts the container runs as non-root and cannot write outside its data directory.

## Pre-flight: things that bit (or would have bitten) real deployments
* **Writable paths.** In the image only `/data` is writable. `DATABASE_URL` defaults to SQLite *inside* `DATA_DIR`, and NiceGUI's per-browser session storage is pinned to
  `DATA_DIR/.nicegui` (`NICEGUI_STORAGE_PATH`). Both used to default to the application directory and would have failed as the non-root user. Mount a volume at `/data` if you keep SQLite/local files.
* **Startup report.** On boot (and on System → status) the app logs/lists deployment warnings: SQLite or embedded Qdrant in production, local file storage on an ephemeral disk, proxy headers not trusted, derived
  encryption key, open registration, no LLM configured, lexical (`hash`) embeddings. `SECRET_KEY` (≥ 32 chars in production) and `CREDENTIAL_ENCRYPTION_KEY` (valid Fernet key) are validated at startup, not at first use.
* **Index recovery.** Free Qdrant Cloud clusters are suspended after 1 week and deleted after 4 weeks of inactivity, and embedding-model changes invalidate vectors. The System page compares stored passages with vectors and
  offers **Re-index all documents** (also `POST /api/v1/system/reindex` and `python scripts/reindex.py`). Original files live in your storage backend, so nothing is lost.
* **Conversation cost.** Each chat turn makes one small extra LLM call (turn understanding); summaries and suggestions run in the background. With free Groq tiers configure several `GROQ_API_KEYS`.
* **Port 8080 is a default.** The image listens on `$PORT` (Render sets it); locally pick any free port (`--port`).

## Free-tier facts (checked November 2026 — they change, re-verify before relying on them)

| Service | Relevant free-tier facts | Source |
|---|---|---|
| **Render** web service | Spins down after 15 min without traffic (~1 min cold start); 750 free instance hours/month per workspace; **ephemeral filesystem, no persistent disk**; free Postgres **expires after 30 days** (14-day grace, then deleted). | [render.com/docs/free](https://render.com/docs/free) |
| **Neon** Postgres | Free plan: 100 CU-hours/project/month, 1 GB storage per project (third-party pages still quote 0.5 GB), compute suspends after 5 min idle. | [neon.com FAQ](https://neon.com/faqs/free-plan-limits-and-quotas) |
| **Qdrant Cloud** | Free cluster: 1 GB RAM, 0.5 vCPU, 4 GB disk (~1 M 768-dim vectors); suspended after 1 week of inactivity, deleted after 4 weeks if not reactivated. | [qdrant.tech/documentation/cloud](https://qdrant.tech/documentation/cloud/create-cluster/) |
| **Hugging Face Spaces** | CPU Basic: 2 vCPU / 16 GB RAM free; sleeps when unused (~48 h on free hardware); default disk is **not persistent**. | [HF Spaces docs](https://huggingface.co/docs/hub/spaces-overview) |
| Supabase | Usable as plain managed Postgres via `DATABASE_URL` (V2 does not use its SDK/auth). Check current pausing/limits on their pricing page. | — |

**Consequences for the design**
* Never rely on the web host's disk → `STORAGE_BACKEND=database` stores uploads/Parquet snapshots in Postgres.
* Do **not** use Render's free Postgres for anything you want to keep (30-day expiry) → use Neon (or Supabase) for the app database.
* Vectors are rebuildable from SQL chunks, so a lost/expired Qdrant free cluster costs a re-index, not data.
* 512 MB RAM hosts: the ONNX bge-small model plus the app is tight. If Render's instance OOMs, set `EMBEDDING_PROVIDER=gemini` (API embeddings, no local model) or use Hugging Face Spaces (16 GB).
* Cold starts: first request after idle waits ~1 min; background ingestion resumes (unfinished documents are re-queued on boot).

## Recommended free stack: Render + Neon + Qdrant Cloud

1. **Neon**: create a project → copy the connection string (`postgresql://…?sslmode=require`).
2. **Qdrant Cloud**: create a free cluster → copy the URL (`https://….cloud.qdrant.io:6333`) and API key.
3. **Render**: *New → Blueprint* from this repo (`render.yaml`). Set the `sync: false` variables: `DATABASE_URL`, `QDRANT_URL`, `QDRANT_API_KEY`, `GROQ_API_KEYS`, `GROQ_MODEL` (or Gemini).
   `SECRET_KEY` is generated by Render — keep it, rotating it signs everyone out. Add `CREDENTIAL_ENCRYPTION_KEY` (Fernet key) so stored DB-connection passwords survive a `SECRET_KEY` change.
4. Deploy. Health check: `/api/v1/health`; readiness: `/api/v1/ready`. Migrations run automatically on boot.
5. Open the URL, register the first workspace (you become owner), then set `ALLOW_REGISTRATION=false` if the instance is private.
6. Keep-alive is deliberately not included (it would fight the platform's free-tier policy).

## Hugging Face Spaces (alternative)
Docker Space: copy the `Dockerfile`, set `PORT=7860` and `app_port: 7860` in the Space README front-matter, add the same variables as *Secrets*. Same Neon/Qdrant Cloud services; the Space disk is not persistent.

## Docker / VM (any host)
`docker compose up -d --build` runs app + PostgreSQL + Qdrant with named volumes (`pgdata`, `qdrant`). Put a TLS-terminating proxy (Caddy/nginx) in front, set `TRUST_PROXY_HEADERS=true`.
Single-instance only (in-process rate limiter, embedded-Qdrant lock if you do not set `QDRANT_URL`).

## Operations
* **Health:** `GET /api/v1/health` (liveness), `GET /api/v1/ready` (database + vector store). The Docker `HEALTHCHECK` uses health.
* **Upgrades:** migrations run at startup (`AUTO_MIGRATE=true`); take a `pg_dump` first ([DATABASE.md](DATABASE.md)). Migration `0002` adds conversation-memory columns with safe defaults for existing rows and is reversible.
* **After changing `EMBEDDING_PROVIDER`/`EMBEDDING_MODEL`:** a new vector collection is created automatically (name includes model+dimension); run *Re-index all documents*.
* **Logs** are redacted (API keys, bearer tokens, URL passwords); set `LOG_LEVEL`.
* **Scaling out** needs a shared rate limiter in front, `QDRANT_URL`, PostgreSQL and `STORAGE_BACKEND=database` (or a shared volume); the ingestion queue is in-process per instance.

## Production checklist
- [ ] `APP_ENV=production`, strong `SECRET_KEY`, `CREDENTIAL_ENCRYPTION_KEY` set and stored in a secret manager
- [ ] PostgreSQL (not SQLite), backups scheduled ([DATABASE.md](DATABASE.md)), `STORAGE_BACKEND=database` or a persistent volume
- [ ] `ALLOW_PRIVATE_DB_HOSTS=false` unless users legitimately connect to internal databases
- [ ] `ALLOW_REGISTRATION=false` for private instances; TLS in front; `TRUST_PROXY_HEADERS=true` only behind a proxy you control
- [ ] System page shows **no warnings** and index health *in sync*; CI is green
- [ ] An LLM provider configured and *tested* (Settings → LLM → Test); `EVIDENCE_MIN_*` validated with `scripts/evaluate_rag.py` if you change embedding models
- [ ] Monitor `/api/v1/ready`; review System page for failed ingestion and key health
