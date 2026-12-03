"""Concrete LLM providers (Groq, Gemini, Ollama) over plain HTTP.

All three speak REST/JSON, which keeps the dependency footprint small and lets tests swap the
transport with ``httpx.MockTransport``. Providers never log request bodies or credentials.
"""

from __future__ import annotations

import json
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

import httpx

from app.core.errors import LLMError, LLMNotConfigured
from app.core.logging import redact
from app.llm.keypool import KeyPool, KeyState, NoKeyAvailable, parse_duration
from app.llm.types import LLMRequest, LLMResponse, Message, StreamChunk, Usage


def _classify_http_error(provider: str, resp: httpx.Response) -> LLMError:
    status = resp.status_code
    body = redact(resp.text[:300].replace("\n", " "))
    retry_after = parse_duration(resp.headers.get("retry-after"))
    msg = f"{provider} returned HTTP {status}: {body}"
    if status in (401, 403):
        return LLMError(msg, provider=provider, auth_failed=True)
    if status == 429:
        return LLMError(msg, provider=provider, retryable=True, rate_limited=True,
                        retry_after=retry_after)
    if status in (408, 409, 425) or status >= 500:
        return LLMError(msg, provider=provider, retryable=True, retry_after=retry_after)
    return LLMError(msg, provider=provider)


def _classify_exception(provider: str, exc: Exception) -> LLMError:
    if isinstance(exc, httpx.TimeoutException):
        return LLMError(f"{provider} request timed out", provider=provider, retryable=True)
    if isinstance(exc, httpx.TransportError):
        return LLMError(f"{provider} connection error: {type(exc).__name__}",
                        provider=provider, retryable=True)
    return LLMError(f"{provider} unexpected error: {type(exc).__name__}", provider=provider)


class Provider(ABC):
    name: str = ""

    def __init__(self, client: httpx.AsyncClient, *, default_model: str, timeout: float) -> None:
        self._client = client
        self.default_model = default_model
        self.timeout = timeout

    @abstractmethod
    def is_configured(self) -> bool: ...

    @abstractmethod
    async def complete(self, req: LLMRequest) -> LLMResponse: ...

    @abstractmethod
    def stream(self, req: LLMRequest) -> AsyncIterator[StreamChunk]: ...

    def key_snapshot(self) -> list[dict]:
        return []

    def _model(self, req: LLMRequest) -> str:
        model = req.model or self.default_model
        if not model:
            raise LLMNotConfigured(
                f"No model configured for provider '{self.name}'. "
                f"Set {self.name.upper()}_MODEL.",
                provider=self.name,
            )
        return model


# ------------------------------------------------------------------------------------ Groq
class GroqProvider(Provider):
    name = "groq"

    def __init__(self, client: httpx.AsyncClient, *, keys: list[str], model: str, base_url: str,
                 timeout: float, cooldown_seconds: float = 60.0, pool: KeyPool | None = None) -> None:
        super().__init__(client, default_model=model, timeout=timeout)
        self.base_url = base_url.rstrip("/")
        self.pool = pool or KeyPool(keys, cooldown_seconds=cooldown_seconds)

    def is_configured(self) -> bool:
        return len(self.pool) > 0 and bool(self.default_model)

    def key_snapshot(self) -> list[dict]:
        return self.pool.snapshot()

    def _payload(self, req: LLMRequest, model: str, stream: bool) -> dict:
        body: dict = {
            "model": model,
            "messages": [{"role": m.role, "content": m.content} for m in req.messages],
            "temperature": req.temperature,
            "max_tokens": req.max_tokens,
            "stream": stream,
        }
        if req.json_mode:
            body["response_format"] = {"type": "json_object"}
        if stream:
            body["stream_options"] = {"include_usage": True}
        return body

    def _acquire(self, exclude: set[str]) -> KeyState:
        try:
            return self.pool.acquire(exclude)
        except NoKeyAvailable as e:
            raise LLMError(
                "All Groq API keys are rate-limited or invalid",
                provider=self.name, retryable=True, rate_limited=True, retry_after=e.retry_in,
            ) from e

    async def complete(self, req: LLMRequest) -> LLMResponse:
        """One logical call. Rotates through keys on 429/401 before surfacing an error."""
        model = self._model(req)
        tried: set[str] = set()
        last: LLMError | None = None
        attempts = 0
        while len(tried) < len(self.pool):
            state = self._acquire(tried)
            tried.add(state.id)
            attempts += 1
            started = time.perf_counter()
            try:
                resp = await self._client.post(
                    f"{self.base_url}/chat/completions",
                    json=self._payload(req, model, False),
                    headers={"Authorization": f"Bearer {state.key}"},
                    timeout=req.timeout or self.timeout,
                )
            except Exception as exc:  # noqa: BLE001 - classified and re-raised as LLMError
                err = _classify_exception(self.name, exc)
                self.pool.report_error(state, err.message)
                self.pool.release(state)
                last = err
                raise err from exc
            self.pool.release(state)
            if resp.status_code == 200:
                data = resp.json()
                remaining = _int(resp.headers.get("x-ratelimit-remaining-requests"))
                reset = parse_duration(resp.headers.get("x-ratelimit-reset-requests"))
                self.pool.report_success(state, remaining, reset)
                try:
                    content = data["choices"][0]["message"]["content"] or ""
                except (KeyError, IndexError, TypeError) as e:
                    raise LLMError("Groq returned a malformed response", provider=self.name) from e
                u = data.get("usage") or {}
                return LLMResponse(
                    content=content, provider=self.name, model=model,
                    usage=Usage(u.get("prompt_tokens", 0), u.get("completion_tokens", 0)),
                    latency_ms=(time.perf_counter() - started) * 1000,
                    key_id=state.id, attempts=attempts,
                )
            err = _classify_http_error(self.name, resp)
            last = err
            if err.rate_limited:
                self.pool.report_rate_limited(state, err.retry_after)
                continue  # rotate to next key immediately
            if err.auth_failed:
                self.pool.report_auth_failure(state)
                continue
            self.pool.report_error(state, err.message)
            raise err
        assert last is not None
        raise last

    async def stream(self, req: LLMRequest) -> AsyncIterator[StreamChunk]:
        model = self._model(req)
        tried: set[str] = set()
        last: LLMError | None = None
        while len(tried) < len(self.pool):
            state = self._acquire(tried)
            tried.add(state.id)
            try:
                async with self._client.stream(
                    "POST", f"{self.base_url}/chat/completions",
                    json=self._payload(req, model, True),
                    headers={"Authorization": f"Bearer {state.key}"},
                    timeout=req.timeout or self.timeout,
                ) as resp:
                    if resp.status_code != 200:
                        await resp.aread()
                        err = _classify_http_error(self.name, resp)
                        last = err
                        if err.rate_limited:
                            self.pool.report_rate_limited(state, err.retry_after)
                            continue
                        if err.auth_failed:
                            self.pool.report_auth_failure(state)
                            continue
                        self.pool.report_error(state, err.message)
                        raise err
                    usage: Usage | None = None
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            break
                        try:
                            ev = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        if ev.get("usage"):
                            u = ev["usage"]
                            usage = Usage(u.get("prompt_tokens", 0), u.get("completion_tokens", 0))
                        for ch in ev.get("choices") or []:
                            text = (ch.get("delta") or {}).get("content")
                            if text:
                                yield StreamChunk(text, self.name, model)
                    self.pool.report_success(state)
                    yield StreamChunk("", self.name, model, done=True, usage=usage)
                    return
            except LLMError:
                raise
            except Exception as exc:  # noqa: BLE001
                err = _classify_exception(self.name, exc)
                self.pool.report_error(state, err.message)
                raise err from exc
            finally:
                self.pool.release(state)
        assert last is not None
        raise last


# ---------------------------------------------------------------------------------- Gemini
class GeminiProvider(Provider):
    name = "gemini"

    def __init__(self, client: httpx.AsyncClient, *, api_key: str, model: str, base_url: str,
                 timeout: float) -> None:
        super().__init__(client, default_model=model, timeout=timeout)
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")

    def is_configured(self) -> bool:
        return bool(self._api_key and self.default_model)

    def _payload(self, req: LLMRequest) -> dict:
        system = "\n\n".join(m.content for m in req.messages if m.role == "system")
        contents = [
            {"role": "model" if m.role == "assistant" else "user", "parts": [{"text": m.content}]}
            for m in req.messages if m.role != "system"
        ]
        gen: dict = {"temperature": req.temperature, "maxOutputTokens": req.max_tokens}
        if req.json_mode:
            gen["responseMimeType"] = "application/json"
        body: dict = {"contents": contents, "generationConfig": gen}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        return body

    @staticmethod
    def _text(data: dict) -> str:
        cands = data.get("candidates") or []
        if not cands:
            fb = data.get("promptFeedback", {})
            raise LLMError(f"Gemini returned no candidates ({fb.get('blockReason', 'unknown')})",
                           provider="gemini")
        parts = (cands[0].get("content") or {}).get("parts") or []
        return "".join(p.get("text", "") for p in parts)

    @staticmethod
    def _usage(data: dict) -> Usage:
        u = data.get("usageMetadata") or {}
        return Usage(u.get("promptTokenCount", 0), u.get("candidatesTokenCount", 0))

    async def complete(self, req: LLMRequest) -> LLMResponse:
        model = self._model(req)
        started = time.perf_counter()
        try:
            resp = await self._client.post(
                f"{self.base_url}/models/{model}:generateContent",
                json=self._payload(req),
                headers={"x-goog-api-key": self._api_key},  # header, not query string -> not logged
                timeout=req.timeout or self.timeout,
            )
        except Exception as exc:  # noqa: BLE001
            raise _classify_exception(self.name, exc) from exc
        if resp.status_code != 200:
            raise _classify_http_error(self.name, resp)
        data = resp.json()
        return LLMResponse(
            content=self._text(data), provider=self.name, model=model, usage=self._usage(data),
            latency_ms=(time.perf_counter() - started) * 1000,
        )

    async def stream(self, req: LLMRequest) -> AsyncIterator[StreamChunk]:
        model = self._model(req)
        usage: Usage | None = None
        try:
            async with self._client.stream(
                "POST", f"{self.base_url}/models/{model}:streamGenerateContent",
                params={"alt": "sse"}, json=self._payload(req),
                headers={"x-goog-api-key": self._api_key}, timeout=req.timeout or self.timeout,
            ) as resp:
                if resp.status_code != 200:
                    await resp.aread()
                    raise _classify_http_error(self.name, resp)
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    try:
                        ev = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    if ev.get("usageMetadata"):
                        usage = self._usage(ev)
                    cands = ev.get("candidates") or []
                    if cands:
                        text = "".join(
                            p.get("text", "") for p in (cands[0].get("content") or {}).get("parts", [])
                        )
                        if text:
                            yield StreamChunk(text, self.name, model)
        except LLMError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _classify_exception(self.name, exc) from exc
        yield StreamChunk("", self.name, model, done=True, usage=usage)


# ---------------------------------------------------------------------------------- Ollama
class OllamaProvider(Provider):
    name = "ollama"

    def __init__(self, client: httpx.AsyncClient, *, base_url: str, model: str, timeout: float) -> None:
        super().__init__(client, default_model=model, timeout=timeout)
        self.base_url = base_url.rstrip("/")

    def is_configured(self) -> bool:
        return bool(self.base_url and self.default_model)

    def _payload(self, req: LLMRequest, model: str, stream: bool) -> dict:
        body: dict = {
            "model": model,
            "messages": [{"role": m.role, "content": m.content} for m in req.messages],
            "stream": stream,
            "options": {"temperature": req.temperature, "num_predict": req.max_tokens},
        }
        if req.json_mode:
            body["format"] = "json"
        return body

    async def complete(self, req: LLMRequest) -> LLMResponse:
        model = self._model(req)
        started = time.perf_counter()
        try:
            resp = await self._client.post(
                f"{self.base_url}/api/chat", json=self._payload(req, model, False),
                timeout=req.timeout or self.timeout,
            )
        except Exception as exc:  # noqa: BLE001
            raise _classify_exception(self.name, exc) from exc
        if resp.status_code != 200:
            raise _classify_http_error(self.name, resp)
        data = resp.json()
        try:
            content = data["message"]["content"]
        except (KeyError, TypeError) as e:
            raise LLMError("Ollama returned a malformed response", provider=self.name) from e
        return LLMResponse(
            content=content, provider=self.name, model=model,
            usage=Usage(data.get("prompt_eval_count", 0), data.get("eval_count", 0)),
            latency_ms=(time.perf_counter() - started) * 1000,
        )

    async def stream(self, req: LLMRequest) -> AsyncIterator[StreamChunk]:
        model = self._model(req)
        usage: Usage | None = None
        try:
            async with self._client.stream(
                "POST", f"{self.base_url}/api/chat", json=self._payload(req, model, True),
                timeout=req.timeout or self.timeout,
            ) as resp:
                if resp.status_code != 200:
                    await resp.aread()
                    raise _classify_http_error(self.name, resp)
                async for line in resp.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    text = (ev.get("message") or {}).get("content")
                    if text:
                        yield StreamChunk(text, self.name, model)
                    if ev.get("done"):
                        usage = Usage(ev.get("prompt_eval_count", 0), ev.get("eval_count", 0))
        except LLMError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _classify_exception(self.name, exc) from exc
        yield StreamChunk("", self.name, model, done=True, usage=usage)

    async def ping(self) -> bool:
        try:
            r = await self._client.get(f"{self.base_url}/api/tags", timeout=5.0)
            return r.status_code == 200
        except httpx.HTTPError:
            return False


def _int(v: str | None) -> int | None:
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


__all__ = ["Provider", "GroqProvider", "GeminiProvider", "OllamaProvider", "Message"]
