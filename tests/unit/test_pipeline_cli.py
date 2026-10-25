import csv
import json
import shutil
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from applypilot import cli_pipeline
from applypilot.cli import app
from applypilot.cli_common import load, session_factory
from applypilot.core.config import ConfigError, DecisionConfig, DecisionTask, LoadedConfig
from applypilot.core.db import session_scope
from applypilot.core.models import Job
from applypilot.discovery.base import AdapterError, JobPosting
from applypilot.discovery.dedupe import ingest
from applypilot.discovery.pipeline import run_discovery
from applypilot.discovery.targets import Company, SearchCriteria, Targets
from applypilot.evals.metrics import compute_metrics
from applypilot.evals.report import append_results, format_run, passes_acceptance, results_row
from applypilot.evals.runner import BackendRun
from applypilot.llm.decision import Answer, DecisionClient, NoulQuestion, Question
from applypilot.llm.fake_decision import FakeDecisionClient, Responder
from applypilot.profile.parser import ProfileDraft, save_draft_file, save_profile
from applypilot.profile.schema import Profile
from applypilot.scoring.report import build_report, format_report

ROOT = Path(__file__).resolve().parents[2]
runner = CliRunner()


def post(i: int, company: str = "Acme", title: str = "Backend Engineer", **kw: Any) -> JobPosting:
    base: dict[str, Any] = dict(
        id=f"lever:{company.lower()}:{i}", ats="lever", board=company.lower(), job_id=str(i),
        company=company, title=title, location="India", description=f"Python payments job {i}",
        url=f"https://jobs.lever.co/{company.lower()}/{i}",
    )  # fmt: skip
    base.update(kw)
    return JobPosting(**base)


def good(levels: int = 3, conf: float = 0.97) -> Responder:
    def respond(_t: DecisionTask, qs: Sequence[Question]) -> list[Answer]:
        out: list[Answer] = []
        for q in qs:
            if isinstance(q, NoulQuestion):
                out.append(
                    Answer(
                        id=q.id,
                        kind="noul",
                        value=False,
                        probabilities={"true": 0.02, "false": 0.98},
                        confidence=conf,
                    )
                )
            else:
                rubric = q.rubric  # type: ignore[union-attr]
                lab = rubric[min(levels, len(rubric) - 1)]
                p = {r: (1 - conf) / (len(rubric) - 1) for r in rubric}
                p[lab] = conf
                out.append(
                    Answer(id=q.id, kind=q.kind, value=lab, probabilities=p, confidence=conf)
                )
        return out

    return respond


PROFILE = Profile.model_validate(
    {
        "contact": {"name": "Jane", "email": "jane@x.io"},
        "experiences": [
            {"id": "acme", "company": "Acme", "role": "Engineer", "start": "2023-01", "bullets": []}
        ],
        "skills": [{"name": "Python", "experience_ids": ["acme"]}],
    }
)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    cfg = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config.groq.example.yaml", cfg)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "targets.yaml").write_text(
        yaml.safe_dump(
            {
                "companies": [{"name": "Acme", "ats": "lever", "board": "acme"}],
                "search": {"roles": ["engineer"]},
            }
        )
    )
    monkeypatch.chdir(tmp_path)
    loaded = load(cfg)
    factory = session_factory(loaded)
    state: dict[str, Any] = {
        "cfg": cfg,
        "loaded": loaded,
        "factory": factory,
        "responder": good(),
        "backends": [],
    }

    def fake_decisions(
        loaded_: LoadedConfig, recorder: Any, forbidden: list[str], backend: str | None
    ) -> DecisionClient:
        state["backends"].append(backend)
        state["forbidden"] = forbidden
        if backend == "jev":
            raise ConfigError("decision.backend=jev needs a Jev key")
        return DecisionClient(
            DecisionConfig(),
            FakeDecisionClient(responder=state["responder"], cost_usd=0.001),
            None,
            recorder=recorder,
        )

    monkeypatch.setattr(cli_pipeline, "_build_decisions", fake_decisions)
    return state


def save_profile_to_db(env: dict[str, Any]) -> None:
    with session_scope(env["factory"]) as s:
        save_profile(s, PROFILE, confirmed=True)


def seed(env: dict[str, Any], postings: list[JobPosting]) -> None:
    with session_scope(env["factory"]) as s:
        ingest(s, postings, SearchCriteria())


def run(env: dict[str, Any], *args: str) -> Any:
    return runner.invoke(app, [*args, "--config", str(env["cfg"])])


# ---- discovery pipeline --------------------------------------------------------------------------


class _Adapter:
    ats = "lever"

    def __init__(self, postings: list[JobPosting] | Exception) -> None:
        self._p = postings

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        if isinstance(self._p, Exception):
            raise self._p
        return self._p


def test_run_discovery_isolates_failing_boards_and_counts(env: dict[str, Any]) -> None:
    targets = Targets(
        companies=[
            Company(name="Acme", ats="lever", board="acme"),
            Company(name="Bad", ats="lever", board="bad"),
        ],
        search=SearchCriteria(excluded_keywords=["secret"]),
    )
    data = {"acme": [post(1), post(2, description="secret job")], "bad": AdapterError("HTTP 503")}
    with session_scope(env["factory"]) as s:
        rep = run_discovery(s, targets, factory=lambda c: _Adapter(data[c.board]))  # type: ignore[arg-type,return-value]
        assert rep.new == 2 and rep.filtered_out == 1 and len(rep.errors) == 1
        assert rep.errors[0].company == "Bad" and "503" in (rep.errors[0].error or "")
    with session_scope(env["factory"]) as s:  # second run: nothing new
        rep2 = run_discovery(s, targets, factory=lambda c: _Adapter(data[c.board]))  # type: ignore[arg-type,return-value]
        assert rep2.new == 0 and rep2.boards[0].changed == 0


def test_discover_command_prints_board_lines(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    orig = run_discovery
    monkeypatch.setattr(
        cli_pipeline,
        "run_discovery",
        lambda s, t: orig(s, t, factory=lambda c: _Adapter([post(1), post(2)])),  # type: ignore[arg-type,return-value]
    )
    r = run(env, "discover")
    assert r.exit_code == 0, r.output
    assert "Acme" in r.output and "2 fetched, 2 new" in r.output and "New jobs: 2" in r.output


def test_discover_without_targets_explains(env: dict[str, Any]) -> None:
    (Path("data") / "targets.yaml").unlink()
    r = run(env, "discover")
    assert r.exit_code == 1 and "targets.example.yaml" in r.output


# ---- score / shortlist / daily -----------------------------------------------------------------


def test_score_requires_a_saved_profile(env: dict[str, Any]) -> None:
    seed(env, [post(1)])
    r = run(env, "score")
    assert r.exit_code == 1 and "profile save" in r.output


def test_score_can_use_the_unsaved_draft(env: dict[str, Any]) -> None:
    seed(env, [post(1)])
    save_draft_file(Path("data") / "inbox" / "profile_draft.json", ProfileDraft(profile=PROFILE))
    r = run(env, "score", "--use-draft")
    assert r.exit_code == 0 and "Scored 1" in r.output


def test_score_scores_new_jobs_and_applies_targets_and_privacy_guard(env: dict[str, Any]) -> None:
    save_profile_to_db(env)
    Path("data/fixed_answers.yaml").write_text("work_authorization: Citizen of Somewhere\n")
    seed(env, [post(1), post(2)])
    r = run(env, "score")
    assert r.exit_code == 0, r.output
    assert "Scored 2: shortlisted 2" in r.output
    assert env["forbidden"] == {"work_authorization": "Citizen of Somewhere"}  # guarded by key name
    with session_scope(env["factory"]) as s:
        assert {j.state for j in s.query(Job).all()} == {"shortlisted"}


def test_shortlist_command_and_save(env: dict[str, Any]) -> None:
    save_profile_to_db(env)
    seed(env, [post(1, title="Backend Engineer, Payments")])
    run(env, "score")
    today = datetime.now(UTC).date().isoformat()
    r = run(env, "shortlist", "--save")
    assert r.exit_code == 0, r.output
    assert "SHORTLISTED (1)" in r.output and "Backend Engineer, Payments" in r.output
    assert "role fit" in r.output or "skills" in r.output
    assert (Path("data") / "reports" / f"shortlist_{today}.md").exists()


def test_daily_runs_the_whole_chain(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    save_profile_to_db(env)
    orig = run_discovery
    monkeypatch.setattr(
        cli_pipeline,
        "run_discovery",
        lambda s, t: orig(s, t, factory=lambda c: _Adapter([post(7)])),  # type: ignore[arg-type,return-value]
    )
    r = run(env, "daily")
    assert r.exit_code == 0, r.output
    assert "New jobs: 1" in r.output and "Scored 1" in r.output and "SHORTLISTED (1)" in r.output


def test_report_counts_sections_and_orders_by_score(env: dict[str, Any]) -> None:
    save_profile_to_db(env)
    seed(env, [post(1), post(2), post(3)])
    env["responder"] = good(levels=3)
    run(env, "score", "--limit", "2")  # one job stays unscored
    with session_scope(env["factory"]) as s:
        rep = build_report(s, datetime.now(UTC).date())
        assert (
            rep.scored == 2
            and len(rep.shortlisted) == 2
            and rep.unscored == 1
            and rep.discovered == 3
        )
        assert rep.cost_usd >= 0
        assert build_report(s, date(2020, 1, 1)).scored == 0
        text = format_report(rep, limit=1)
        assert text.count("Backend Engineer") == 1 and "still unscored 1" in text


# ---- eval ----------------------------------------------------------------------------------------


def test_eval_sample_writes_files_and_protects_existing_labels(env: dict[str, Any]) -> None:
    seed(env, [post(i, company=c) for i, c in enumerate(["A", "A", "B", "C", "C", "C"], start=1)])
    r = run(env, "eval", "sample", "--n", "4")
    assert r.exit_code == 0, r.output
    rows = list(csv.DictReader(Path("data/labels/to_label.csv").open()))
    assert (
        len(rows) == 4
        and {x["company"] for x in rows} == {"A", "B", "C"}
        and all(x["label"] == "" for x in rows)
    )
    assert len(Path("data/labels/jobs.jsonl").read_text().splitlines()) == 4
    rows[0]["label"] = "yes"
    with Path("data/labels/to_label.csv").open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    again = run(env, "eval", "sample")
    assert again.exit_code == 1 and "already has 1 labels" in again.output
    forced = run(env, "eval", "sample", "--force")  # a labeled sheet is never overwritten
    assert (
        forced.exit_code == 1 and "never overwritten" in forced.output and "--out" in forced.output
    )
    assert list(csv.DictReader(Path("data/labels/to_label.csv").open()))[0]["label"] == "yes"
    other = run(env, "eval", "sample", "--n", "4", "--out", "data/labels/second.csv")
    assert other.exit_code == 0 and Path("data/labels/second.csv").exists()


def test_eval_sample_skips_jobs_the_filter_would_drop(env: dict[str, Any]) -> None:
    seed(env, [post(1), post(2, title="Chef")])  # targets.yaml wants "engineer" roles
    run(env, "eval", "sample")
    ids = [x["job_id"] for x in csv.DictReader(Path("data/labels/to_label.csv").open())]
    assert ids == ["lever:acme:1"]
    run(env, "eval", "sample", "--include-filtered", "--force")  # unlabeled: --force replaces it
    assert len(list(csv.DictReader(Path("data/labels/to_label.csv").open()))) == 2


def test_eval_sample_with_nothing_fetched_says_so(env: dict[str, Any]) -> None:
    r = run(env, "eval", "sample")
    assert r.exit_code == 1 and "discover" in r.output


def _label_all(labels: list[str]) -> None:
    path = Path("data/labels/to_label.csv")
    rows = list(csv.DictReader(path.open()))
    for row, lab in zip(rows, labels, strict=False):
        row["label"] = lab
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def test_eval_run_reports_metrics_saves_json_and_records(env: dict[str, Any]) -> None:
    save_profile_to_db(env)
    seed(env, [post(i) for i in range(1, 5)])
    run(env, "eval", "sample", "--n", "4")
    _label_all(["yes", "yes", "yes", "no"])
    env["responder"] = good(levels=3)  # everything scores 100 -> 3 of 4 correct in the top-4
    r = run(env, "eval", "run", "--top-k", "4", "--record")
    assert "top-4 strict (yes only): 75%" in r.output and "PASS" in r.output
    assert "R-precision (k=3)" in r.output and "lift" in r.output
    assert "calibration" in r.output and "cost:" in r.output and "latency per job" in r.output
    assert list(Path("data/evals").glob("*.json"))
    assert "fallback" in Path("docs/eval_results.md").read_text()
    assert r.exit_code == 0


def test_eval_run_exit_code_3_when_acceptance_fails(env: dict[str, Any]) -> None:
    save_profile_to_db(env)
    seed(env, [post(i) for i in range(1, 5)])
    run(env, "eval", "sample", "--n", "4")
    _label_all(["no", "no", "yes", "yes"])  # equal scores rank by id, so the top 2 are both "no"
    r = run(env, "eval", "run", "--top-k", "2")
    assert r.exit_code == 3 and "FAIL" in r.output


def test_eval_run_both_skips_jev_without_a_key(env: dict[str, Any]) -> None:
    save_profile_to_db(env)
    seed(env, [post(1), post(2)])
    run(env, "eval", "sample", "--n", "2")
    _label_all(["yes", "no"])
    r = run(env, "eval", "run", "--backend", "both")
    assert "Skipping jev" in r.output and "== backend: fallback" in r.output
    assert env["backends"] == ["fallback", "jev"]


def test_eval_run_needs_labels(env: dict[str, Any]) -> None:
    save_profile_to_db(env)
    seed(env, [post(1)])
    run(env, "eval", "sample", "--n", "1")
    r = run(env, "eval", "run")
    assert r.exit_code == 1 and "No labels yet" in r.output
    assert run(env, "eval", "run", "--labels", "nope.csv").exit_code == 1


def test_eval_run_only_uses_a_fixed_cost_cap(env: dict[str, Any]) -> None:
    save_profile_to_db(env)
    seed(env, [post(i) for i in range(1, 4)])
    run(env, "eval", "sample", "--n", "3")
    _label_all(["yes", "yes", "yes"])
    r = run(env, "eval", "run", "--max-cost", "0.0015")  # each job costs 0.001
    assert "STOPPED at cost cap" in r.output


# ---- eval report formatting ----------------------------------------------------------------------


def _run_obj(rows_label: str = "yes") -> BackendRun:
    from applypilot.evals.metrics import EvalRow

    rows = [
        EvalRow(
            job_id=f"j{i}",
            label=rows_label,
            score=90,
            bucket="shortlist",
            confidence=0.9,
            cost_usd=0.001,
            latency_ms=120.0,
        )
        for i in range(4)
    ]
    return BackendRun(
        backend="fallback", models=["m"], rows=rows, metrics=compute_metrics(rows, 70, 4)
    )


def test_format_and_results_row_and_append(tmp_path: Path) -> None:
    r = _run_obj()
    text = format_run(r, 70)
    assert "PASS" in text and "100%" in text and "backend: fallback" in text
    assert passes_acceptance(r) is True
    assert (
        passes_acceptance(_run_obj("no")) is None
    )  # no yes labels: 70% is unreachable, no verdict
    assert results_row(r, 4, datetime(2026, 10, 25, 12, 0, tzinfo=UTC)).startswith(
        "| 2026-10-25 12:00 | fallback | m | 4/4 | 100%"
    )
    p = tmp_path / "res.md"
    append_results(p, [r], 4)
    append_results(p, [r], 4)
    assert p.read_text().count("| fallback |") == 2 and p.read_text().count("# Eval results") == 1


def test_json_output_is_valid_and_complete(env: dict[str, Any]) -> None:
    save_profile_to_db(env)
    seed(env, [post(1)])
    run(env, "eval", "sample", "--n", "1")
    _label_all(["yes"])
    run(env, "eval", "run", "--top-k", "1")
    data = json.loads(next(Path("data/evals").glob("*.json")).read_text())
    assert data[0]["backend"] == "fallback" and data[0]["metrics"]["n_scored"] == 1


def test_logs_go_to_a_file_not_the_terminal(env: dict[str, Any]) -> None:
    save_profile_to_db(env)
    seed(env, [post(1)])
    r = run(env, "score")
    assert '"event": "decision"' not in r.output  # terminal stays readable
    log = Path("data/logs/applypilot.jsonl").read_text()
    assert '"event": "decision"' in log and '"backend": "fallback"' in log


def test_discovery_closes_removed_postings_but_never_on_an_empty_answer(
    env: dict[str, Any],
) -> None:
    targets = Targets(companies=[Company(name="Acme", ats="lever", board="acme")])
    data: dict[str, Any] = {"acme": [post(1), post(2), post(3)]}

    def factory(c: Company) -> Any:
        return _Adapter(data[c.board])

    with session_scope(env["factory"]) as s:
        run_discovery(s, targets, factory=factory)
    data["acme"] = [post(1)]  # postings 2 and 3 were taken down
    with session_scope(env["factory"]) as s:
        rep = run_discovery(s, targets, factory=factory)
        assert rep.closed == 2
        assert {j.id: j.state for j in s.query(Job).all()} == {
            "lever:acme:1": "new", "lever:acme:2": "skipped", "lever:acme:3": "skipped",
        }  # fmt: skip
    data["acme"] = []  # an empty answer is a glitch until proven otherwise
    with session_scope(env["factory"]) as s:
        rep = run_discovery(s, targets, factory=factory)
        assert rep.closed == 0 and s.get(Job, "lever:acme:1").state == "new"  # type: ignore[union-attr]


def test_shortlist_rejects_a_bad_date_without_a_traceback(env: dict[str, Any]) -> None:
    r = run(env, "shortlist", "--date", "25/10/2026")
    assert r.exit_code == 2 and "YYYY-MM-DD" in r.output and "Traceback" not in r.output


def test_shortlist_for_an_empty_day_prints_zeros(env: dict[str, Any]) -> None:
    r = run(env, "shortlist", "--date", "2020-01-01")
    assert r.exit_code == 0 and "discovered 0" in r.output and "SHORTLISTED (0)" in r.output
