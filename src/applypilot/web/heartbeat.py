"""The worker's heartbeat: a small file the worker rewrites every few seconds. The web app's
/healthz and the alert watchdog read its age; a stale or missing file means the worker is down."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

FILE = "heartbeat.json"


def write(data_dir: Path, now: float | None = None, **extra: Any) -> None:
    path = data_dir / FILE
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"ts": now if now is not None else time.time(), "pid": os.getpid(), **extra})
    )
    tmp.replace(path)  # atomic: a reader never sees half a file


def read(data_dir: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((data_dir / FILE).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("ts"), int | float) else None


def age_seconds(beat: dict[str, Any] | None, now: float) -> float | None:
    return None if beat is None else max(0.0, now - float(beat["ts"]))
