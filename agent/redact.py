"""Defense in depth: the API key must never appear in anything the agent outputs or stores."""

from __future__ import annotations

import os

REDACTED = "[REDACTED]"


def redact(text: str) -> str:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key and len(key) >= 8:
        text = text.replace(key, REDACTED)
    return text


def first_line(exc: BaseException) -> str:
    """A short, redacted description of an exception (leaf of an exception group)."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    message = str(exc).splitlines()[0] if str(exc) else ""
    return redact(f"{type(exc).__name__}: {message}" if message else type(exc).__name__)
