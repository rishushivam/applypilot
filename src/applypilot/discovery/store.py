"""Write the targets file safely: validated, atomic, and the previous version kept.

The Discovery page edits the same data/targets.yaml the CLI reads: one source of truth. Before a
save replaces the file, the old one is copied to `targets.backup-<time>.yaml` (the newest few are
kept), and the new file is written under a temporary name and renamed into place, so an interrupted
write never leaves a half-written file."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import yaml

from applypilot.discovery.targets import Targets, TargetsError, parse_targets

HEADER = (
    "# Written by ApplyPilot's Discovery page. Hand edits are fine: the page reads this file.\n"
    "# Each save keeps the previous version as targets.backup-<time>.yaml next to this file.\n"
    "# Everything here is public data (no keys).\n"
)
KEEP_BACKUPS = 10


def render_targets(targets: Targets) -> str:
    """The YAML text for `targets`, defaults left out so the file stays readable."""
    body = targets.model_dump(mode="json", exclude_defaults=True)
    body.setdefault("companies", [])
    body.setdefault("search", {})
    return HEADER + yaml.safe_dump(body, sort_keys=False, allow_unicode=True, width=100)


def save_targets(path: Path, targets: Targets, now: datetime | None = None) -> Path | None:
    """Replace `path` with `targets`. Returns the backup of the previous file, if there was one.

    The new text is parsed back through the same validation before anything is replaced."""
    text = render_targets(targets)
    try:
        parse_targets(text)
    except TargetsError as exc:  # a bug in rendering must never overwrite a good file
        raise TargetsError(f"refusing to save: {exc}") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if path.exists():
        stamp = (now or datetime.now(UTC)).strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(f"{path.stem}.backup-{stamp}{path.suffix}")
        n = 1
        while backup.exists():  # two saves in one second
            n += 1
            backup = path.with_name(f"{path.stem}.backup-{stamp}-{n}{path.suffix}")
        backup.write_bytes(path.read_bytes())
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)
    for old in sorted(path.parent.glob(f"{path.stem}.backup-*{path.suffix}"))[:-KEEP_BACKUPS]:
        old.unlink(missing_ok=True)
    return backup
