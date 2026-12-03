"""LLM gateway: provider selection, retries, key rotation (inside providers), fallback, tracking."""

from __future__ import annotations

import asyncio
import contextvars
import json
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

import httpx

from app.config import Settings, get_settings
from app.core.errors import InvalidModelOutput, LLMError, LLMNotConfigured
from app.core.logging import get_logger
from app.llm.providers import GeminiProvider, GroqProvider, OllamaProvider, Provider
from app.llm.types import LLMRequest, LLMResponse, Message, StreamChunk

log = get_logger(__name__)

UsageHook = Callable[[dict], None]

# Per-request provider preference (e.g. an organization's chosen provider); see services/llm_prefs.py
preferred_provider: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "preferred_provider", default=None)


@dataclass
class ProviderStats:
    calls: int = 0
    errors: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_latency_ms: float = 0.0
    last_error: str | None = None
    last_success_at: float | None = None
    recent_latencies: deque = field(default_factory=lambda: deque(maxlen=200))

    def as_dict(self) -> dict:
        ok = self.calls - self.errors
        return {
            "calls": self.calls,
            "errors": self.errors,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "avg_latency_ms": round(self.total_latency_ms / ok, 1) if ok > 0 else None,
            "last_error": self.last_error,
        }


class LLMGateway:
    """Single entry point for all text generation.

    * ``provider`` order = primary + configured fallbacks (unconfigured providers are skipped).
    * Retryable failures (timeouts, 5xx, connection errors) are retried with exponential backoff.
    * Rate-limit/auth failures are handled inside the provider by rotating API keys.
    * Every call updates usage/latency statistics; ``usage_hook`` can persist them.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        usage_hook: UsageHook | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._client = client or httpx.AsyncClient()
        self._owns_client = client is None
        self._sleep = sleep
        self.usage_hook = usage_hook
        self.stats: dict[str, ProviderStats] = {}
        s = self.settings
        self.providers: dict[str, Provider] = {
            "groq": GroqProvider(self._client, keys=s.groq_keys, model=s.GROQ_MODEL,
                                 base_url=s.GROQ_BASE_URL, timeout=s.LLM_TIMEOUT_SECONDS,
                                 cooldown_seconds=s.KEY_COOLDOWN_SECONDS),
            "gemini": GeminiProvider(self._client, api_key=s.GEMINI_API_KEY.get_secret_value(),
                                     model=s.GEMINI_MODEL, base_url=s.GEMINI_BASE_URL,
                                     timeout=s.LLM_TIMEOUT_SECONDS),
            "ollama": OllamaProvider(self._client, base_url=s.OLLAMA_BASE_URL, model=s.OLLAMA_MODEL,
                                     timeout=s.LLM_TIMEOUT_SECONDS),
        }
        for name in self.providers:
            self.stats[name] = ProviderStats()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # ------------------------------------------------------------------ provider selection
    def provider_order(self, preferred: str | None = None) -> list[str]:
        primary = (preferred or preferred_provider.get() or self.settings.LLM_PROVIDER).lower()
        order = [primary] + [p for p in self.settings.fallback_providers if p != primary]
        return [p for p in order if p in self.providers and self.providers[p].is_configured()]

    def is_configured(self) -> bool:
        return bool(self.provider_order())

    # ------------------------------------------------------------------------ generation
    async def complete(
        self,
        messages: list[Message],
        *,
        provider: str | None = None,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
        timeout: float | None = None,
    ) -> LLMResponse:
        order = self.provider_order(provider)
        if not order:
            raise LLMNotConfigured(
                "No LLM provider is configured. Set LLM_PROVIDER and the matching "
                "API key/model variables (see docs/LLM_PROVIDERS.md).",
            )
        req = LLMRequest(
            messages=messages, model=model,
            temperature=self.settings.LLM_TEMPERATURE if temperature is None else temperature,
            max_tokens=max_tokens or self.settings.LLM_MAX_TOKENS,
            json_mode=json_mode, timeout=timeout,
        )
        errors: list[str] = []
        for idx, name in enumerate(order):
            try:
                resp = await self._call_with_retries(self.providers[name], req)
            except LLMError as e:
                errors.append(f"{name}: {e.message}")
                log.warning("LLM provider %s failed: %s", name, e.message)
                continue
            resp.fallback_used = idx > 0
            return resp
        raise LLMError("All LLM providers failed: " + " | ".join(errors),
                       details={"errors": errors}, retryable=False)

    async def _call_with_retries(self, p: Provider, req: LLMRequest) -> LLMResponse:
        stats = self.stats[p.name]
        max_retries = self.settings.LLM_MAX_RETRIES
        attempt = 0
        while True:
            stats.calls += 1
            try:
                resp = await p.complete(req)
            except LLMError as e:
                stats.errors += 1
                stats.last_error = e.message[:200]
                self._emit({"provider": p.name, "model": req.model or p.default_model,
                            "ok": False, "error": e.message[:200]})
                retriable = e.retryable and not e.auth_failed
                if not retriable or attempt >= max_retries:
                    raise
                delay = e.retry_after if (e.retry_after and e.retry_after <= 10) else min(2 ** attempt * 0.5, 8)
                attempt += 1
                await self._sleep(delay)
                continue
            resp.attempts += attempt
            stats.prompt_tokens += resp.usage.prompt_tokens
            stats.completion_tokens += resp.usage.completion_tokens
            stats.total_latency_ms += resp.latency_ms
            stats.recent_latencies.append(resp.latency_ms)
            stats.last_success_at = time.time()
            self._emit({"provider": resp.provider, "model": resp.model, "ok": True,
                        "prompt_tokens": resp.usage.prompt_tokens,
                        "completion_tokens": resp.usage.completion_tokens,
                        "latency_ms": resp.latency_ms, "key_id": resp.key_id})
            return resp

    async def stream(
        self, messages: list[Message], *, provider: str | None = None, model: str | None = None,
        temperature: float | None = None, max_tokens: int | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """Stream tokens. Falls back to the next provider only if nothing was emitted yet."""
        order = self.provider_order(provider)
        if not order:
            raise LLMNotConfigured("No LLM provider is configured.")
        req = LLMRequest(
            messages=messages, model=model,
            temperature=self.settings.LLM_TEMPERATURE if temperature is None else temperature,
            max_tokens=max_tokens or self.settings.LLM_MAX_TOKENS,
        )
        errors: list[str] = []
        for name in order:
            p = self.providers[name]
            emitted = False
            started = time.perf_counter()
            stats = self.stats[name]
            stats.calls += 1
            try:
                async for chunk in p.stream(req):
                    emitted = emitted or bool(chunk.text)
                    if chunk.done and chunk.usage:
                        stats.prompt_tokens += chunk.usage.prompt_tokens
                        stats.completion_tokens += chunk.usage.completion_tokens
                    yield chunk
                latency = (time.perf_counter() - started) * 1000
                stats.total_latency_ms += latency
                self._emit({"provider": name, "model": req.model or p.default_model, "ok": True,
                            "latency_ms": latency, "streamed": True})
                return
            except LLMError as e:
                stats.errors += 1
                stats.last_error = e.message[:200]
                errors.append(f"{name}: {e.message}")
                if emitted:
                    raise  # cannot splice a partial answer from another provider
        raise LLMError("All LLM providers failed: " + " | ".join(errors), details={"errors": errors})

    # ------------------------------------------------------------------ structured helpers
    async def complete_json(self, messages: list[Message], **kw) -> dict | list:
        """Ask for JSON and parse it tolerantly. Raises LLMError when no valid JSON comes back."""
        resp = await self.complete(messages, json_mode=True, **kw)
        return parse_json_loose(resp.content)

    # ----------------------------------------------------------------------------- health
    async def health(self) -> dict:
        out: dict = {}
        for name, p in self.providers.items():
            entry: dict = {
                "configured": p.is_configured(),
                "model": p.default_model or None,
                "stats": self.stats[name].as_dict(),
            }
            if name == "groq":
                entry["keys"] = p.key_snapshot()
            if name == "ollama" and p.is_configured():
                entry["reachable"] = await p.ping()  # type: ignore[attr-defined]
            out[name] = entry
        out["active_order"] = self.provider_order()
        return out

    def _emit(self, record: dict) -> None:
        if self.usage_hook:
            try:
                self.usage_hook(record)
            except Exception:  # noqa: BLE001
                log.exception("usage hook failed")


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def parse_json_loose(text: str) -> dict | list:
    """Parse JSON from an LLM reply, tolerating code fences and surrounding prose."""
    cleaned = _FENCE.sub("", text.strip())
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    for open_c, close_c in (("{", "}"), ("[", "]")):
        a, b = cleaned.find(open_c), cleaned.rfind(close_c)
        if a != -1 and b > a:
            try:
                return json.loads(cleaned[a : b + 1])
            except json.JSONDecodeError:
                continue
    raise InvalidModelOutput("Model did not return valid JSON", retryable=False)
