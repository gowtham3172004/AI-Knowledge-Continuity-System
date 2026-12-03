"""Logging with automatic secret redaction."""

from __future__ import annotations

import logging
import re
import sys

_PATTERNS = [
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}"),
    re.compile(r"\bgsk_[A-Za-z0-9]{10,}"),  # Groq
    re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}"),  # Google
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password|passwd|pwd)[\"'\s:=]+)[^\s\"',&]{4,}"),
    re.compile(r"([a-z][a-z0-9+.\-]*://[^:/\s@]+:)[^@\s/]+(@)"),  # user:password@host in URLs
    re.compile(r"([?&]key=)[^&\s]+"),
]


def redact(text: str) -> str:
    """Remove credentials from ``text``. Safe to call on any string."""
    out = text
    out = _PATTERNS[0].sub(r"\1[REDACTED]", out)
    out = _PATTERNS[1].sub("gsk_[REDACTED]", out)
    out = _PATTERNS[2].sub("AIza[REDACTED]", out)
    out = _PATTERNS[3].sub(r"\1[REDACTED]", out)
    out = _PATTERNS[4].sub(r"\1[REDACTED]\2", out)
    out = _PATTERNS[5].sub(r"\1[REDACTED]", out)
    return out


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = redact(record.getMessage())
            record.args = ()
        except Exception:  # never let logging break the app
            record.msg = "[unprintable log record]"
            record.args = ()
        return True


def setup_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    root.setLevel(level.upper())
    if not any(getattr(h, "_aikcs", False) for h in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler._aikcs = True  # type: ignore[attr-defined]
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
        )
        handler.addFilter(RedactingFilter())
        root.addHandler(handler)
    # httpx logs full URLs (Gemini puts the key in the query string) -> keep it quiet.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
