"""LLM gateway tests — all HTTP is mocked with httpx.MockTransport."""
from __future__ import annotations

import json

import httpx
import pytest

from app.config import Settings
from app.core.errors import LLMError, LLMNotConfigured
from app.llm.gateway import LLMGateway, parse_json_loose
from app.llm.keypool import KeyPool, NoKeyAvailable, parse_duration
from app.llm.types import Message

MSGS = [Message("system", "be brief"), Message("user", "hi")]


def make_settings(**kw) -> Settings:
    base = dict(APP_ENV="test", SECRET_KEY="x" * 40, LLM_MAX_RETRIES=2)
    base.update(kw)
    return Settings(**base)


def groq_ok(content="hello", prompt=5, completion=2):
    return httpx.Response(200, json={
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion},
    }, headers={"x-ratelimit-remaining-requests": "50"})


async def no_sleep(_):  # keep tests fast and record nothing
    return None


def gateway(handler, **settings_kw) -> LLMGateway:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return LLMGateway(make_settings(**settings_kw), client=client, sleep=no_sleep)


# ------------------------------------------------------------------ key pool unit tests
def test_parse_duration():
    assert parse_duration("2m59.56s") == pytest.approx(179.56)
    assert parse_duration("30s") == 30
    assert parse_duration("250ms") == pytest.approx(0.25)
    assert parse_duration("1.5") == 1.5
    assert parse_duration("garbage") is None
    assert parse_duration(None) is None


def test_keypool_round_robin_and_cooldown():
    now = [0.0]
    pool = KeyPool(["a", "b", "c", "a"], cooldown_seconds=60, clock=lambda: now[0])
    assert len(pool) == 3  # duplicates removed
    ids = []
    for _ in range(3):
        s = pool.acquire()
        ids.append(s.id)
        pool.release(s)
    assert len(set(ids)) == 3  # rotates through all keys
    s = pool.acquire()
    pool.report_rate_limited(s, None)
    pool.release(s)
    avail = [x["available"] for x in pool.snapshot()]
    assert avail.count(False) == 1
    now[0] = 61
    assert all(x["available"] for x in pool.snapshot())  # cooldown expired


def test_keypool_all_cooling_raises_with_wait():
    now = [0.0]
    pool = KeyPool(["a"], cooldown_seconds=30, clock=lambda: now[0])
    s = pool.acquire()
    pool.report_rate_limited(s, 12)
    with pytest.raises(NoKeyAvailable) as ei:
        pool.acquire()
    assert ei.value.retry_in == pytest.approx(12)


def test_keypool_snapshot_never_contains_key():
    pool = KeyPool(["gsk_supersecretvalue123"])
    assert "supersecret" not in json.dumps(pool.snapshot())


def test_keypool_remaining_zero_triggers_cooldown():
    now = [0.0]
    pool = KeyPool(["a"], clock=lambda: now[0])
    s = pool.acquire()
    pool.report_success(s, remaining=0, reset_in=20)
    with pytest.raises(NoKeyAvailable):
        pool.acquire()


# ---------------------------------------------------------------------- Groq behaviour
async def test_groq_success_tracks_usage_and_hides_key():
    seen = {}

    def handler(req: httpx.Request):
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        return groq_ok("answer", 11, 7)

    gw = gateway(handler, LLM_PROVIDER="groq", GROQ_API_KEYS="gsk_key1", GROQ_MODEL="m1")
    r = await gw.complete(MSGS)
    assert r.content == "answer" and r.provider == "groq" and r.model == "m1"
    assert (r.usage.prompt_tokens, r.usage.completion_tokens) == (11, 7)
    assert seen["auth"] == "Bearer gsk_key1"
    assert seen["body"]["messages"][0]["role"] == "system"
    assert "gsk_key1" not in repr(r)
    assert gw.stats["groq"].calls == 1 and gw.stats["groq"].prompt_tokens == 11


async def test_groq_rotates_key_on_429_and_cools_it_down():
    used = []

    def handler(req: httpx.Request):
        key = req.headers["authorization"].split()[1]
        used.append(key)
        if key == "k1":
            return httpx.Response(429, json={"error": "rate"}, headers={"retry-after": "30"})
        return groq_ok("from-k2")

    gw = gateway(handler, GROQ_API_KEYS="k1,k2", GROQ_MODEL="m")
    r = await gw.complete(MSGS)
    assert r.content == "from-k2"
    assert used == ["k1", "k2"]
    snap = {k["id"]: k for k in gw.providers["groq"].key_snapshot()}
    assert sum(1 for k in snap.values() if not k["available"]) == 1
    # next call must skip the cooling key entirely
    used.clear()
    await gw.complete(MSGS)
    assert used == ["k2"]


async def test_groq_invalid_key_is_parked():
    def handler(req):
        key = req.headers["authorization"].split()[1]
        return httpx.Response(401, json={"error": "bad key"}) if key == "bad" else groq_ok()

    gw = gateway(handler, GROQ_API_KEYS="bad,good", GROQ_MODEL="m")
    r = await gw.complete(MSGS)
    assert r.content == "hello"
    assert any(k["invalid"] for k in gw.providers["groq"].key_snapshot())


async def test_groq_all_keys_rate_limited_raises_llm_error():
    gw = gateway(lambda r: httpx.Response(429, headers={"retry-after": "5"}),
                 GROQ_API_KEYS="k1,k2", GROQ_MODEL="m", LLM_MAX_RETRIES=0)
    with pytest.raises(LLMError) as ei:
        await gw.complete(MSGS)
    assert "failed" in ei.value.message


async def test_retry_on_5xx_then_success():
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(503) if calls["n"] < 3 else groq_ok("finally")

    gw = gateway(handler, GROQ_API_KEYS="k", GROQ_MODEL="m", LLM_MAX_RETRIES=2)
    r = await gw.complete(MSGS)
    assert r.content == "finally" and calls["n"] == 3 and r.attempts >= 3


async def test_retries_exhausted():
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(500)

    gw = gateway(handler, GROQ_API_KEYS="k", GROQ_MODEL="m", LLM_MAX_RETRIES=1)
    with pytest.raises(LLMError):
        await gw.complete(MSGS)
    assert calls["n"] == 2
    assert gw.stats["groq"].errors == 2


async def test_timeout_is_retryable_error():
    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)

    gw = gateway(handler, GROQ_API_KEYS="k", GROQ_MODEL="m", LLM_MAX_RETRIES=0)
    with pytest.raises(LLMError) as ei:
        await gw.complete(MSGS)
    assert "timed out" in ei.value.message


async def test_non_retryable_400_not_retried():
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(400, json={"error": "bad model"})

    gw = gateway(handler, GROQ_API_KEYS="k", GROQ_MODEL="m", LLM_MAX_RETRIES=3)
    with pytest.raises(LLMError):
        await gw.complete(MSGS)
    assert calls["n"] == 1


async def test_error_messages_never_leak_keys():
    def handler(req):
        return httpx.Response(401, text="Invalid API key gsk_ABCDEFGHIJKLMNOP123456")

    gw = gateway(handler, GROQ_API_KEYS="gsk_ABCDEFGHIJKLMNOP123456", GROQ_MODEL="m",
                 LLM_MAX_RETRIES=0)
    with pytest.raises(LLMError) as ei:
        await gw.complete(MSGS)
    assert "ABCDEFGHIJKLMNOP" not in str(ei.value) and "ABCDEFGHIJKLMNOP" not in repr(ei.value.details)


# ------------------------------------------------------------------- Gemini / Ollama
async def test_gemini_request_shape_and_parse():
    seen = {}

    def handler(req: httpx.Request):
        seen["url"] = str(req.url)
        seen["key"] = req.headers.get("x-goog-api-key")
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": "gem"}, {"text": "ini"}]}}],
            "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 3},
        })

    gw = gateway(handler, LLM_PROVIDER="gemini", GEMINI_API_KEY="AIzaFAKEKEYFAKEKEYFAKEKEY1234",
                 GEMINI_MODEL="gemini-x")
    r = await gw.complete(MSGS + [Message("assistant", "prev"), Message("user", "again")],
                          json_mode=True)
    assert r.content == "gemini" and r.usage.total_tokens == 7
    assert "key=" not in seen["url"]  # key travels in a header, not the URL
    assert seen["key"].startswith("AIza")
    b = seen["body"]
    assert b["systemInstruction"]["parts"][0]["text"] == "be brief"
    assert [c["role"] for c in b["contents"]] == ["user", "model", "user"]
    assert b["generationConfig"]["responseMimeType"] == "application/json"


async def test_gemini_blocked_prompt_is_error():
    gw = gateway(lambda r: httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}}),
                 LLM_PROVIDER="gemini", GEMINI_API_KEY="k", GEMINI_MODEL="g")
    with pytest.raises(LLMError):
        await gw.complete(MSGS)


async def test_ollama_complete_and_no_key_needed():
    def handler(req: httpx.Request):
        assert "authorization" not in req.headers
        assert req.url.path == "/api/chat"
        return httpx.Response(200, json={"message": {"content": "local"},
                                         "prompt_eval_count": 9, "eval_count": 4})

    gw = gateway(handler, LLM_PROVIDER="ollama", OLLAMA_BASE_URL="http://ollama:11434",
                 OLLAMA_MODEL="llama-x")
    r = await gw.complete(MSGS)
    assert r.content == "local" and r.usage.completion_tokens == 4


async def test_ollama_stream():
    body = "\n".join(json.dumps(x) for x in [
        {"message": {"content": "he"}, "done": False},
        {"message": {"content": "llo"}, "done": False},
        {"message": {"content": ""}, "done": True, "prompt_eval_count": 2, "eval_count": 2},
    ])
    gw = gateway(lambda r: httpx.Response(200, text=body), LLM_PROVIDER="ollama", OLLAMA_MODEL="m")
    chunks = [c async for c in gw.stream(MSGS)]
    assert "".join(c.text for c in chunks) == "hello"
    assert chunks[-1].done and chunks[-1].usage.completion_tokens == 2


async def test_groq_stream_sse_and_key_rotation():
    sse = ('data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
           'data: {"choices":[{"delta":{"content":"b"}}]}\n\n'
           'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2}}\n\n'
           "data: [DONE]\n\n")

    def handler(req):
        key = req.headers["authorization"].split()[1]
        return httpx.Response(429) if key == "k1" else httpx.Response(200, text=sse)

    gw = gateway(handler, GROQ_API_KEYS="k1,k2", GROQ_MODEL="m")
    chunks = [c async for c in gw.stream(MSGS)]
    assert "".join(c.text for c in chunks) == "ab"
    assert chunks[-1].usage.prompt_tokens == 3


async def test_gemini_stream():
    sse = ('data: {"candidates":[{"content":{"parts":[{"text":"x"}]}}]}\n\n'
           'data: {"candidates":[{"content":{"parts":[{"text":"y"}]}}],'
           '"usageMetadata":{"promptTokenCount":1,"candidatesTokenCount":2}}\n\n')
    gw = gateway(lambda r: httpx.Response(200, text=sse), LLM_PROVIDER="gemini",
                 GEMINI_API_KEY="k", GEMINI_MODEL="g")
    chunks = [c async for c in gw.stream(MSGS)]
    assert "".join(c.text for c in chunks) == "xy"


# ------------------------------------------------------------- fallback & configuration
async def test_fallback_to_next_provider():
    def handler(req: httpx.Request):
        if "groq" in req.url.host:
            return httpx.Response(500)
        return httpx.Response(200, json={"message": {"content": "fallback"}})

    gw = gateway(handler, LLM_PROVIDER="groq", LLM_FALLBACK_PROVIDERS="ollama", LLM_MAX_RETRIES=0,
                 GROQ_API_KEYS="k", GROQ_MODEL="m", OLLAMA_MODEL="o")
    r = await gw.complete(MSGS)
    assert r.content == "fallback" and r.provider == "ollama" and r.fallback_used


async def test_not_configured_raises():
    gw = gateway(lambda r: httpx.Response(200), LLM_PROVIDER="groq")
    assert not gw.is_configured()
    with pytest.raises(LLMNotConfigured):
        await gw.complete(MSGS)


async def test_provider_without_model_is_unconfigured():
    gw = gateway(lambda r: httpx.Response(200), GROQ_API_KEYS="k", GROQ_MODEL="")
    assert gw.provider_order() == []


async def test_usage_hook_receives_records():
    records = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: groq_ok()))
    gw = LLMGateway(make_settings(GROQ_API_KEYS="k", GROQ_MODEL="m"), client=client,
                    sleep=no_sleep, usage_hook=records.append)
    await gw.complete(MSGS)
    assert records and records[0]["ok"] and records[0]["provider"] == "groq"
    assert "k" != records[0].get("key_id")


async def test_health_reports_keys_without_secrets():
    gw = gateway(lambda r: groq_ok(), GROQ_API_KEYS="gsk_abcdef123456,gsk_zzzzzz999999",
                 GROQ_MODEL="m")
    await gw.complete(MSGS)
    h = await gw.health()
    dumped = json.dumps(h)
    assert "abcdef123456" not in dumped and "zzzzzz999999" not in dumped
    assert len(h["groq"]["keys"]) == 2 and h["active_order"] == ["groq"]


def test_parse_json_loose():
    assert parse_json_loose('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_loose('Sure! {"a": [1,2]} done') == {"a": [1, 2]}
    assert parse_json_loose("[1,2]") == [1, 2]
    with pytest.raises(LLMError):
        parse_json_loose("no json here")


@pytest.mark.live
async def test_live_providers_smoke():
    """Real call per configured provider. Requires RUN_LIVE_TESTS=1 and real env keys."""
    from app.config import get_settings
    gw = LLMGateway(get_settings())
    if not gw.is_configured():
        pytest.skip("no provider configured")
    r = await gw.complete([Message("user", "Reply with the single word: pong")], max_tokens=16)
    assert r.content.strip()
