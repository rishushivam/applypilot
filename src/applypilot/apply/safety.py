"""Pilot safety switches that live outside the database, so they work even when the app does not.

- Emergency stop: the file `data/PAUSED`. While it exists, `apply` and `submit` refuse (and the
  Phase 4 worker will too). `applypilot pause` creates it, `applypilot resume` removes it.
- One-time live confirmation: `data/.live_confirmed`. Turning `dry_run` off in the config is not
  enough to send applications: the user must also have run `applypilot confirm-live` once and typed
  the phrase. Dry runs never need it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

PAUSE_FILE = "PAUSED"
LIVE_FILE = ".live_confirmed"
LIVE_PHRASE = "send real applications"


def pause_path(data_dir: Path) -> Path:
    return data_dir / PAUSE_FILE


def pause(data_dir: Path, reason: str = "") -> Path:
    path = pause_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    path.write_text(f"paused {stamp}\n{reason.strip()}\n", encoding="utf-8")
    return path


def resume(data_dir: Path) -> bool:
    """True if a pause file was removed."""
    path = pause_path(data_dir)
    if not path.exists():
        return False
    path.unlink()
    return True


def pause_reason(data_dir: Path) -> str | None:
    """None when running; otherwise a sentence for the refusal message."""
    path = pause_path(data_dir)
    if not path.exists():
        return None
    detail = path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
    extra = f" ({detail[1]})" if len(detail) > 1 and detail[1].strip() else ""
    return f"the emergency stop is on{extra}; run `applypilot resume` to continue"


def live_confirmed(data_dir: Path) -> bool:
    return (data_dir / LIVE_FILE).exists()


def confirm_live(data_dir: Path, typed: str) -> bool:
    """Record the one-time confirmation if `typed` is exactly the phrase."""
    if typed.strip().lower() != LIVE_PHRASE:
        return False
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / LIVE_FILE).write_text(
        f"confirmed {datetime.now(UTC).isoformat(timespec='seconds')}\n", encoding="utf-8"
    )
    return True
