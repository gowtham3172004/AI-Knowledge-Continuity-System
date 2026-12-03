# AI Knowledge Continuity System (AI-KCS) — V2

An organizational-memory platform: upload documents, connect spreadsheets and SQL databases, and ask questions in plain
language. Answers cite their sources; tacit knowledge, decisions and knowledge gaps are extracted into structured,
traceable records — with extracted facts kept clearly apart from AI interpretation.

**100 % Python**: FastAPI backend + NiceGUI front-end, SQLAlchemy/Alembic, LangGraph RAG workflow, Qdrant vector search,
DuckDB analytics. (V1 — React + Streamlit + FAISS + Supabase SDK — is preserved at git tag `v1-legacy`.)

![Dashboard](docs/screenshots/02-dashboard.png)

| | |
|---|---|
| ![Assistant](docs/screenshots/03-assistant.png) | ![Data analysis](docs/screenshots/05-data.png) |
| ![Decisions](docs/screenshots/07-decisions.png) | ![Knowledge gaps](docs/screenshots/08-gaps.png) |

More: [landing](docs/screenshots/01-landing.png) · [documents](docs/screenshots/04-documents.png) ·
[knowledge](docs/screenshots/06-knowledge.png) · [analytics](docs/screenshots/09-analytics.png) ·
[LLM settings](docs/screenshots/10-settings-llm.png) · [system health](docs/screenshots/11-system.png).
*Screenshots were captured from a seeded demo instance whose "LLM" was `scripts/mock_llm_server.py`, an extractive
stub (it quotes retrieved passages; it is not a language model). Real answers depend on your configured provider.*

## What it does

| Area | Implementation (all verified by tests, see [docs/TESTING.md](docs/TESTING.md)) |
|---|---|
| **Conversational Q&A** | An LLM "turn analyzer" reads the real conversation history each turn and decides what you mean — a new question, a follow-up ("and what did we give up?"), "tell me more", "explain that simpler" (reworks the last answer from the same sources, no new search), "where did you get that?", small talk ("okay" never triggers a search or a bogus gap), a complaint, or a request that needs one clarifying question. Persistent memory: recent turns + a rolling summary + tracked topic and goal. Dead ends are guided, suggestions are verified answerable. Pipeline: LangGraph — understand → retrieve (dense + BM25, RRF, rerank) → evidence check (strong/partial/none, per sub-question) → streamed generation → citation verification. Unanswerable questions become knowledge gaps; 👍/👎 feedback feeds the gap dashboard. Measure it on your own model with `scripts/evaluate_conversation.py`. |
| **Tacit knowledge** | Deterministic extraction of lessons / pitfalls / best practices / troubleshooting with **verbatim evidence quotes**; optional LLM extraction whose quotes are verified against the source (`extracted` · `ai_supported` · `ai_interpretation` labels). |
| **Decision traceability** | ADR/RFC/meeting-note parser → structured records (context, problem, alternatives, decision, reasons, trade-offs, consequences, author, date). Missing fields are *reported*, never invented. |
| **Knowledge gaps** | Unanswered questions, outdated documents (document date beats upload date), missing decision context, unverified assumptions, placeholders (TBD/TODO), numeric cross-document conflicts, key-person dependencies, optional LLM contradiction judge with verified quotes. No made-up confidence scores. |
| **CSV / Excel** | Multi-sheet import, type inference, profiling, missing/duplicate/inconsistent-value detection, trend anomalies (robust z-score), DuckDB SQL, joins, query builder, NL→SQL, charts, CSV/XLSX export. **All numbers come from SQL, never from the LLM.** |
| **Databases** | PostgreSQL, MySQL, SQLite. Read-only at three layers (SQL AST validator → read-only session → row/time limits), table allow-lists, encrypted credentials never shown to the LLM, SSRF guard, query history. |
| **LLM gateway** | Groq (any number of keys, rotation, cool-downs, rate-limit awareness), Gemini, Ollama; retries, fallback chain, timeouts, usage/latency tracking, secret redaction. |
| **Security** | argon2id, revocable sessions, RBAC (owner/admin/member/viewer), organization isolation, upload validation, rate limiting, audit log, prompt-injection defences. |

## Quick start (local, no Docker)

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env        # set at least an LLM provider (see docs/LLM_PROVIDERS.md); SECRET_KEY auto-generates in dev
python scripts/seed_demo.py # optional: demo org with sample documents + datasets
python -m uvicorn app.main:get_app --factory --port 8080
# open http://localhost:8080   (API docs: /api/v1/docs)
```

With Docker: `cp .env.example .env && docker compose up --build` (PostgreSQL + Qdrant + app).
Without any LLM key the app still works: it shows the retrieved evidence instead of a generated answer.

## Documentation

[Architecture](docs/ARCHITECTURE.md) · [Original audit & migration plan](docs/ARCHITECTURE_AUDIT.md) ·
[Installation](docs/INSTALLATION.md) · [Configuration](docs/CONFIGURATION.md) · [LLM providers](docs/LLM_PROVIDERS.md) ·
[Database setup](docs/DATABASE.md) · [API](docs/API.md) · [Security](docs/SECURITY.md) · [Deployment](docs/DEPLOYMENT.md) ·
[Testing & evaluation](docs/TESTING.md) · [Limitations & roadmap](docs/LIMITATIONS.md)

## Project layout

```
app/  main.py · config/ · core/ · security/ · models/ · database/ · schemas/ · api/ (REST) · ui/ (NiceGUI)
      llm/ (gateway) · rag/ · retrieval/ · workflows/ (LangGraph) · ingestion/ · knowledge/ · analytics/
      integrations/ (SQL safety, DB connect) · services/ · workers/ · evaluation/
tests/ unit/ · integration/ · e2e/      migrations/ (Alembic)      scripts/      examples/ (documents, datasets, eval set)
```

## License

MIT
