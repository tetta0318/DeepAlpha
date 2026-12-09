"""Redaction for shared evidence: strip emails, identifiers, paths and tokens.

Evidence builders should construct output from an allow-list of fields; this
module is the second line of defence for free text (error messages, stderr).
Public: redact_text, redact_any. Imports only the stdlib.
"""

from __future__ import annotations

import re
from typing import Any

_PATTERNS = (
    (re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), "<email>"),
    (re.compile(r"\b[Bb]earer\s+[A-Za-z0-9._\-~+/=]+"), "<token>"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,}\.[A-Za-z0-9_\-]*"), "<token>"),
    (re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{8,}"), "<token>"),
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<id>"),
    (re.compile(r"\b(?:user|acct|account|org|ws|workspace)[-_][A-Za-z0-9_\-]{6,}\b", re.IGNORECASE), "<id>"),
    (re.compile(r"(?:[A-Za-z]:\\|~/|/)(?:[^\s\"'<>:,;]+[/\\])+[^\s\"'<>:,;]*"), "<path>"),
    (re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"), "<token>"),
)


def redact_text(text: str, limit: int = 300) -> str:
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text[:limit]


def redact_any(value: Any) -> Any:
    """Recursively redact every string leaf (keys are kept; callers allow-list keys)."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: redact_any(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_any(v) for v in value]
    return value
