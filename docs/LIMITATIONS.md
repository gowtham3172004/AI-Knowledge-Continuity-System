# Limitations, trade-offs and roadmap

**Honest status of V2.0**

* **Not verified in the development environment:** the Docker image build and the docker-compose stack (no Docker available), a Render deployment, the **remote Qdrant server path** (only embedded/in-memory Qdrant was exercised; the CI workflow runs the suite against a real Qdrant server on first push, and `TEST_QDRANT_URL=http://localhost:6333 pytest` does it locally), MySQL (only SQLite and PostgreSQL were run), and **any real Groq/Gemini/Ollama call** — provider tests use mocked HTTP. Real-LLM answer quality and conversation-understanding accuracy are therefore unmeasured here; `scripts/evaluate_rag.py --answers --judge` and `scripts/evaluate_conversation.py` measure them with your keys.
* **Verified on real PostgreSQL 16** (embedded server): Alembic migrations build the schema with zero drift against the models, all 322 tests pass on it, and the external-database connector was exercised live (schema discovery, schema-qualified queries, read-only enforcement, server-side timeout, privilege warning).
* **Retrieval quality** was measured only on the small bundled sample set (hit@5 0.93 with bge-small). Scanned PDFs/OCR, tables inside PDFs, and non-English text are not handled specially.
* **Heuristic extractors**: tacit/decision/entity extraction is rule-based (verbatim, explainable, but recall-limited on free-form prose). The optional LLM extraction raises recall; its quotes are verified but statements remain AI wording. Entity "graph" is a relational table + Mermaid view, not a graph database.
* **Conflict detection** is a numeric heuristic across documents (+ optional LLM judge); it will miss semantic contradictions it is not asked to judge (only the 8 most similar pairs per run) and can false-positive on look-alike subjects.
* **Reranker** is a transparent lexical/rank reranker, not a cross-encoder; swap in a cross-encoder (e.g. via fastembed) if you need higher precision.
* **Conversation quality depends on the model.** Turn understanding is done by the configured LLM (not patterns), so a weak or tiny model will mis-classify turns more often; guards and a safe degraded mode limit the damage but cannot fix it. It costs one extra small LLM call per turn, and a Groq free-tier key budget is consumed faster (add more keys). English prompts/few-shot examples; other languages depend on the model. Memory is per conversation (rolling summary + topic/goal) — there is no semantic memory across conversations. Suggestions are only as good as the extracted records; they are verified with retrieval and chosen by the LLM from that verified pool.
* **Single-instance design**: in-process rate limiter and ingestion queue; embedded Qdrant is single-process (use Qdrant server/cloud to scale out).
* **Auth**: no MFA/e-mail verification/password reset/SSO; accounts are created by self-registration (new org) or by owners/admins.
* **UI**: server-side NiceGUI — each browser tab holds server state; large tables are paginated client-side (≤ 5000 rows rendered). No i18n.
* **Evidence thresholds** (`EVIDENCE_MIN_*`) are model-dependent and tuned for bge-small.
* **V1 data is not migrated** (V1 stored data in Supabase tables/FAISS). Re-upload documents; the V1 code is at tag `v1-legacy` if you need to export.
* The IDE sandbox blocked deleting one temp directory created while testing (`D:\tmp_aikcs_smoke`); remove it manually.

**Roadmap ideas**: SSO/MFA, shared rate limiter (Redis), cross-encoder reranking, OCR, scheduled re-scan jobs, Slack/Confluence/Drive connectors,
per-document ACLs, true graph store, evaluation CI with real LLM judge, additional SQL dialects (SQL Server, Oracle) via `DialectSpec`.
