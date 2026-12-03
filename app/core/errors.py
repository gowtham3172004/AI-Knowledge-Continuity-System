"""Typed application errors. API layer maps these to HTTP responses."""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    status_code = 500
    code = "internal_error"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class ValidationFailed(AppError):
    status_code = 422
    code = "validation_failed"


class AuthenticationError(AppError):
    status_code = 401
    code = "unauthenticated"


class PermissionDenied(AppError):
    status_code = 403
    code = "forbidden"


class NotFound(AppError):
    status_code = 404
    code = "not_found"


class Conflict(AppError):
    status_code = 409
    code = "conflict"


class RateLimited(AppError):
    status_code = 429
    code = "rate_limited"


class UnsafeQuery(AppError):
    status_code = 400
    code = "unsafe_query"


class ServiceUnavailable(AppError):
    status_code = 503
    code = "service_unavailable"


class LLMError(AppError):
    """Base error from the LLM gateway. ``retryable`` drives retry/rotation policy."""

    status_code = 502
    code = "llm_error"

    def __init__(
        self,
        message: str,
        *,
        provider: str = "",
        retryable: bool = False,
        rate_limited: bool = False,
        auth_failed: bool = False,
        retry_after: float | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.provider = provider
        self.retryable = retryable
        self.rate_limited = rate_limited
        self.auth_failed = auth_failed
        self.retry_after = retry_after


class LLMNotConfigured(LLMError):
    status_code = 503
    code = "llm_not_configured"


class InvalidModelOutput(LLMError):
    """The provider answered, but the content was not the structured output we asked for (worth one repair retry)."""

    code = "invalid_model_output"
