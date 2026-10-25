"""Nightly backup of the database, the resumes and your own data files, with retention.

- The database is copied with SQLite's online backup API (consistent even while the app writes).
- Resumes and application evidence (screenshots) go in one tar.gz; your small data files
  (fixed_answers.yaml, resume_extras.yaml, targets.yaml, labels/) in another.
- `.env`, the Chrome profile and the log files are NEVER included.
- Backups are written to data/backups/ with owner-only permissions; keep the newest `keep` of each kind.
Restore: stop `applypilot run`, copy a `db-*.sqlite` over data/db.sqlite, untar the others in
data/.
"""

from __future__ import annotations

import sqlite3
import tarfile
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel

KINDS = ("db", "resumes", "files")
DATA_FILES = ("fixed_answers.yaml", "resume_extras.yaml", "targets.yaml", "resume_template.tex")
EXCLUDE = {".env", "chrome-profile", "logs", "backups"}


class BackupResult(BaseModel):
    made: list[str] = []
    removed: list[str] = []
    skipped: list[str] = []


def _stamp(now: datetime | None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y%m%d-%H%M%S")


def backup_db(db: Path, dest: Path) -> None:
    """A consistent copy of a live SQLite database."""
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        out = sqlite3.connect(dest)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    dest.chmod(0o600)


def _tar(dest: Path, base: Path, members: list[Path]) -> bool:
    members = [m for m in members if m.exists()]
    if not members:
        return False
    with tarfile.open(dest, "w:gz") as tar:
        for m in members:
            tar.add(m, arcname=str(m.relative_to(base)), filter=_no_secrets)
    dest.chmod(0o600)
    return True


def _no_secrets(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
    parts = set(Path(info.name).parts)
    return None if parts & EXCLUDE or Path(info.name).name == ".env" else info


def run_backup(data_dir: Path, keep: int = 14, now: datetime | None = None) -> BackupResult:
    out = BackupResult()
    dest = data_dir / "backups"
    dest.mkdir(parents=True, exist_ok=True)
    dest.chmod(0o700)
    stamp = _stamp(now)
    db = data_dir / "db.sqlite"
    if db.exists():
        target = dest / f"db-{stamp}.sqlite"
        backup_db(db, target)
        out.made.append(target.name)
    else:
        out.skipped.append("no database yet")
    for kind, members in (
        ("resumes", [data_dir / "resumes", data_dir / "applications"]),
        ("files", [data_dir / n for n in DATA_FILES] + [data_dir / "labels"]),
    ):
        target = dest / f"{kind}-{stamp}.tar.gz"
        if _tar(target, data_dir, members):
            out.made.append(target.name)
        else:
            out.skipped.append(f"nothing to back up for {kind}")
    for kind in KINDS:
        files = sorted(dest.glob(f"{kind}-*"), key=lambda p: p.name)
        for old in files[:-keep] if keep > 0 else files:
            old.unlink()
            out.removed.append(old.name)
    return out


def latest_backup_age_hours(data_dir: Path, now: datetime | None = None) -> float | None:
    files = sorted((data_dir / "backups").glob("db-*.sqlite"))
    if not files:
        return None
    ts = datetime.strptime(files[-1].stem.removeprefix("db-"), "%Y%m%d-%H%M%S").replace(tzinfo=UTC)
    return ((now or datetime.now(UTC)) - ts).total_seconds() / 3600
