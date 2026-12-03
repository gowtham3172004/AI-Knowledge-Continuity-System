# Architecture

## Overview

```mermaid
flowchart LR
  subgraph Client
    B[Browser]
    C[API client]
  end
  subgraph App["AI-KCS process (FastAPI + NiceGUI)"]
    UI[NiceGUI pages<br/>app/ui] --> SV
    API[REST /api/v1<br/>app/api] --> SV
    SV[Service layer<br/>app/services]
    SV --> WF[LangGraph RAG workflow<br/>app/workflows]
    SV --> ING[Ingestion pipeline<br/>+ background worker]
    SV --> ANA[Analytics: DuckDB, profiling]
    SV --> CON[DB connections<br/>+ SQL safety]
    WF --> RET[Hybrid retrieval<br/>dense + BM25 + rerank]
    WF --> GW[LLM gateway]
  end
  B --> UI
  C --> API
  SV --> PG[(PostgreSQL / SQLite<br/>metadata, chunks, audit)]
  ING --> ST[(File storage<br/>local or in-DB)]
  RET --> Q[(Qdrant<br/>vectors)]
  ING --> Q
  GW --> G1[Groq<br/>N keys]
  GW --> G2[Gemini]
  GW --> G3[Ollama]
  CON --> EXT[(External PostgreSQL / MySQL / SQLite<br/>read-only)]
```

* **One process, one deploy.** NiceGUI is mounted on the FastAPI app. UI pages call the same service layer as the REST API, so
  the tenant/permission checks exist in exactly one place (`Principal.require(...)` inside services).
* **Tenancy.** Every tenant-owned row has `org_id`; every query filters on it; Qdrant payloads carry `org_id` and every
  search/delete filters on it (the payload field cannot be overridden by callers). Storage keys are prefixed `org_id/`.
* **Persistence.** SQLAlchemy 2 + Alembic. SQLite for local development, PostgreSQL for production. Chunk text lives in SQL
  (source inspection, BM25, re-indexing); vectors live in Qdrant; files live in a pluggable storage (`local` or `database`).

## Conversation layer & question-answering workflow (`app/workflows/rag_graph.py`)

The assistant is a *conversation*, not a search box, and conversation is handled by the **LLM, not by patterns**: no keyword or
regular-expression matching interprets what the user means.

```mermaid
flowchart TD
  M[(Conversation memory<br/>recent turns · rolling summary · topic · user goal)] --> U
  U[understand — LLM turn analyzer<br/>act + standalone query + topic/goal] -->|smalltalk · about assistant/KB · dispute · show sources| D[converse<br/>LLM writes the reply from FACTS]
  U -->|ambiguous, not asked twice in a row| Q[clarify — one focused question]
  U -->|rework| T[transform<br/>rework previous answer from the same sources] --> V
  U -->|question · elaborate| R[retrieve<br/>dense + BM25 → RRF → rerank<br/>+ previous turn's passages for follow-ups]
  R --> A{assess evidence<br/>per sub-question: strong / partial / none}
  A -->|none| N[no_answer<br/>LLM-written guidance with verified topics<br/>records a knowledge gap]
  A -->|strong or partial| X[build_context<br/>dedupe · compression · untrusted wrapping] --> G[generate<br/>streamed · persona + history + summary + goal]
  G --> V[verify<br/>normalise citation styles · strip unknown · measure support]
```

**Turn analyzer** (`app/rag/understanding.py`). One structured-output call per turn receives the real conversation (last turns, the rolling
summary, the tracked topic and goal, whether the assistant just asked a clarifying question, which sources the last answer used) and a
description of what the knowledge base contains. It returns a schema-validated JSON: the *act* (question, elaborate, rework, show_sources,
smalltalk, about_assistant, about_knowledge_base, dispute, clarify), a self-contained `standalone_query` (pronouns and short replies like "yes" /
"the first one" resolved), optional `sub_queries` for multi-part questions, `query_type`, preferred `knowledge_types`, `topic` and `user_goal`.
Because a model can be wrong or unavailable, the output is treated as untrusted input: invalid output gets one repair retry; **guards** enforce
invariants (nothing to rework/cite → treat as a question; never two clarifying questions in a row; "small talk" that contains a knowledge
request is a question); and if the analyzer fails entirely the turn **degrades** to "answer as a question about the current topic" — and a degraded
turn never records a knowledge gap, because we cannot be sure it was a question.

**Memory** (`app/services/memory.py`, columns added by migration 0002). The last `MAX_HISTORY_TURNS` exchanges are passed verbatim. Older turns are
folded into a persisted rolling summary by a background task after the answer is sent (idempotent, compare-and-set on `summary_upto`); until it
catches up the older user questions are listed as a stop-gap. The tracked `topic`/`user_goal` shape later answers ("tailor to someone onboarding as a
backend engineer") and give conversations meaningful titles. Old `[S#]` markup is stripped from history so labels are never ambiguous.

**Replies are written by the model from facts.** Small talk, "what do you have?", "where did you get that?", complaints and dead ends are LLM-written
from supplied FACTS (knowledge-base inventory from the database, the previous answer's real sources, verified topics) with instructions never to answer
from its own knowledge. Deterministic text exists only as a fallback when the model is unavailable (`app/rag/replies.py`).

**Suggestions are grounded and chosen by the LLM.** Candidate next questions come from stored records (a "trade-offs" question exists only if the decision
record has trade-offs; lesson headings; entities) and each candidate is **verified by running it through retrieval**. After the answer is already
visible the LLM picks up to three that best serve the user's goal and skips what was already covered — it can only select from the verified pool.

**Feedback loop.** 👍/👎, or telling the assistant an answer is wrong, is stored on the message; a thumbs-down becomes an `answer_feedback` item on the
knowledge-gap dashboard.

**Cost:** one extra small LLM call per turn (the analyzer) plus background summary/suggestion calls; answers stream as before. Evidence signals shown to
the user are *measured* (retrieved chunks, term coverage, dense similarity, citation coverage/support) — there is no synthetic "confidence %".

## Retrieval

* **Contextual chunks.** The text embedded/indexed is `"<document title> > <section>\n<chunk>"`; stored text stays clean.
* **Dense**: Qdrant cosine search with metadata filters (`knowledge_type`, `document_ids`, `department`, date).
* **Sparse**: BM25 (rank-bm25) over the organization's *current, indexed* chunks with light stemming; cached per org and invalidated on ingest/delete.
* **Fusion**: reciprocal-rank fusion, then a transparent reranker (fused rank + IDF-weighted term coverage + phrase match),
  with an optional ×1.25 boost for chunks whose knowledge type matches the query intent.
* **Updates/deletes** touch only the affected document's chunks and vectors. Re-uploading a file with the same name creates version *n+1*;
  the previous version is superseded only after the new one is searchable. Identical content (SHA-256) is rejected as a duplicate.
* **Embeddings** are configured independently of the LLM (`fastembed` ONNX by default, or Ollama / Gemini). The Qdrant collection name embeds the
  model and dimension, so switching models can never corrupt an existing collection.

## Ingestion

`register_upload` (validate → dedupe → version → store) → background worker → `process`: load (PDF/DOCX/HTML/MD/TXT/JSON/YAML) →
classify → injection scan → chunk (section/page aware) → embed → persist chunks → upsert vectors → extract tacit items / decisions /
entities / relations (+ optional LLM extraction) → refresh gap detection. Failures are stored on the document, never lost; unfinished work is
re-queued after a restart.

## LLM gateway (`app/llm`)

Provider abstraction over plain HTTP (Groq OpenAI-compatible API, Gemini REST, Ollama REST) rather than LiteLLM: a small, fully mockable surface
with explicit key-rotation semantics and a much lighter dependency tree for 512 MB hosts. `KeyPool` rotates round-robin, parks keys on 429 (honouring
`Retry-After` / rate-limit headers) or 401 (long cool-down), and exposes only a hash-derived key id. `LLMGateway` adds retries with back-off, a fallback
provider chain, per-provider usage and latency statistics, JSON-mode helpers and per-organization provider preference.

## Structured data

* Uploads → pandas/Polars (large CSVs) → typed, SQL-safe columns → Parquet snapshot in storage → profile stored on the dataset row.
* Queries run in DuckDB with `enable_external_access=false` and a locked configuration, after AST validation, with a row cap and a timeout (interrupt).
* NL→SQL: the model sees only table/column names, types and a few categorical samples; it returns SQL + chart spec; the SQL is validated, executed
  deterministically, and repaired once on error. The exact SQL is always shown so results are reproducible.

## External databases

SQLAlchemy engines with `NullPool`, per-dialect read-only session flags, statement timeouts, table/schema allow-lists, schema discovery via the inspector,
and the same validator/executor/NL pipeline as datasets. See [SECURITY.md](SECURITY.md).

## Data model

`organizations, users, user_sessions, documents (versioned), chunks, knowledge_items, decisions, knowledge_gaps, entities, relationships, conversations,
messages, datasets, db_connections, query_history, contributions, audit_log, llm_usage, org_settings, file_blobs` — see `app/models/entities.py` and
`migrations/versions/0001_initial_schema.py`.
