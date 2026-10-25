"""structlog JSON lines with secret and profile redaction."""

from __future__ import annotations

import logging
import re
import sys
import threading
from collections.abc import Callable, Iterable, MutableMapping
from pathlib import Path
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


class RotatingLogFile:
    """A text stream for structlog that rotates by size: applypilot.jsonl, .1, .2 ... to `keep`.

    Written line by line (the logger writes whole lines), flushed each time, safe to share between the
    app and its threads. Rotation renames in place; the oldest file beyond `keep` is deleted."""

    def __init__(self, path: Path, max_bytes: int = 5_000_000, keep: int = 5) -> None:
        self._path, self._max, self._keep = path, max_bytes, keep
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = path.open("a", encoding="utf-8", buffering=1)

    def write(self, text: str) -> int:
        with self._lock:
            if self._fh.tell() + len(text) > self._max:
                self._rotate()
            return self._fh.write(text)

    def flush(self) -> None:
        with self._lock:
            self._fh.flush()

    def close(self) -> None:
        with self._lock:
            self._fh.close()

    def _rotate(self) -> None:
        self._fh.close()
        oldest = self._path.with_name(f"{self._path.name}.{self._keep}")
        oldest.unlink(missing_ok=True)
        for i in range(self._keep - 1, 0, -1):
            src = self._path.with_name(f"{self._path.name}.{i}")
            if src.exists():
                src.rename(self._path.with_name(f"{self._path.name}.{i + 1}"))
        self._path.rename(self._path.with_name(f"{self._path.name}.1"))
        self._fh = self._path.open("a", encoding="utf-8", buffering=1)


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
