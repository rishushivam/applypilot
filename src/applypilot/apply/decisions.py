"""Every approve and skip is a label: appended to data/labels/decisions.csv.

Same columns as the label sheets (`job_id,company,title,location,url,label,notes`), so the scorer
can be re-measured on real decisions with the existing eval tooling. `label` is yes for an approval
and no for a skip; the score the system gave is in `notes`. The file is append-only: it is created
with a header if missing and never rewritten, and the user's own label sheets are never touched. A
job decided twice (un-approved, then skipped) has two rows; the later row is the current decision.
"""

from __future__ import annotations

import csv
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from applypilot.core.models import Job, Score
from applypilot.evals.labels import CSV_FIELDS

DECISIONS_FILE = "decisions.csv"


def decisions_path(data_dir: Path) -> Path:
    return data_dir / "labels" / DECISIONS_FILE


def append_decision(
    session: Session, path: Path, job_id: str, decision: Literal["approved", "skipped"]
) -> None:
    job = session.get(Job, job_id)
    if job is None:
        return
    score = session.scalars(
        select(Score).where(Score.job_id == job_id).order_by(Score.rowid.desc())
    ).first()
    shown = (
        f"score {score.score} ({score.bucket}, {score.backend})" if score else "no score recorded"
    )
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        if fresh:
            writer.writeheader()
        writer.writerow(
            {
                "job_id": job.id, "company": job.company, "title": job.title,
                "location": job.location, "url": job.apply_url or job.url,
                "label": "yes" if decision == "approved" else "no",
                "notes": f"{decision} at {stamp}; {shown}",
            }
        )  # fmt: skip
