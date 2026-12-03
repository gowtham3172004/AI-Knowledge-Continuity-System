# Testing & evaluation

```bash
pytest                       # everything offline: unit + integration + UI-workflow (≈2–4 min)
pytest tests/unit            # fast
pytest -m e2e                # UI workflows (NiceGUI user simulation)
RUN_LIVE_TESTS=1 pytest -m live    # tests that need real keys / servers (below)
```

## What is covered (322 tests + 5 that need keys/servers)

| Area | Where | Notes |
|---|---|---|
| LLM gateway: Groq key rotation / cool-downs / invalid keys / 429 / 5xx / timeouts / streaming, Gemini, Ollama, fallback, usage hook, secret-free errors | `unit/test_llm_gateway.py` | HTTP mocked with `httpx.MockTransport` |
| SQL validation (≈50 destructive/exfiltrating statements, dialects, comments, literals) | `unit/test_sqlsafe.py` | |
| CSV/XLSX: typing, multi-sheet, Polars path, profiling, quality, anomalies, DuckDB results compared to pandas, timeouts, file-access blocking, query builder escaping, export formula-injection | `unit/test_analytics.py` | |
| Security primitives: argon2, JWT tamper/expiry/`alg:none`, RBAC matrix, encryption, upload validation, injection patterns, log redaction, rate limiter | `unit/test_security.py` | |
| Knowledge extraction on the sample documents, gap rules, citations, reranker | `unit/test_knowledge.py` | |
| Ingestion → retrieval → QA, versioning, deletion, duplicates, gaps, streaming, follow-ups, LLM outage | `integration/test_pipeline.py` | real embedded Qdrant (in-memory), hash embedder |
| **All REST endpoints**: auth on every route (auto-discovered from OpenAPI), RBAC, validation, uploads, SSE, rate limits, tenant isolation across ~20 paths, contributions, error format, migrations vs ORM | `integration/test_api.py` | |
| External DBs: schema discovery, allow-lists, destructive SQL, DB-level read-only, timeouts, NL→SQL repair, credential encryption, SSRF, tenant isolation | `integration/test_connections.py` | SQLite for real; PostgreSQL/MySQL tests are `live` |
| Storage backends, vector isolation, worker recovery, embeddings | `integration/test_infrastructure.py` | |
| **Turn analyzer** (LLM-driven): exactly what the model is shown (history, summary, state, KB description), schema validation, repair retry, degradation on outage / no LLM, every structural guard | `unit/test_understanding.py` | |
| **Conversation behaviour** through the real pipeline with a scripted fake model: your "okay" transcript, history reaching the analyzer and generator, follow-up resolution, topic/goal tracking, elaborate, clarify-then-answer (never twice in a row), rework without searching, sources, KB questions answered from facts, dispute → feedback gap, dead ends with verified topics, gap policy (never for degraded turns), partial evidence, multi-part retrieval, rolling summary persisted and reused, suggestions grounded + LLM-chosen + verified answerable, feedback API, SSE status events | `integration/test_conversation_flow.py` | fake model per prompt type (`tests/llm_fake.py`) |
| Conversation evaluator mechanics (scores a competent analyzer 100 %, a naive one low) | `integration/test_conversation_eval.py` | |
| Deployment readiness: DB default inside `DATA_DIR`, key/secret validation, production config warnings, migration 0002 over populated data (and downgrade), lost-vector-index detection + re-index | `integration/test_deployment.py` | |
| RAG evaluation (below) | `integration/test_rag_evaluation.py` | |
| Front-end workflows: register/login, redirects, upload, duplicate/invalid upload errors, assistant answer + citations + gap banner + LLM outage, **"okay" is small talk (no answer generation, no gap)**, clickable suggestion chips, empty-knowledge-base welcome, thumbs-down → gap dashboard, knowledge/decisions/gaps pages, contribution, data analysis (NL), database NL query, system/settings | `e2e/test_ui_workflows.py` | NiceGUI user simulation: real pages + services, no browser |

Additionally verified manually (not automated): the server started with `uvicorn`, real `BAAI/bge-small-en-v1.5` embeddings, a headless Edge session
logging in, chatting with streaming and capturing the screenshots (`scripts/take_screenshots.py`).

## Running the suite against real infrastructure

By default everything is offline (SQLite file per test, in-memory Qdrant, deterministic `hash` embedder, mocked LLM HTTP). Point it at real services with environment variables:

| Variable | Effect |
|---|---|
| `TEST_DATABASE_URL=postgresql://user:pass@host/db` | Whole suite (incl. UI tests) runs on that **disposable** database. The schema is built once by **Alembic migrations**; each test starts from truncated tables. |
| `TEST_QDRANT_URL=http://localhost:6333` | Every test gets its own throw-away collection on a real Qdrant server (exercises the remote/cloud client path). |
| `RUN_LIVE_TESTS=1` | Enables tests marked `live`: |
| &nbsp;&nbsp;`TEST_POSTGRES_URL` | `test_live_postgres_*` — the external-database connector against real PostgreSQL (schema discovery, read-only enforcement, timeout, privilege warning) |
| &nbsp;&nbsp;`TEST_MYSQL_URL` | `test_live_mysql_read_only` |
| &nbsp;&nbsp;LLM keys in env (`LLM_PROVIDER`, `GROQ_API_KEYS`/`GROQ_MODEL`, …) | `test_live_providers_smoke`, `test_live_model_meets_the_conversation_quality_bar` |

What has actually been run: all of the above on SQLite, and on a **real PostgreSQL 16** (322 passed, plus the 2 live PostgreSQL tests), in a clean virtualenv built from `requirements-dev.txt`.
**Not run here:** real Qdrant server, MySQL, real LLM providers (the GitHub Actions workflow `.github/workflows/ci.yml` runs SQLite + PostgreSQL + a Qdrant server, and builds/starts the Docker image).

## RAG evaluation

Dataset: `examples/eval/rag_eval.json` — 14 answerable questions over `examples/documents` with verbatim gold evidence phrases (verified to exist in the
documents by a test) and 4 unanswerable questions. Metrics (`app/evaluation/metrics.py`, definitions in the module docstring): hit@k, MRR, nDCG@k, context
precision@k, context recall, lexical faithfulness (optional LLM-judge faithfulness), citation precision/recall, keyword recall, abstention accuracy.

```bash
python scripts/evaluate_rag.py --embedding fastembed          # retrieval, real embeddings (downloads the model)
python scripts/evaluate_rag.py --answers --judge --out report.md    # end to end with your configured LLM + LLM judge
```

Measured on the 14 answerable questions, k = 5:

| | hit@5 | MRR | nDCG@5 | context recall | context precision@5 |
|---|---|---|---|---|---|
| `fastembed` BAAI/bge-small-en-v1.5 (hybrid) | **0.929** | 0.744 | 0.823 | 0.893 | 0.200 |
| deterministic `hash` embedder (CI) | 0.857 | 0.675 | 0.753 | 0.857 | 0.186 |

Context precision is low by construction: each question has one or two gold passages, so ≤ 2 of 5 retrieved chunks can be relevant.
The CI gates (`hit ≥ 0.85`, `MRR ≥ 0.6`, `recall ≥ 0.85`) use the hash embedder so they are deterministic; the metrics are also shown to separate a faithful model from a hallucinating
one (stubs in the test) and the end-to-end abstention accuracy on unanswerable questions is ≥ 0.9. **These numbers are on a small, easy sample set** — treat them as regression guards, not as a benchmark of your own corpus.
Faithfulness here is a *lexical* proxy unless you pass `--judge`; the LLM judge itself is an LLM and can be wrong.
The `keyword_recall` gate (≥ 0.3) exercises a deliberately crude extractive stub and only guards against pipeline regressions.


## Conversation evaluation (measure your real model)

The conversation tests above prove the *system* handles model output correctly; they cannot tell you how well a particular LLM understands turns.
`examples/eval/conversations.json` holds scripted dialogues over the example documents (including the "okay" transcript) with the acceptable act, whether a
search should run, whether a gap may be recorded, whether the answer must cite, and what a follow-up's standalone query must mention.

```bash
python scripts/evaluate_conversation.py --out conv_report.md     # needs LLM_PROVIDER + keys; exit code 1 below 85 % act accuracy
```
It reports act accuracy, routing accuracy (search exactly when expected), gap-policy accuracy (never for small talk), follow-up resolution and citation rate, and lists every failed turn.
Run it whenever you change the model, the prompts, or a provider.
