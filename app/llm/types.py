"""Provider-independent request/response types for the LLM gateway."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Role = Literal["system", "user", "assistant"]


@dataclass(frozen=True)
class Message:
    role: Role
    content: str


@dataclass
class LLMRequest:
    messages: list[Message]
    model: str | None = None
    temperature: float = 0.2
    max_tokens: int = 1024
    json_mode: bool = False
    timeout: float | None = None


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass
class LLMResponse:
    content: str
    provider: str
    model: str
    usage: Usage = field(default_factory=Usage)
    latency_ms: float = 0.0
    key_id: str | None = None  # non-reversible short id of the API key used (never the key)
    attempts: int = 1
    fallback_used: bool = False


@dataclass
class StreamChunk:
    text: str
    provider: str
    model: str
    done: bool = False
    usage: Usage | None = None
