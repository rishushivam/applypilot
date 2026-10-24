import csv
import json
from pathlib import Path
from typing import Any

import pytest

from applypilot.core.config import DecisionConfig, ScoringConfig
from applypilot.discovery.base import JobPosting
from applypilot.evals.labels import (
    CSV_FIELDS,
    LabeledJob,
    LabelFileError,
    normalize_label,
    read_jobs_snapshot,
    read_labels,
    sample_diverse,
    write_jobs_snapshot,
    write_to_label_csv,
)
from applypilot.evals.metrics import EvalRow, compute_metrics, percentile
from applypilot.evals.runner import run_backend
from applypilot.llm.decision import DecisionBackendError, DecisionClient
from applypilot.llm.fake_decision import FakeDecisionClient
from applypilot.profile.schema import Profile
from applypilot.scoring.scorer import JobScorer


def post(i: int, company: str = "Acme", title: str = "Backend Engineer", **kw: Any) -> JobPosting:
    return JobPosting(
        id=f"lever:{company.lower()}:{i}", ats="lever", board=company.lower(), job_id=str(i),
        company=company, title=title, location="India", description=f"desc {i}", **kw,
    )  # fmt: skip


# ---- labels ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "norm"),
    [
        ("Yes", "yes"),
        (" y ", "yes"),
        ("apply", "yes"),
        ("NO", "no"),
        ("skip", "no"),
        ("m", "maybe"),
        ("?", "maybe"),
        ("", None),
        ("  ", None),
    ],
)
def test_normalize_label(raw: str, norm: str | None) -> None:
    assert normalize_label(raw) == norm


def test_normalize_label_rejects_garbage() -> None:
    with pytest.raises(ValueError, match="use yes, no or maybe"):
        normalize_label("definitely")


def test_csv_roundtrip_and_blank_rows_are_counted(tmp_path: Path) -> None:
    path = tmp_path / "to_label.csv"
    write_to_label_csv(path, [post(1), post(2), post(3)])
    assert csv.DictReader(path.open()).fieldnames == CSV_FIELDS
    rows = list(csv.DictReader(path.open()))
    rows[0]["label"], rows[1]["label"] = "yes", "No"
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        w.writeheader()
        w.writerows(rows)
    labeled, blank = read_labels(path)
    assert [(x.job_id, x.label) for x in labeled] == [
        ("lever:acme:1", "yes"),
        ("lever:acme:2", "no"),
    ]
    assert blank == 1


def test_label_file_errors_name_the_row(tmp_path: Path) -> None:
    path = tmp_path / "l.csv"
    path.write_text("job_id,label\na,yes\nb,nope\n")
    with pytest.raises(LabelFileError, match="row 3"):
        read_labels(path)
    path.write_text("job_id,label\na,yes\na,no\n")
    with pytest.raises(LabelFileError, match="duplicate"):
        read_labels(path)
    path.write_text("id,verdict\na,yes\n")
    with pytest.raises(LabelFileError, match="missing columns"):
        read_labels(path)


def test_snapshot_roundtrip(tmp_path: Path) -> None:
    p = tmp_path / "jobs.jsonl"
    write_jobs_snapshot(p, [post(1), post(2)])
    back = read_jobs_snapshot(p)
    assert set(back) == {"lever:acme:1", "lever:acme:2"} and back["lever:acme:1"] == post(1)


def test_sampler_is_deterministic_diverse_and_bounded() -> None:
    jobs = [
        post(i, "Big", t)
        for i, t in enumerate(["Senior Eng", "Junior Eng", "Staff Eng", "Eng"] * 25)
    ]
    jobs += [post(i, "Small", "Engineer") for i in range(100, 103)] + [post(200, "Tiny")]
    a = sample_diverse(jobs, 10, seed=1)
    assert a == sample_diverse(jobs, 10, seed=1) and a != sample_diverse(jobs, 10, seed=2)
    companies = [p.company for p in a]
    assert companies.count("Tiny") == 1 and companies.count("Small") == 3
    assert len({p.id for p in a}) == 10
    big_levels = {p.title.split()[0] for p in a if p.company == "Big"}
    assert len(big_levels) >= 3  # the big company contributes several seniority levels


def test_sampler_returns_all_when_fewer_than_n() -> None:
    assert len(sample_diverse([post(1), post(2)], 50)) == 2


# ---- metrics --------------------------------------------------------------------------------------


def row(
    i: int,
    label: str,
    score: int,
    bucket: str,
    conf: float = 0.9,
    cost: float = 0.001,
    lat: float = 100.0,
) -> EvalRow:
    return EvalRow(
        job_id=f"j{i}",
        label=label,
        score=score,
        bucket=bucket,
        confidence=conf,
        cost_usd=cost,
        latency_ms=lat,
    )


def test_percentile_nearest_rank() -> None:
    assert percentile([], 50) is None
    assert percentile([5.0], 95) == 5.0
    assert percentile([1, 2, 3, 4], 50) == 2 and percentile([1, 2, 3, 4], 95) == 4


def test_agreement_coverage_and_threshold_accuracy() -> None:
    rows = [
        row(1, "yes", 90, "shortlist"),
        row(2, "no", 20, "reject"),
        row(3, "yes", 40, "reject"),  # wrong
        row(4, "no", 75, "shortlist"),  # wrong
        row(5, "yes", 68, "uncertain"),  # undecided
        row(6, "maybe", 80, "shortlist"),  # excluded from agreement
    ]
    m = compute_metrics(rows, threshold=70, top_k=3)
    assert m.n_scored == 6 and m.n_yes_no == 5 and m.n_maybe == 1
    assert m.agreement_decided == 2 / 4 and m.coverage == 4 / 5 and m.agreement_all == 2 / 5
    # threshold predictions: 1 ok, 2 ok, 3 wrong (40<70 vs yes), 4 wrong (75>=70 vs no), 5 wrong (68<70)
    assert m.accuracy_threshold == 2 / 5


def test_top_k_strict_lenient_and_recall() -> None:
    rows = [
        row(1, "yes", 95, "shortlist"),
        row(2, "maybe", 90, "shortlist"),
        row(3, "no", 85, "shortlist"),
        row(4, "yes", 10, "reject"),
    ]
    m = compute_metrics(rows, 70, top_k=3)
    assert m.top_k == 3 and m.top_k_strict == 1 / 3 and m.top_k_lenient == 2 / 3
    assert m.recall_in_top_k == 1 / 2  # one of the two yes labels is in the top 3


def test_top_k_ties_are_broken_by_confidence_then_id() -> None:
    rows = [row(1, "no", 80, "shortlist", conf=0.6), row(2, "yes", 80, "shortlist", conf=0.9)]
    assert compute_metrics(rows, 70, top_k=1).top_k_strict == 1.0


def test_cost_and_latency() -> None:
    rows = [row(i, "yes", 80, "shortlist", cost=0.01 * i, lat=float(i * 100)) for i in range(1, 5)]
    m = compute_metrics(rows, 70)
    assert m.cost_total == pytest.approx(0.10) and m.cost_per_job == pytest.approx(0.025)
    assert m.latency_p50_ms == 200 and m.latency_p95_ms == 400


def test_calibration_buckets_and_monotonicity() -> None:
    rows = [row(i, "yes", 80, "shortlist", conf=0.55) for i in range(3)] + [
        row(i + 10, "no", 80, "shortlist", conf=0.55) for i in range(3)
    ]
    rows += [row(i + 20, "yes", 80, "shortlist", conf=0.95) for i in range(4)]
    m = compute_metrics(rows, 70)
    by = {(b.lo, b.hi): b for b in m.calibration}
    assert by[(0.5, 0.7)].n == 6 and by[(0.5, 0.7)].accuracy == 0.5
    assert by[(0.85, 1.0)].n == 4 and by[(0.85, 1.0)].accuracy == 1.0
    assert by[(0.0, 0.5)].accuracy is None
    assert m.calibration_monotonic is True
    bad = rows[:6] + [row(i + 30, "no", 80, "shortlist", conf=0.95) for i in range(4)]
    assert compute_metrics(bad, 70).calibration_monotonic is False


def test_empty_input_gives_none_not_zero_division() -> None:
    m = compute_metrics([], 70)
    assert (
        m.agreement_decided is None
        and m.cost_per_job is None
        and m.top_k_strict is None
        and m.calibration_monotonic is None
    )


# ---- runner ---------------------------------------------------------------------------------------


def _scorer(fake: FakeDecisionClient) -> JobScorer:
    prof = Profile.model_validate(
        {"contact": {"name": "J", "email": "j@x.io"}, "preferences": {"roles": ["backend"]}}
    )
    return JobScorer(DecisionClient(DecisionConfig(), fake, None), prof, ScoringConfig(), 70)


def test_run_backend_scores_labeled_jobs_and_reports_metrics() -> None:
    jobs = {p.id: p for p in (post(1), post(2))}
    labels = [
        LabeledJob(job_id="lever:acme:1", label="yes"),
        LabeledJob(job_id="lever:acme:2", label="no"),
    ]
    run = run_backend(
        "fallback", _scorer(FakeDecisionClient(cost_usd=0.002)), jobs, labels, 70, max_cost_usd=1.0
    )
    assert len(run.rows) == 2 and run.metrics.n_scored == 2 and run.errors == []
    assert run.metrics.cost_total == pytest.approx(0.004) and run.models == ["fake-decision"]


def test_run_backend_isolates_failures_missing_snapshots_and_cost_cap() -> None:
    jobs = {p.id: p for p in (post(1), post(2), post(3))}
    labels = [LabeledJob(job_id=f"lever:acme:{i}", label="yes") for i in (1, 2, 3)]
    labels.append(LabeledJob(job_id="lever:acme:99", label="no"))
    flaky = FakeDecisionClient(failures=[None, DecisionBackendError("x")], cost_usd=0.6)
    run = run_backend("fallback", _scorer(flaky), jobs, labels, 70, max_cost_usd=1.0)
    assert len(run.rows) == 2  # job 2 failed (no row, no cost); job 3 still ran
    assert any("lever:acme:2" in e for e in run.errors) and any(
        "lever:acme:99" in e for e in run.errors
    )


def test_run_backend_stops_at_cost_cap() -> None:
    jobs = {p.id: p for p in (post(1), post(2), post(3))}
    labels = [LabeledJob(job_id=f"lever:acme:{i}", label="yes") for i in (1, 2, 3)]
    run = run_backend(
        "fallback", _scorer(FakeDecisionClient(cost_usd=0.6)), jobs, labels, 70, max_cost_usd=1.0
    )
    assert len(run.rows) == 2 and run.stopped_by_cost_cap


def _j(x: Any) -> str:
    return json.dumps(x)
