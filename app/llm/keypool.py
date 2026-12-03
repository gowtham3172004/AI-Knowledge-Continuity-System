"""API-key pool with rotation, cooldowns and rate-limit awareness.

Keys are held in memory only. The public ``id`` of a key is a truncated SHA-256 so that logs,
metrics and the UI can distinguish keys without ever exposing them.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

AUTH_FAILURE_COOLDOWN = 3600.0  # an invalid key is parked for an hour (operator must fix it)
_DUR = re.compile(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m(?!s))?(?:(\d+(?:\.\d+)?)s)?(?:(\d+(?:\.\d+)?)ms)?$")


def parse_duration(value: str | None) -> float | None:
    """Parse '2m59.56s', '30s', '1.5' or '250ms' into seconds. Returns None when unparseable."""
    if not value:
        return None
    value = value.strip()
    try:
        return float(value)
    except ValueError:
        pass
    m = _DUR.fullmatch(value)
    if not m or not any(m.groups()):
        return None
    h, mi, s, ms = (float(g) if g else 0.0 for g in m.groups())
    return h * 3600 + mi * 60 + s + ms / 1000


def key_id(key: str) -> str:
    return "k_" + hashlib.sha256(key.encode()).hexdigest()[:8]


class NoKeyAvailable(Exception):
    def __init__(self, retry_in: float | None) -> None:
        super().__init__("all API keys are cooling down or invalid")
        self.retry_in = retry_in


@dataclass
class KeyState:
    key: str = field(repr=False)
    id: str = ""
    cooldown_until: float = 0.0
    invalid: bool = False
    successes: int = 0
    failures: int = 0
    rate_limit_hits: int = 0
    in_flight: int = 0
    remaining_requests: int | None = None
    last_error: str | None = None

    def __post_init__(self) -> None:
        self.id = key_id(self.key)


class KeyPool:
    def __init__(
        self,
        keys: list[str],
        *,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        seen: set[str] = set()
        uniq = [k for k in keys if k and not (k in seen or seen.add(k))]
        self._states = [KeyState(key=k) for k in uniq]
        self._cooldown = cooldown_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._cursor = 0

    def __len__(self) -> int:
        return len(self._states)

    def _available(self, s: KeyState, now: float) -> bool:
        return s.cooldown_until <= now

    def acquire(self, exclude: set[str] | None = None) -> KeyState:
        """Return the next usable key (round-robin, preferring the least busy)."""
        exclude = exclude or set()
        with self._lock:
            now = self._clock()
            n = len(self._states)
            candidates: list[tuple[int, KeyState]] = []
            for offset in range(n):
                idx = (self._cursor + offset) % n
                s = self._states[idx]
                if s.id not in exclude and self._available(s, now):
                    candidates.append((idx, s))
            if not candidates:
                waits = [
                    s.cooldown_until - now
                    for s in self._states
                    if s.id not in exclude and not s.invalid
                ]
                raise NoKeyAvailable(min(waits) if waits else None)
            idx, chosen = min(candidates, key=lambda c: (c[1].in_flight, candidates.index(c)))
            self._cursor = (idx + 1) % n
            chosen.in_flight += 1
            return chosen

    def release(self, state: KeyState) -> None:
        with self._lock:
            state.in_flight = max(0, state.in_flight - 1)

    def report_success(self, state: KeyState, remaining: int | None = None,
                       reset_in: float | None = None) -> None:
        with self._lock:
            state.successes += 1
            state.last_error = None
            state.remaining_requests = remaining
            if remaining is not None and remaining <= 0:
                state.cooldown_until = self._clock() + (reset_in or self._cooldown)

    def report_rate_limited(self, state: KeyState, retry_after: float | None) -> None:
        with self._lock:
            state.rate_limit_hits += 1
            state.failures += 1
            state.last_error = "rate_limited"
            wait = retry_after if retry_after and retry_after > 0 else self._cooldown
            state.cooldown_until = max(state.cooldown_until, self._clock() + wait)

    def report_auth_failure(self, state: KeyState) -> None:
        with self._lock:
            state.failures += 1
            state.invalid = True
            state.last_error = "auth_failed"
            state.cooldown_until = self._clock() + AUTH_FAILURE_COOLDOWN

    def report_error(self, state: KeyState, message: str = "error") -> None:
        with self._lock:
            state.failures += 1
            state.last_error = message[:120]

    def snapshot(self) -> list[dict]:
        now = self._clock()
        with self._lock:
            return [
                {
                    "id": s.id,
                    "available": self._available(s, now),
                    "cooldown_remaining_s": round(max(0.0, s.cooldown_until - now), 1),
                    "invalid": s.invalid,
                    "successes": s.successes,
                    "failures": s.failures,
                    "rate_limit_hits": s.rate_limit_hits,
                    "remaining_requests": s.remaining_requests,
                    "last_error": s.last_error,
                }
                for s in self._states
            ]
