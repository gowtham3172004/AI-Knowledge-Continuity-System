# Configuration reference

All configuration is environment variables (or `.env`). Nothing is hard-coded; secrets never appear in API responses, the UI or logs
(log lines pass through a redaction filter). Defaults below are from `app/config/settings.py`.

| Variable | Default | Purpose |
|---|---|---|
| `APP_ENV` | `development` | `production` makes `SECRET_KEY` mandatory. |
| `SECRET_KEY` | generated in dev | Signs session tokens and UI cookies; also derives the credential-encryption key if none is set. **Set a stable value in production.** |
| `CREDENTIAL_ENCRYPTION_KEY` | — | Fernet key (`Fernet.generate_key()`) for stored DB-connection passwords. |
| `ALLOW_REGISTRATION` | `true` | Self-service workspace creation. Set `false` for invitation-only deployments (owners add users). |
| `AUTO_MIGRATE` | `true` | Run Alembic on startup. |
| `ENABLE_UI` | `true` | Mount the NiceGUI front-end (`false` = API only). |
| `TRUST_PROXY_HEADERS` | `false` | Use `X-Forwarded-For` for rate limiting/audit IPs (set `true` behind a proxy). |
| `DATABASE_URL` | SQLite in `DATA_DIR` | `postgresql://…` or `sqlite:///…`. `postgres://` URLs are normalised. |
| `STORAGE_BACKEND` | `local` | `local` (files under `DATA_DIR/uploads`) or `database` (bytes in PostgreSQL; survives ephemeral disks). |
| `DATA_DIR` | `./data_store` | Local files, embedded Qdrant, SQLite database, SQLite cache, NiceGUI session storage (`NICEGUI_STORAGE_PATH`, default `DATA_DIR/.nicegui`). The only directory that must be writable. |
| `MAX_UPLOAD_MB` | `25` | Per-file limit (also enforced while reading the request). |
| `QDRANT_URL` / `QDRANT_API_KEY` | empty | Empty = embedded on-disk Qdrant. |
| `QDRANT_COLLECTION` | `aikcs_chunks` | Prefix; the model name + dimension are appended automatically. |
| `EMBEDDING_PROVIDER` | `fastembed` | `fastembed`, `ollama`, `gemini`, `hash` (lexical; tests/offline). |
| `EMBEDDING_MODEL` | `BAAI/bge-small-en-v1.5` | fastembed model. `EMBEDDING_OLLAMA_MODEL`, `EMBEDDING_GEMINI_MODEL` for the others. |
| `LLM_PROVIDER` | `groq` | Primary provider. `LLM_FALLBACK_PROVIDERS` is a comma list tried in order. |
| `LLM_TIMEOUT_SECONDS` / `LLM_MAX_RETRIES` / `LLM_TEMPERATURE` / `LLM_MAX_TOKENS` | 60 / 2 / 0.2 / 1024 | Generation policy. |
| `KEY_COOLDOWN_SECONDS` | `60` | Default park time for a rate-limited Groq key when the server gives none. |
| `GROQ_API_KEYS`, `GROQ_MODEL`, `GROQ_BASE_URL` | — | Comma-separated keys; model id is **required** (no stale default). |
| `GEMINI_API_KEY`, `GEMINI_MODEL`, `GEMINI_BASE_URL` | — | |
| `OLLAMA_BASE_URL`, `OLLAMA_MODEL` | `http://localhost:11434`, — | |
| `RETRIEVAL_TOP_K` / `RETRIEVAL_CANDIDATES` | 6 / 24 | Final context size / candidates per retriever. |
| `EVIDENCE_MIN_COVERAGE` / `EVIDENCE_MIN_DENSE` | 0.5 / 0.6 | A question is answerable if some chunk covers ≥ 50 % of the IDF-weighted query terms **or** has cosine ≥ 0.6. Calibrated for bge-small; re-tune for other models with `scripts/evaluate_rag.py`. |
| `EVIDENCE_PARTIAL_COVERAGE` | 0.25 | Between this (with ≥ 2 matching terms) and `EVIDENCE_MIN_COVERAGE` the assistant gives a careful *partial* answer instead of refusing. |
| `MAX_HISTORY_TURNS` | 10 | Conversation exchanges passed verbatim to the model; older turns are folded into a persisted rolling summary (written by the LLM in the background). |
| `STALE_DOCUMENT_DAYS` | `365` | Outdated-document threshold. |
| `CHUNK_SIZE` / `CHUNK_OVERLAP` | 900 / 150 | |
| `QUERY_MAX_ROWS` / `QUERY_TIMEOUT_SECONDS` | 1000 / 15 | Applied to dataset and external-DB queries. |
| `ALLOW_PRIVATE_DB_HOSTS` | `true` | `false` blocks connections to private/loopback/reserved addresses (do this on public deployments). Link-local/cloud-metadata ranges are always blocked. |
| `RATE_LIMIT_PER_MINUTE` / `AUTH_RATE_LIMIT_PER_MINUTE` / `LLM_RATE_LIMIT_PER_MINUTE` | 120 / 10 / 30 | Per IP / per IP / per user. In-process limiter (single instance). |

The organization-level LLM provider preference is the only setting stored in the database (Settings → LLM); it never contains secrets.
