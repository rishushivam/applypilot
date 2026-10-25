"""Per-job score cache for `eval run --resume`: never score (or pay for) the same inputs twice."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from applypilot.scoring.scorer import ScoreResult


def make_key(
    content_hash: str,
    backend: str,
    model: str,
    rubric_version: str,
    profile_fingerprint: str,
    config_fingerprint: str,
) -> str:
    """Everything that can change a score: posting, backend, model, rubric, profile, config."""
    raw = json.dumps(
        [content_hash, backend, model, rubric_version, profile_fingerprint, config_fingerprint]
    )
    return hashlib.sha256(raw.encode()).hexdigest()


class ScoreCache:
    def __init__(self, directory: Path) -> None:
        self._dir = directory

    def _path(self, key: str) -> Path:
        return self._dir / f"{key}.json"

    def get(self, key: str) -> ScoreResult | None:
        path = self._path(key)
        if not path.exists():
            return None
        try:
            return ScoreResult.model_validate_json(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return None  # a damaged entry is just a miss

    def put(self, key: str, result: ScoreResult) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        tmp = self._path(key).with_suffix(".tmp")
        tmp.write_text(result.model_dump_json(), encoding="utf-8")
        os.replace(tmp, self._path(key))  # atomic: a crash never leaves a half-written entry
