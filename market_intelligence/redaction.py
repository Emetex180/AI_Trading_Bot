"""Secret redaction for provider errors and logs (architecture §13).

Provider keys commonly travel in query strings, and HTTP client exceptions
echo the full URL — so raw exception text must never be persisted or logged
unredacted. Every error string that leaves a provider adapter or the news
service passes through :func:`redact` first.
"""
from __future__ import annotations

import re

_PARAM_RE = re.compile(
    r"(api[_-]?key|apikey|access[_-]?token|token|secret|password)"
    r"(\s*[:=]\s*)[^\s&,;'\"\)\]]+",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"(Bearer\s+)[^\s'\"]+", re.IGNORECASE)


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    """Remove known secret values and key-like parameters from ``text``."""
    out = str(text)
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    out = _PARAM_RE.sub(r"\1\2***", out)
    out = _BEARER_RE.sub(r"\1***", out)
    return out
