# AI-KCS — Architecture Audit & V2 Migration Plan

Status of this document: **Phase 1 deliverable.** Findings come from reading the code
(not README claims). The legacy Python dependency set (LangChain 0.2, FAISS, Gemini SDK,
Streamlit, Supabase SDK) was **not installed** in the audit environment, so legacy tests were
not executed; conclusions below are from static reading and are marked *(static)*.

## 1. Inventory of the V1 system

| Area | V1 implementation |
|---|---|
| Backend | FastAPI (`backend/`), routes for query, ingest, documents, dashboard, conversations, health |
| Frontend | React/TypeScript CRA app (`frontend/`) + a second, legacy Streamlit UI (`ui/app.py`) |
| RAG | LangChain `RAGChain` (`rag/`), Gemini only, FAISS (legacy) + local-mode Qdrant (per-user filter) |
| Embeddings | `sentence-transformers/all-MiniLM-L6-v2` hard-wired, dim 384 hard-coded |
| Knowledge features | Regex/keyword classifier, ADR regex parser, heuristic gap detector (`knowledge/`) |
| Persistence | Supabase (REST SDK, service-role key); an unused SQLite module; committed `app.db` |
| Auth | Supabase JWT verified remotely on every request |
| Deployment | 10+ overlapping, partly contradictory markdown guides; Render/Railway/Vercel configs |
| Tests | 6 files; 2 are print-only scripts, one calls Gemini at import time |

## 2. What works / partial / broken

**Works (reusable):**
- Per-user filtered Qdrant search and payload-flattening pattern (`vector_store/qdrant_store.py`).
- Regex vocabularies in `knowledge_classifier.py`, `decision_parser.py`, `gap_detector.py` (need word boundaries).
- `PromptManager` templates, `ConversationMemoryManager`, `ValidationService` injection regexes.
- Upload → classify → chunk → index → status flow in `documents.py` (the real ingestion path).

**Partially implemented:**
- Knowledge-gap detection: works, but confidence is a hand-weighted formula; `CRITICAL` is never emitted.
- Decision traceability: parsing exists; `decision_trace` is never populated in API responses
  (metadata key mismatch: `author`/`date`/`score` vs `decision_author`/`decision_date`) *(static)*.
- Conversation history: real CRUD, but memory is keyed by client-chosen session id.
- `/knowledge/health`: real counts, hard-coded penalty formula; stale-doc check raises and is swallowed.

**Broken:**
- `IngestService` calls methods that do not exist (`load_directory`, `load_file`, `split_documents`) → admin ingest endpoint is dead.
- `documents.py` calls `classifier.classify(content, name)` against signature `classify(filename, filepath, content)`;
  production classification is accidental.
- FAISS path treats L2 distance as similarity → gap confidence meaningless on CLI/Streamlit/batch.
- `/query/batch` unauthenticated and un-scoped.
- Conversation upsert lets a user overwrite another user's conversation `user_id` (hijack).
- `/knowledge/onboarding` is mostly fabricated (topics, status, hours).
- Evaluation metrics return constants (0.7/0.9/0.3/0.8/0.5).

**Redundant / dead:** `rag/custom_llm.py` (hard-coded LAN IP), `backend/db_sqlite_backup.py`,
`rebuild_vector_store.py`, FAISS backups (8 committed index dirs), `app.db`, `backend/uploads/*` (committed user data),
duplicated `get_app_state`, ~10 redundant deployment markdown files, Streamlit UI.

## 3. Architectural problems

1. **Two parallel stacks** (root-level packages + `backend/`) that import each other (`backend.services` → `ingestion.*`).
2. **No application-owned data layer.** All state lives in Supabase through a service-role key that bypasses RLS,
   so every tenant check is hand-written per query — and several were missed.
3. **No tenant/organization concept**; only `user_id`. No roles.
4. **Single-provider LLM**, no retries, key rotation, fallback or usage tracking.
5. **Embedding dimension hard-coded**; provider fallback would corrupt the collection.
6. **Embedded Qdrant (file lock)** — one process only, cannot be shared; lost on ephemeral disks.
7. **Uploads on local disk** inside the repo; ephemeral on every free PaaS.
8. **Confidence numbers are invented** in ≥6 places (violates the "no invented scores" requirement).
9. **No rate limiting** despite docs; `DEBUG` defaults true; default admin key is a literal string; CORS `*`.
10. Errors are swallowed in many places (`except Exception: pass/print`).

## 4. Multi-tenant leaks found (all must be closed by V2)

`knowledge_gaps` has no owner column and is readable/resolvable by everyone · dashboard stats are global ·
`/query/batch` · FAISS fallback when `user_id is None` · memory keyed by client session id ·
global `logs/knowledge_gaps.jsonl` · conversation upsert hijack · `/documents/stats` and `/health` expose global counts.

## 5. Decisions (trade-offs)

| Decision | Choice | Why / trade-off |
|---|---|---|
| Frontend | **NiceGUI** mounted on the same FastAPI app | One process, one deploy, Python only (required). Trade-off: server-side UI state; fits free single-instance hosting. |
| App DB | **SQLAlchemy 2 + Alembic**; SQLite local, PostgreSQL prod (Neon/Supabase Postgres) | Removes dependence on Supabase SDK + service-role bypass; tenant filter enforced in one repository layer. |
| Auth | **Own auth**: argon2id hashes, signed session JWT (HS256), org + role (owner/admin/member/viewer) | Supabase Auth dropped from the runtime path; Supabase remains usable purely as hosted Postgres. Trade-off: we own password reset/MFA (documented as limitation). |
| LLM gateway | **Custom httpx gateway** (Groq, Gemini, Ollama) rather than LiteLLM | Spec allows "an equivalent abstraction". LiteLLM adds a very large dependency tree (RAM on 512 MB free tiers) and hides key-rotation/cooldown decisions we must test. REST APIs are small; fully mockable with `httpx.MockTransport`. |
| Vector DB | **Qdrant**: server/cloud URL in prod, embedded local path in dev, `:memory:` in tests | Same client API in all modes. Collection dim derived from the embedding provider, not hard-coded. |
| Embeddings | Separate provider abstraction: `fastembed` (default, ONNX, no torch), `ollama`, `gemini`, deterministic `hash` (tests/offline) | Groq has no embeddings; must not be coupled to the LLM choice. |
| Retrieval | Dense (Qdrant) + BM25 (rank-bm25 over tenant-scoped chunks) fused with RRF, metadata filters, MMR-free lightweight reranker (cross-signal: fused rank + term-coverage), optional LLM rerank | Honest and testable; no model download needed for the reranker. |
| Workflow | **LangGraph** state graph for the RAG pipeline | Required; each pipeline stage is a node, easily traced. |
| Structured data | DuckDB for analytical SQL over uploaded tables; Pandas/Polars/OpenPyXL for ingestion/profiling | Deterministic execution; LLM only *plans* a validated query spec/SQL, never computes. |
| External DBs | SQLAlchemy engines; read-only enforcement at 3 layers (sqlglot AST validation, read-only transaction/session, row limit + timeout) | Credentials encrypted at rest (Fernet), never passed to the LLM. |
| Confidence | Report **measured evidence signals** (retrieval scores, #supporting chunks, citation coverage, judge result when available) — no synthetic composite "confidence %" | Requirement: no invented confidence. |

## 6. Target layout

```
app/
  main.py            FastAPI factory + NiceGUI mount + lifespan
  config/            pydantic-settings (env only)
  core/              logging (secret redaction), errors, rate limiting, deps
  security/          passwords, tokens, RBAC, crypto, upload validation, prompt-injection guard
  models/            SQLAlchemy ORM
  database/          engine/session, repositories (tenant-scoped), alembic env
  schemas/           Pydantic API schemas
  api/               routers (auth, documents, query, data, connections, knowledge, system)
  llm/               gateway, providers (groq/gemini/ollama), key pool, usage tracking
  rag/               embeddings, vector store, chunking, retrieval (hybrid/rerank), LangGraph workflow
  ingestion/         loaders, dedup, versioned ingest pipeline
  knowledge/         classifier, tacit extraction, decisions, gaps, contradictions, entities
  analytics/         tabular profiling, DuckDB engine, NL→spec, charts, export
  integrations/      external SQL connections, SQL validator, NL→SQL
  services/          orchestration layer used by API and UI
  workers/           background ingestion queue
  evaluation/        retrieval/faithfulness/citation metrics + datasets
  ui/                NiceGUI pages and components
tests/{unit,integration,e2e}  migrations/  scripts/  docs/
```

## 7. Migration plan

1. **Phase 2** – Create `app/`; config, DB models, auth; NiceGUI shell with all page routes. React frontend removed after parity.
2. **Phase 3** – LLM gateway + tests with mocked HTTP.
3. **Phase 4** – Embeddings, Qdrant, ingestion, hybrid retrieval, LangGraph pipeline, knowledge features.
4. **Phase 5** – Tabular analytics (DuckDB) and external DB connections.
5. **Phase 6** – RBAC, rate limiting, audit log, upload validation, encryption.
6. **Phase 7** – UI completion, charts, dashboards.
7. **Phase 8** – Test suite + RAG evaluation harness.
8. **Phase 9** – Docker, compose, render.yaml, docs; delete legacy code (kept in git history) and redundant guides.

Legacy-to-V2 mapping: `knowledge/*` regex vocabularies → `app/knowledge/*` (fixed with word boundaries);
`rag/prompt.py` templates → `app/rag/prompts.py`; `qdrant_store` filter pattern → `app/rag/vectorstore.py`;
`ValidationService` regexes → `app/security/injection.py`; React feature set → NiceGUI pages.

## 8. Risks

- **NiceGUI + FastAPI + 512 MB free tier:** mitigated by no torch, ONNX embeddings, lazy model load.
- **Free-tier persistence** (Render free has an ephemeral disk and 15-min spin-down; Render's free Postgres expires):
  use Neon/Supabase Postgres, Qdrant Cloud free cluster, and object storage or DB-stored blobs (see DEPLOYMENT.md).
  These limits change; they must be re-verified before deploying.
- **LLM-generated SQL** is the largest security surface: validated by AST allow-list, read-only session, limits; documented in SECURITY.md.
- **Scope:** features listed as "knowledge graph where justified" are implemented as a relational entity/relationship table, not a graph database.
- **Real provider tests** need API keys; they are marked `@pytest.mark.live` and skipped by default.
