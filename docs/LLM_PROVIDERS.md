# LLM providers

The gateway (`app/llm/gateway.py`) is provider-independent. Embeddings are configured separately (`EMBEDDING_PROVIDER`) because not every chat provider offers them.

## Groq — multiple keys, rotation, failure handling

```env
LLM_PROVIDER=groq
GROQ_API_KEYS=gsk_key1,gsk_key2,gsk_key3      # add or remove keys freely; duplicates are ignored
GROQ_MODEL=<a model id available to your Groq account>
```

* **Selection**: round-robin, preferring the least-busy available key. Keys are identified in logs/UI only by a hash-derived id (`k_ab12cd34`).
* **Rate limits**: HTTP 429 parks that key for `Retry-After` (or `KEY_COOLDOWN_SECONDS`) and the *same request* immediately retries on the next key.
  `x-ratelimit-remaining-requests: 0` also parks a key until its reset time (rate-limit-aware selection).
* **Invalid keys**: HTTP 401/403 parks a key for an hour and flags it `INVALID` in System status.
* **Transient failures** (timeouts, 5xx, connection errors): retried with exponential back-off (`LLM_MAX_RETRIES`), then the next provider in
  `LLM_FALLBACK_PROVIDERS`.
* **All keys cooling**: the call fails fast with a clear error (or falls back); the UI keeps working and shows retrieved evidence.
* Streaming (SSE) uses the same rotation before the first token is emitted.

## Gemini

```env
GEMINI_API_KEY=...
GEMINI_MODEL=<model id>
```
Uses the REST API with the key in the `x-goog-api-key` header (never in the URL, so it cannot leak through access logs). JSON mode maps to `responseMimeType`.

## Ollama (local, no cloud key)

```env
LLM_PROVIDER=ollama
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=<a model you have pulled, e.g. via `ollama pull`>
```
Health shows reachability (`/api/tags`). For local embeddings too: `EMBEDDING_PROVIDER=ollama`, `EMBEDDING_OLLAMA_MODEL=<embedding model>`.

## Fallback and per-organization choice

`LLM_FALLBACK_PROVIDERS=gemini,ollama` — only configured providers are used. Owners/admins can pick a preferred provider per organization in
**Settings → LLM & embeddings**; the "Test" button sends a tiny prompt through a provider and reports latency.

## Observability

Per-provider calls, errors, tokens and latency (`/api/v1/system/status`, Settings, System page; persisted in `llm_usage`). Model IDs are never defaulted
in code: if `*_MODEL` is empty the provider is reported as not configured rather than guessing a possibly retired model.

## Tests

`tests/unit/test_llm_gateway.py` mocks the HTTP layer (rotation, cool-downs, 401/429/5xx/timeout handling, fallback, streaming, secret-free errors).
`test_live_providers_smoke` is the only real-API test: `RUN_LIVE_TESTS=1` with real keys in the environment.
