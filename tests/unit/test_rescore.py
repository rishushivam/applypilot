from pathlib import Path
from typing import Any

import pytest
from helpers_apply import make_factory
from sqlalchemy import select
from test_apply_cli import JID, env, run  # noqa: F401

from applypilot.core.config import ScoringConfig
from applypilot.core.db import session_scope
from applypilot.core.models import Event, Job, Score
from applypilot.scoring.rescore import format_moves, recompute, rescore_skipped
from applypilot.scoring.scorer import DealbreakerResult, DimensionResult, ScoreResult

NEW = ScoringConfig(weights={"role_fit": 0.8, "seniority": 0.0, "skills": 0.2})
OLD = {"role_fit": 0.4, "seniority": 0.2, "skills": 0.4}


def result(
    role: float,
    sen: float,
    skills: float,
    old_score: int,
    red: bool = False,
    triggered: bool = False,
    unsure: bool = False,
) -> ScoreResult:
    dims = [
        DimensionResult(
            name=n,
            level=1,
            label=n,
            position=p,
            confidence=0.9,
            flag="red" if red and n == "skills" else "green",
        )
        for n, p in (("role_fit", role), ("seniority", sen), ("skills", skills))
    ]
    dbs = [
        DealbreakerResult(
            text="x",
            p_true=0.9 if triggered else 0.1,
            confidence=0.9,
            flag="green",
            triggered=triggered,
            unsure=unsure,
        )
    ]
    return ScoreResult(
        score=old_score,
        bucket="reject",
        reasons=["old"],
        dealbreakers=[],
        dimensions=dims,
        dealbreaker_details=dbs,
        confidence=0.9,
        backend="fallback",
        model="m",
        cost_usd=0.001,
        latency_ms=1.0,
    )


def seed(
    factory: Any, jid: str, r: ScoreResult | None, state: str = "skipped", detail: str | None = None
) -> None:
    with session_scope(factory) as s:
        s.add(Job(id=jid, source="discovery", company="Acme", title=f"Role {jid}", state=state))
        if r is not None or detail is not None:
            s.add(
                Score(
                    job_id=jid,
                    score=r.score if r else 0,
                    bucket="reject",
                    detail_json=detail
                    if detail is not None
                    else (r.model_dump_json() if r else "{}"),
                    backend="fallback",
                )
            )


@pytest.fixture
def factory(tmp_path: Path):  # type: ignore[no-untyped-def]
    return make_factory(tmp_path)


def test_recompute_uses_the_current_weights_and_the_current_bucket_rules() -> None:
    # the old weights gave this job 53: role fit 2/3, seniority 0 ("Poor fit"), skills 2/3
    r = result(2 / 3, 0.0, 2 / 3, 53)
    old = ScoringConfig(weights=OLD)
    assert recompute(r, old, 70)[0] == 53
    score, bucket = recompute(r, NEW, 70)
    assert score == 67 and bucket == "uncertain"  # seniority no longer drags it down; a human looks
    assert recompute(result(1.0, 0.0, 1.0, 60), NEW, 70) == (100, "shortlist")
    assert recompute(result(0.0, 1.0, 0.5, 40), NEW, 70)[1] == "reject"  # 10 points: far below


def test_jobs_leave_skipped_by_their_new_bucket_with_a_note_and_a_new_score_row(factory) -> None:  # type: ignore[no-untyped-def]
    seed(factory, "up", result(1.0, 0.0, 1.0, 60))  # -> shortlist
    seed(factory, "mid", result(2 / 3, 0.0, 2 / 3, 53))  # -> uncertain
    seed(factory, "low", result(0.0, 1.0, 0.5, 40))  # stays
    seed(
        factory, "veto", result(1.0, 1.0, 1.0, 90, triggered=True)
    )  # a triggered dealbreaker stays rejected
    seed(
        factory, "unsure", result(0.1, 0.0, 0.1, 5, unsure=True)
    )  # an unsure dealbreaker is not an auto-reject
    with session_scope(factory) as s:
        moves = {m.job_id: m for m in rescore_skipped(s, NEW, 70)}
    assert {k: v.action for k, v in moves.items()} == {
        "up": "shortlisted",
        "mid": "scored",
        "low": "stays skipped",
        "veto": "stays skipped",
        "unsure": "scored",
    }
    with session_scope(factory) as s:
        states = {j.id: j.state for j in s.scalars(select(Job))}
        assert states == {
            "up": "shortlisted",
            "mid": "scored",
            "low": "skipped",
            "veto": "skipped",
            "unsure": "scored",
        }
        note = (
            s.scalars(select(Event).where(Event.job_id == "mid", Event.to_state == "scored"))
            .one()
            .note
        )
        assert "60" not in (note or "") and "53 (reject) -> 67 (uncertain)" in (note or "")
        rows = s.scalars(select(Score).where(Score.job_id == "mid").order_by(Score.rowid)).all()
        assert [(r.score, r.bucket, r.backend) for r in rows] == [
            (53, "reject", "fallback"),
            (67, "uncertain", "rescore"),
        ]
        assert rows[-1].cost_usd == 0.0  # no model was called


def test_a_dry_run_changes_nothing_and_says_so(factory) -> None:  # type: ignore[no-untyped-def]
    seed(factory, "up", result(1.0, 0.0, 1.0, 60))
    with session_scope(factory) as s:
        moves = rescore_skipped(s, NEW, 70, dry_run=True)
    assert moves[0].action == "shortlisted"
    with session_scope(factory) as s:
        assert s.get(Job, "up").state == "skipped" and s.query(Score).count() == 1  # type: ignore[union-attr]
    text = format_moves(moves, dry_run=True)
    assert "DRY RUN" in text and "would move" in text


def test_jobs_without_a_score_or_saved_dimensions_are_left_alone_and_reported(factory) -> None:  # type: ignore[no-untyped-def]
    seed(factory, "hand", None)  # skipped by hand: no score at all
    seed(factory, "old", None, detail="{}")
    seed(factory, "junk", None, detail="not json")
    with session_scope(factory) as s:
        moves = rescore_skipped(s, NEW, 70)
    assert {m.job_id for m in moves} == {"old", "junk"}
    assert all(m.action.startswith("cannot rescore") for m in moves)
    with session_scope(factory) as s:
        assert {j.state for j in s.scalars(select(Job))} == {"skipped"}
    assert format_moves([], False) == "No skipped jobs with a stored score."


def test_only_skipped_jobs_are_touched(factory) -> None:  # type: ignore[no-untyped-def]
    seed(factory, "queued", result(1.0, 0.0, 1.0, 60), state="shortlisted")
    with session_scope(factory) as s:
        assert rescore_skipped(s, NEW, 70) == []


def test_the_cli_rescores_unskips_and_validates(env: dict[str, Any]) -> None:
    seed(env["factory"], "greenhouse:stripe:8185012", result(2 / 3, 0.0, 2 / 3, 53))
    seed(env["factory"], "x:y:1", result(0.0, 1.0, 0.5, 40))
    dry = run(env, "rescore", "--dry-run")
    assert dry.exit_code == 0 and "DRY RUN" in dry.output and "8185012" in dry.output
    with session_scope(env["factory"]) as s:
        assert s.get(Job, "greenhouse:stripe:8185012").state == "skipped"  # type: ignore[union-attr]
    real = run(env, "rescore")
    assert real.exit_code == 0 and "1 of 2 moved out of skipped" in real.output
    with session_scope(env["factory"]) as s:
        assert s.get(Job, "greenhouse:stripe:8185012").state in ("scored", "shortlisted")  # type: ignore[union-attr]
    assert run(env, "rescore", "--state", "scored").exit_code != 0
    out = run(env, "unskip", "x:y:1")
    assert out.exit_code == 0 and "shortlisted again" in out.output
    with session_scope(env["factory"]) as s:
        assert s.get(Job, "x:y:1").state == "shortlisted"  # type: ignore[union-attr]
    again = run(env, "unskip", "x:y:1")  # shortlisted -> shortlisted is not a move
    assert again.exit_code == 2 and "Refused" in again.output
