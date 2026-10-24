"""structlog JSON lines with secret and profile redaction."""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Callable, Iterable, MutableMapping
from typing import Any, TextIO

import structlog

REDACTED = "[REDACTED]"
MAX_STR = 2000
# Fields that carry personal documents: never logged, regardless of content.
DROPPED_KEYS = frozenset({"profile", "profile_text", "resume_text", "resume", "fixed_answers"})
_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\b\d{6,}:[A-Za-z0-9_\-]{30,}"),  # telegram bot token
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{16,}"),
]


def _scrub_str(value: str, secrets: list[str]) -> str:
    for s in secrets:
        value = value.replace(s, REDACTED)
    for pat in _PATTERNS:
        value = pat.sub(REDACTED, value)
    if len(value) > MAX_STR:
        value = value[:MAX_STR] + f"...[truncated {len(value) - MAX_STR} chars]"
    return value


def _scrub(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, str):
        return _scrub_str(value, secrets)
    if isinstance(value, dict):
        return {k: REDACTED if k in DROPPED_KEYS else _scrub(v, secrets) for k, v in value.items()}
    if isinstance(value, list | tuple | set):
        return [_scrub(v, secrets) for v in value]
    return value


Redactor = Callable[[Any, str, MutableMapping[str, Any]], MutableMapping[str, Any]]


def make_redactor(secret_values: Iterable[str]) -> Redactor:
    secrets = sorted({s for s in secret_values if s}, key=len, reverse=True)

    def redact(
        _logger: Any, _name: str, event_dict: MutableMapping[str, Any]
    ) -> MutableMapping[str, Any]:
        return {
            k: REDACTED if k in DROPPED_KEYS else _scrub(v, secrets) for k, v in event_dict.items()
        }

    return redact


def configure_logging(
    secret_values: Iterable[str] = (),
    stream: TextIO | None = None,
    level: int = logging.INFO,
) -> None:
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            make_redactor(secret_values),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.WriteLoggerFactory(file=stream or sys.stderr),
        cache_logger_on_first_use=False,
    )
