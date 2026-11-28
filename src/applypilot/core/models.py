"""SQLAlchemy models for the section 6 data model. Timestamps are ISO-8601 UTC text."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import Float, Index, Integer, PrimaryKeyConstraint, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Base(DeclarativeBase):
    pass


class ProfileVersion(Base):
    __tablename__ = "profile_versions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String, default=utcnow_iso)


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    source: Mapped[str] = mapped_column(String)  # discovery | manual_link
    company: Mapped[str] = mapped_column(String, default="")
    title: Mapped[str] = mapped_column(String, default="")
    location: Mapped[str] = mapped_column(String, default="")
    url: Mapped[str] = mapped_column(String, default="")
    apply_url: Mapped[str] = mapped_column(String, default="")
    ats: Mapped[str] = mapped_column(String, default="unknown")
    description: Mapped[str] = mapped_column(Text, default="")
    content_hash: Mapped[str] = mapped_column(String, default="")
    # posting fields the filters need (posted_at, remote, salary, departments, board, job_id)
    meta_json: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    state: Mapped[str] = mapped_column(String, default="new", index=True)
    fetched_at: Mapped[str] = mapped_column(String, default=utcnow_iso)
    updated_at: Mapped[str] = mapped_column(String, default=utcnow_iso)


class Score(Base):
    __tablename__ = "scores"
    __table_args__ = (Index("ix_scores_job_id", "job_id"),)
    rowid: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str] = mapped_column(String)
    score: Mapped[int] = mapped_column(Integer)
    reasons: Mapped[str] = mapped_column(Text, default="[]")
    dealbreakers: Mapped[str] = mapped_column(Text, default="[]")
    model: Mapped[str] = mapped_column(String, default="")
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    bucket: Mapped[str] = mapped_column(String, default="", server_default="")
    confidence: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    backend: Mapped[str] = mapped_column(String, default="", server_default="")
    detail_json: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    created_at: Mapped[str] = mapped_column(String, default=utcnow_iso)


class Resume(Base):
    __tablename__ = "resumes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str] = mapped_column(String, index=True)
    pdf_path: Mapped[str] = mapped_column(String, default="")
    content_json: Mapped[str] = mapped_column(Text, default="{}")
    provenance_json: Mapped[str] = mapped_column(Text, default="{}")
    ats_check: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[str] = mapped_column(String, default=utcnow_iso)


class Application(Base):
    __tablename__ = "applications"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str] = mapped_column(String, index=True)
    form_schema: Mapped[str] = mapped_column(Text, default="{}")
    answers_json: Mapped[str] = mapped_column(Text, default="{}")
    screenshots: Mapped[str] = mapped_column(Text, default="[]")
    package_hash: Mapped[str] = mapped_column(String, default="")
    approved_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    submitted_at: Mapped[str | None] = mapped_column(String, nullable=True)
    confirmation: Mapped[str | None] = mapped_column(Text, nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class FieldMemory(Base):
    __tablename__ = "field_memory"
    question_hash: Mapped[str] = mapped_column(String, primary_key=True)
    normalized_question: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String, default="")
    sensitive: Mapped[int] = mapped_column(Integer, default=0)
    last_used: Mapped[str] = mapped_column(String, default=utcnow_iso)


class ActionCache(Base):
    __tablename__ = "action_cache"
    __table_args__ = (PrimaryKeyConstraint("ats", "form_signature"),)
    ats: Mapped[str] = mapped_column(String)
    form_signature: Mapped[str] = mapped_column(String)
    selector_map: Mapped[str] = mapped_column(Text, default="{}")
    last_validated: Mapped[str] = mapped_column(String, default=utcnow_iso)


class LLMCall(Base):
    __tablename__ = "llm_calls"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    purpose: Mapped[str] = mapped_column(String)
    model: Mapped[str] = mapped_column(String)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[str] = mapped_column(String, default=utcnow_iso, index=True)


class Task(Base):
    __tablename__ = "tasks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String)
    job_id: Mapped[str | None] = mapped_column(String, nullable=True)
    state: Mapped[str] = mapped_column(String, default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    run_after: Mapped[str] = mapped_column(String, default=utcnow_iso)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[str] = mapped_column(Text, default="", server_default="")  # link or options
    output: Mapped[str] = mapped_column(Text, default="", server_default="")  # last output lines
    created_at: Mapped[str] = mapped_column(String, default=utcnow_iso, server_default="")
    started_at: Mapped[str | None] = mapped_column(String, nullable=True)
    finished_at: Mapped[str | None] = mapped_column(String, nullable=True)


class BoardStatus(Base):
    """What the last discovery run did with one board (one row per board, updated in place)."""

    __tablename__ = "board_status"
    key: Mapped[str] = mapped_column(String, primary_key=True)  # ats:board:region
    company: Mapped[str] = mapped_column(String, default="")
    ats: Mapped[str] = mapped_column(String, default="")
    board: Mapped[str] = mapped_column(String, default="")
    region: Mapped[str] = mapped_column(String, default="global")
    last_run_at: Mapped[str | None] = mapped_column(String, nullable=True)
    last_ok_at: Mapped[str | None] = mapped_column(String, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched: Mapped[int] = mapped_column(Integer, default=0)  # postings the board listed
    new_jobs: Mapped[int] = mapped_column(Integer, default=0)
    filtered_out: Mapped[int] = mapped_column(Integer, default=0)
    duplicates: Mapped[int] = mapped_column(Integer, default=0)
    closed: Mapped[int] = mapped_column(Integer, default=0)
    failures: Mapped[int] = mapped_column(Integer, default=0)  # runs in a row that failed
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)


class Outcome(Base):
    __tablename__ = "outcomes"
    rowid: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str] = mapped_column(String, index=True)
    status: Mapped[str] = mapped_column(String)  # interview | rejected | ghosted | offer
    date: Mapped[str] = mapped_column(String, default=utcnow_iso)
    notes: Mapped[str] = mapped_column(Text, default="")


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str] = mapped_column(String, index=True)
    from_state: Mapped[str | None] = mapped_column(String, nullable=True)
    to_state: Mapped[str] = mapped_column(String)
    at: Mapped[str] = mapped_column(String, default=utcnow_iso)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
