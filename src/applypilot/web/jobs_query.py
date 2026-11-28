"""The jobs list: views, filters, sorting, pagination, and one row per role.

A company often posts the same role once per city, which would show as several identical rows. They
are collapsed to one row (the best-scored copy) that says where else it is open. The query is built in
one place so the page, its counts and its tests agree."""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import ColumnElement, Select, case, func, or_, select
from sqlalchemy.orm import Session

from applypilot.core.models import Event, Job, Score

PAGE = 50
# the name shown, and the states it covers (None: every state)
VIEWS: dict[str, tuple[str, tuple[str, ...] | None]] = {
    "matches": ("Matches", ("scored", "shortlisted", "tailored")),
    "inprogress": (
        "In progress",
        (
            "tailoring",
            "filling",
            "awaiting_review",
            "approved",
            "submitting",
            "manual",
            "needs_attention",
        ),
    ),
    "pending": ("Waiting to be scored", ("new",)),
    "done": ("Sent", ("submitted", "submitted_unconfirmed")),
    "skipped": ("Skipped", ("skipped",)),
    "all": ("All", None),
}
SORTS = {"score": "Best match", "newest": "Newest first", "company": "Company A to Z"}


@dataclass
class JobsFilter:
    view: str = "matches"
    state: str = ""  # one exact state; wins over the view
    text: str = ""
    company: str = ""
    source: str = ""
    min_score: int = 0
    sort: str = "score"
    page: int = 1


@dataclass
class JobRow:
    job: Job
    score: int | None = None
    bucket: str = ""
    detail_json: str | None = None
    group_size: int = 1
    other_locations: list[str] = field(default_factory=list)
    skip_reason: str = ""


@dataclass
class JobsPage:
    rows: list[JobRow]
    total: int  # rows after grouping, across all pages
    page: int
    pages: int
    counts: dict[str, int]  # jobs per view (ungrouped)
    companies: list[str]
    sources: list[str]


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _states(f: JobsFilter) -> tuple[str, ...] | None:
    if f.state:
        return (f.state,)
    return VIEWS.get(f.view, VIEWS["matches"])[1]


def _conditions(f: JobsFilter) -> list[ColumnElement[bool]]:
    conds: list[ColumnElement[bool]] = []
    if (states := _states(f)) is not None:
        conds.append(Job.state.in_(states))
    if f.text:
        like = _like(f.text)
        conds.append(or_(Job.company.ilike(like, escape="\\"), Job.title.ilike(like, escape="\\")))
    if f.company:
        conds.append(Job.company == f.company)
    if f.source:
        conds.append(Job.ats == f.source)
    if f.min_score:
        conds.append(Score.score >= f.min_score)
    return conds


def _latest_score_join(stmt: Select) -> Select:  # type: ignore[type-arg]
    newest = (
        select(Score.job_id.label("job_id"), func.max(Score.rowid).label("rid"))
        .group_by(Score.job_id)
        .subquery()
    )
    return stmt.outerjoin(newest, newest.c.job_id == Job.id).outerjoin(
        Score, Score.rowid == newest.c.rid
    )


def _group_key() -> ColumnElement[str]:
    # a job without a content hash is its own group
    return case((Job.content_hash != "", Job.content_hash), else_=Job.id)


def jobs_page(session: Session, f: JobsFilter) -> JobsPage:
    conds = _conditions(f)
    key = _group_key()
    part = (Job.company, Job.title, key)
    rank = func.row_number().over(
        partition_by=part, order_by=(Score.score.desc().nulls_last(), Job.id)
    )
    base = _latest_score_join(
        select(
            Job.id.label("id"), Job.company.label("company"), Job.fetched_at.label("fetched"),
            Job.updated_at.label("updated"), Score.score.label("score"),
            rank.label("rn"), func.count().over(partition_by=part).label("grp"),
        ).select_from(Job)
    ).where(*conds)  # fmt: skip
    sub = base.subquery()
    reps = select(sub).where(sub.c.rn == 1)
    total = session.scalar(select(func.count()).select_from(reps.subquery())) or 0
    pages = max((total + PAGE - 1) // PAGE, 1)
    page = min(max(f.page, 1), pages)
    order = {
        "newest": (sub.c.fetched.desc(), sub.c.id),
        "company": (func.lower(sub.c.company), sub.c.score.desc().nulls_last(), sub.c.id),
    }.get(f.sort, (sub.c.score.desc().nulls_last(), sub.c.updated.desc(), sub.c.id))
    picked = session.execute(reps.order_by(*order).limit(PAGE).offset((page - 1) * PAGE)).all()
    ids = [r.id for r in picked]
    jobs = {j.id: j for j in session.scalars(select(Job).where(Job.id.in_(ids)))} if ids else {}
    rows = [
        JobRow(job=jobs[r.id], score=r.score, group_size=int(r.grp)) for r in picked if r.id in jobs
    ]
    _attach_scores(session, rows)
    _attach_twins(session, rows, conds)
    _attach_skip_reasons(session, rows)
    return JobsPage(
        rows=rows, total=total, page=page, pages=pages, counts=view_counts(session),
        companies=_distinct(session, Job.company, f), sources=_distinct(session, Job.ats, f),
    )  # fmt: skip


def _attach_scores(session: Session, rows: list[JobRow]) -> None:
    if not rows:
        return
    stmt = _latest_score_join(
        select(Job.id, Score.score, Score.bucket, Score.detail_json).select_from(Job)
    ).where(Job.id.in_([r.job.id for r in rows]))
    by_id = {r.id: r for r in session.execute(stmt).all()}
    for row in rows:
        got = by_id.get(row.job.id)
        if got is not None and got.score is not None:
            row.score, row.bucket, row.detail_json = got.score, got.bucket or "", got.detail_json


def _attach_twins(session: Session, rows: list[JobRow], conds: list[ColumnElement[bool]]) -> None:
    """For rows that stand for several postings, the other places the role is open."""
    groups = [r for r in rows if r.group_size > 1]
    if not groups:
        return
    key = _group_key()
    stmt = _latest_score_join(
        select(Job.id, Job.company, Job.title, key.label("k"), Job.location).select_from(Job)
    ).where(*conds, key.in_([_k(r.job) for r in groups]))
    seen: dict[tuple[str, str, str], list[tuple[str, str]]] = {}
    for t in session.execute(stmt).all():
        seen.setdefault((t.company, t.title, t.k), []).append((t.id, t.location))
    for r in groups:
        found = seen.get((r.job.company, r.job.title, _k(r.job)), [])
        places = [loc for jid, loc in found if jid != r.job.id and loc and loc != r.job.location]
        r.other_locations = list(dict.fromkeys(places))


def _k(job: Job) -> str:
    return job.content_hash or job.id


def _attach_skip_reasons(session: Session, rows: list[JobRow]) -> None:
    skipped = [r for r in rows if r.job.state == "skipped"]
    if not skipped:
        return
    stmt = (
        select(Event.job_id, Event.note)
        .where(Event.job_id.in_([r.job.id for r in skipped]), Event.to_state == "skipped")
        .order_by(Event.id)
    )
    latest = {jid: note or "" for jid, note in session.execute(stmt).all()}
    for r in skipped:
        r.skip_reason = latest.get(r.job.id, "")


def view_counts(session: Session) -> dict[str, int]:
    per_state = dict(session.execute(select(Job.state, func.count()).group_by(Job.state)).all())
    return {
        key: sum(per_state.values()) if states is None else sum(per_state.get(s, 0) for s in states)
        for key, (_name, states) in VIEWS.items()
    }


def _distinct(session: Session, column, f: JobsFilter) -> list[str]:  # type: ignore[no-untyped-def]
    """Values for a filter drop-down: those present in the current view."""
    stmt = select(column).distinct().where(column != "")
    if (states := _states(f)) is not None:
        stmt = stmt.where(Job.state.in_(states))
    return sorted(session.scalars(stmt.limit(500)), key=str.lower)
