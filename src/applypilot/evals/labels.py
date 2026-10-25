"""Labeled-set format for the scoring eval, and the diverse sampler that produces it.

to_label.csv  : job_id,company,title,location,url,label,notes  (you fill `label`: yes / no / maybe)
jobs.jsonl    : one JobPosting JSON per line, a frozen snapshot so the eval is reproducible
"""

from __future__ import annotations

import csv
import random
from collections import defaultdict
from pathlib import Path

from pydantic import BaseModel

from applypilot.discovery.base import JobPosting
from applypilot.discovery.filters import seniority_of

CSV_FIELDS = ["job_id", "company", "title", "location", "url", "label", "notes"]
SUGGESTED_FIELD = "suggested"  # optional, extra column; never read as a label
_ALIASES = {
    "yes": "yes", "y": "yes", "apply": "yes", "1": "yes", "true": "yes",
    "no": "no", "n": "no", "skip": "no", "0": "no", "false": "no",
    "maybe": "maybe", "m": "maybe", "?": "maybe", "unsure": "maybe",
}  # fmt: skip


class LabeledJob(BaseModel):
    job_id: str
    label: str  # yes | no | maybe
    notes: str = ""


class LabelFileError(ValueError):
    pass


def normalize_label(raw: str) -> str | None:
    value = raw.strip().lower()
    if not value:
        return None
    if value not in _ALIASES:
        raise ValueError(f"unknown label {raw!r}; use yes, no or maybe")
    return _ALIASES[value]


def snapshot_path(csv_path: Path, must_exist: bool = False) -> Path:
    """jobs snapshot next to a label sheet. to_label.csv keeps the original jobs.jsonl; any other
    sheet (for example to_label_v2.csv) gets <name>.jobs.jsonl, so sheets never clash."""
    own = csv_path.with_suffix(".jobs.jsonl")
    legacy = csv_path.parent / "jobs.jsonl"
    if csv_path.name == "to_label.csv":
        return legacy
    if must_exist and not own.exists() and legacy.exists():
        return legacy  # older sheets used the shared name
    return own


def has_labels(path: Path) -> bool:
    try:
        return bool(read_labels(path)[0])
    except (OSError, LabelFileError):
        return False


def write_to_label_csv(
    path: Path, postings: list[JobPosting], suggestions: dict[str, str] | None = None
) -> None:
    """suggestions: job id -> "yes: reason". Adds an extra `suggested` column for the labeler."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [*CSV_FIELDS, SUGGESTED_FIELD] if suggestions is not None else CSV_FIELDS
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for p in postings:
            row = {"job_id": p.id, "company": p.company, "title": p.title, "location": p.location,
                   "url": p.url, "label": "", "notes": ""}  # fmt: skip
            if suggestions is not None:
                row[SUGGESTED_FIELD] = suggestions.get(p.id, "")
            w.writerow(row)


def read_labels(path: Path) -> tuple[list[LabeledJob], int]:
    """Returns (labeled rows, count of unlabeled rows). A bad label raises, naming the row."""
    labeled: list[LabeledJob] = []
    blank = 0
    seen: set[str] = set()
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        missing = {"job_id", "label"} - set(reader.fieldnames or [])
        if missing:
            raise LabelFileError(f"{path.name} is missing columns: {sorted(missing)}")
        for i, row in enumerate(reader, start=2):
            job_id = (row.get("job_id") or "").strip()
            try:
                label = normalize_label(row.get("label") or "")
            except ValueError as exc:
                raise LabelFileError(f"{path.name} row {i}: {exc}") from exc
            if label is None:
                blank += 1
                continue
            if job_id in seen:
                raise LabelFileError(f"{path.name} row {i}: duplicate job_id {job_id}")
            seen.add(job_id)
            labeled.append(LabeledJob(job_id=job_id, label=label, notes=row.get("notes") or ""))
    return labeled, blank


def write_jobs_snapshot(path: Path, postings: list[JobPosting]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(p.model_dump_json() + "\n" for p in postings), encoding="utf-8")


def read_jobs_snapshot(path: Path) -> dict[str, JobPosting]:
    out: dict[str, JobPosting] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            p = JobPosting.model_validate_json(line)
            out[p.id] = p
    return out


def sample_diverse(postings: list[JobPosting], n: int, seed: int = 7) -> list[JobPosting]:
    """Round-robin across companies; inside a company alternate seniority levels. Deterministic."""
    rng = random.Random(seed)  # noqa: S311 - seeded sampling for reproducibility, not security
    by_company: dict[str, list[JobPosting]] = defaultdict(list)
    for p in sorted(postings, key=lambda x: x.id):
        by_company[p.company].append(p)
    queues: dict[str, list[JobPosting]] = {}
    for company, jobs in by_company.items():
        levels: dict[str, list[JobPosting]] = defaultdict(list)
        for j in jobs:
            levels[seniority_of(j.title)].append(j)
        for group in levels.values():
            rng.shuffle(group)
        order = sorted(levels)
        rng.shuffle(order)
        queue: list[JobPosting] = []
        while any(levels[lv] for lv in order):
            for lv in order:
                if levels[lv]:
                    queue.append(levels[lv].pop())
        queues[company] = queue
    companies = sorted(queues)
    rng.shuffle(companies)
    picks: list[JobPosting] = []
    while len(picks) < n and any(queues.values()):
        for c in companies:
            if queues[c]:
                picks.append(queues[c].pop(0))
                if len(picks) == n:
                    break
    return picks
