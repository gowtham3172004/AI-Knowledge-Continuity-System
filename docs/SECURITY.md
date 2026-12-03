# Security

## Authentication & sessions
* Passwords: argon2id; policy ≥ 10 chars, not trivial, mixed character classes; transparent rehash; constant-time-ish login (dummy hash for unknown users, identical error text).
* Lock-out: 5 failed sign-ins → 15 minutes. Auth endpoints are additionally rate-limited per IP.
* Sessions: HS256 JWT **plus** a server-side `user_sessions` row (jti). Logout, password change and deactivation revoke sessions immediately. Role and organization are read from the database on every request, never trusted from the token body.
* Authorization: RBAC (`owner > admin > member > viewer`, matrix in `app/security/rbac.py`) enforced in the service layer, so UI and API cannot diverge.

## Tenant isolation
`org_id` on every tenant table and in every query; Qdrant filter on every search/delete; storage keys prefixed with the org and traversal-checked; foreign ids (documents,
chunks, conversations, datasets, connections, gaps, contributions) from another organization return *404*, and appending to someone else's conversation is refused. Covered by
`test_complete_tenant_isolation` and related tests. V1's leaks (global gaps table, unauthenticated batch endpoint, conversation hijack) no longer exist.

## Uploads
Extension allow-list, size limit enforced while reading, magic-byte checks (PDF/ZIP/OLE), binary-in-text detection, filename sanitisation (any path/separator trick), random storage names,
SHA-256 de-duplication, encrypted PDFs refused. Downloads are `application/octet-stream` + `nosniff`. Exports neutralise spreadsheet formula injection (`=`, `+`, `-`, `@` prefixes).

## Prompt injection & tool safety
Retrieved/uploaded text is **untrusted data**: control/bidi characters stripped, our delimiter tags neutralised inside content, content wrapped in `<document>` tags that the
system prompt declares non-executable, heuristic detection (`override_instructions`, `role_hijack`, `prompt_exfiltration`, `delimiter_spoof`, …) recorded on the document and surfaced
as a warning. These are defence-in-depth: the hard guarantee is architectural — **the LLM has no tools**. The only thing it can propose is SQL, which is validated and executed
read-only by deterministic code. Citations are verified against the context; unknown ones are stripped.

## SQL safety (datasets and external databases)
1. **AST validation (sqlglot)**: exactly one `SELECT`/`UNION`/CTE; every DML/DDL/command/`INTO`/lock/`PRAGMA`/`COPY`/`ATTACH`/`SET` rejected; function deny-list (file read, sleep, dblink, `load_extension`, …); table functions rejected; every table must be in the discovered allow-list (blocks `information_schema`, `pg_catalog`, `sqlite_master`, other schemas); forced `LIMIT`.
2. **Read-only connection**: PostgreSQL `default_transaction_read_only` + `SET TRANSACTION READ ONLY`; MySQL `SET SESSION TRANSACTION READ ONLY`; SQLite `mode=ro` + `PRAGMA query_only`; DuckDB with external access disabled and configuration locked. Tested by bypassing the validator and attempting writes.
3. **Limits**: statement timeouts / interrupt, row cap, query length cap.
Plus: credentials Fernet-encrypted at rest, never returned by any API, never put in prompts, redacted in logs and audit; SSRF guard (metadata ranges always blocked, private ranges optionally); SQLite connections only to uploaded files; every query recorded in history (rejected ones too).

## Operational
* Secrets only from the environment; production refuses to start without `SECRET_KEY`. API keys appear nowhere in responses/logs (regex redaction filter + hash-derived key ids).
* Security headers (`nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy`, `no-store` on API), CORS off unless `CORS_ORIGINS` is set, generic 500 responses.
* Audit log (`/system/audit`, Settings → Audit): sign-in/out/failures, uploads, deletes, role changes, connection changes, queries, gap actions.
* Health/readiness endpoints for orchestrators.

## Known limitations (be aware)
* Rate limiting is in-process: with several instances put a shared limiter/WAF in front.
* No MFA, e-mail verification or password-reset flow yet (administrators can create users; users can change their password).
* The NiceGUI UI does not send a Content-Security-Policy (Quasar/Vue need inline scripts); the API does not rely on cookies.
* Heuristic injection detection can be evaded; rely on the architecture, not on detection.
* Dependency CVE scanning is not wired into CI.
