# REST API

Base path `/api/v1`. Interactive OpenAPI docs: `/api/v1/docs`. JSON in/out; errors are always
`{"error": {"code": "...", "message": "...", "details": {...}}}` (unexpected errors return a generic message — no internals).
Authenticate with `Authorization: Bearer <token>` from `POST /auth/login`. Tokens are revocable (logout, password change, deactivation).

| Group | Endpoints |
|---|---|
| **Health** (public) | `GET /health` liveness · `GET /ready` readiness (DB + vector store; 503 when not ready) |
| **Auth** | `POST /auth/register` · `POST /auth/login` · `POST /auth/logout` · `GET /auth/me` · `POST /auth/change-password` |
| **Users** (owner/admin) | `GET/POST /users` · `PATCH /users/{id}` (role, active) |
| **Documents** | `POST /documents` (multipart `file`, optional `department`; 202 + background indexing) · `GET /documents` (`search,status,knowledge_type,include_history`) · `GET /documents/stats` · `GET /documents/{id}` · `/{id}/preview` · `/{id}/download` · `DELETE /documents/{id}` · `POST /documents/{id}/reprocess` |
| **Query** | `GET /assistant/starters` · `GET /messages/{id}/suggestions` (next questions, computed after the answer) · `POST /messages/{id}/feedback` · `POST /query` · `POST /query/stream` (SSE: `status` — what the assistant is doing, `token`, `final`, `error` events) · `GET /conversations` · `GET/DELETE /conversations/{id}` · `GET /conversations/{id}/export` (Markdown) · `GET /sources/{chunk_id}` (passage in context) |
| **Knowledge** | `GET /dashboard` · `GET /knowledge/tacit` · `POST /knowledge/tacit/{id}/verify` · `GET/POST /knowledge/decisions` · `GET /knowledge/graph` · `/knowledge/connections` · `/knowledge/freshness` · `POST /knowledge/contradictions` · `GET /knowledge/report` |
| **Gaps** | `GET /gaps` · `GET /gaps/stats` · `POST /gaps/refresh` · `POST /gaps/{id}/status` |
| **Contributions** | `POST/GET /contributions` · `POST /contributions/{id}/review` |
| **Datasets** | `POST /datasets/upload` · `GET /datasets` · `/datasets/{id}` · `/{id}/preview` · `/{id}/quality` · `DELETE` · `POST /datasets/query` (SQL) · `POST /datasets/ask` (NL) · `POST /datasets/export` (csv/xlsx) · `GET /datasets/history` |
| **Connections** | `GET/POST /connections` · `POST /connections/sqlite` · `POST /connections/{id}/test` · `/schema` · `/query` · `/ask` · `/history` · `DELETE` |
| **System** (admin) | `GET /system/status` (readiness, providers, **index health, config warnings**) · `POST /system/reindex` (owner) · `GET /system/audit` |

Example:

```bash
TOKEN=$(curl -s localhost:8080/api/v1/auth/login -H 'content-type: application/json' \
        -d '{"email":"demo@example-org.io","password":"DemoPassw0rd!x"}' | jq -r .access_token)
curl -s localhost:8080/api/v1/query -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
     -d '{"question":"Why did we choose Redis instead of RabbitMQ?"}' | jq '{answer, citations: [.citations[].document_name], evidence}'
```

`POST /query` response: `act` (what the model decided the turn was: question, elaborate, rework, smalltalk, …), `topic`, `answer` (with `[S#]` markers), `citations[]` (`label, document_name, chunk_id, page, section, snippet, scores`), `evidence`
(retrieved chunks, term coverage, dense similarity, citation coverage/support, thresholds), `knowledge_gap {detected, reason}`, `warnings[]`, `llm`
(provider/model/tokens), `trace[]` (per-stage timings).

Limits: global per-IP rate limit, stricter on `/auth/*`, per-user limit on LLM-backed endpoints (`/query*`, `*/ask`, `/knowledge/contradictions`) → `429` +
`Retry-After`. Request bodies larger than the upload limit are rejected with `413`.
