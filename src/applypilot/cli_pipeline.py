"""Pipeline commands: discover, score, shortlist, daily, and the scoring eval."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

import typer

from applypilot.cli_common import ConfigOpt, load, session_factory
from applypilot.core.config import ConfigError, LoadedConfig
from applypilot.core.costs import CostGuard, DbCostRecorder
from applypilot.core.db import session_scope
from applypilot.core.models import Job
from applypilot.discovery.dedupe import posting_from_job
from applypilot.discovery.filters import filter_posting
from applypilot.discovery.pipeline import run_discovery
from applypilot.discovery.targets import SearchCriteria, Targets, load_targets
from applypilot.evals.labels import (
    CSV_FIELDS,
    LabelFileError,
    read_jobs_snapshot,
    read_labels,
    sample_diverse,
    write_jobs_snapshot,
    write_to_label_csv,
)
from applypilot.evals.report import append_results, format_run, passes_acceptance
from applypilot.evals.runner import BackendRun, run_backend
from applypilot.llm.decision import DecisionClient, DecisionError
from applypilot.profile.fixed_answers import load_fixed_answers
from applypilot.profile.parser import load_draft, load_latest_profile
from applypilot.profile.schema import Profile
from applypilot.scoring.profile_summary import effective_profile
from applypilot.scoring.report import build_report, format_report
from applypilot.scoring.scorer import JobScorer, score_pending

eval_app = typer.Typer(
    no_args_is_help=True, help="Scoring eval against your labels (live, costs money)."
)


def _build_decisions(
    loaded: LoadedConfig,
    recorder: DbCostRecorder | None,
    forbidden: list[str],
    backend: str | None,
) -> DecisionClient:
    from applypilot.llm.stack import build_decisions

    return build_decisions(loaded, recorder, forbidden=forbidden, backend_override=backend)


def _targets(loaded: LoadedConfig, required: bool = True) -> Targets:
    path = loaded.data_dir / loaded.config.paths.targets_file
    try:
        return load_targets(path)
    except FileNotFoundError as exc:
        if required:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from exc
        return Targets()


def _profile(loaded: LoadedConfig, session_factory_: object, use_draft: bool) -> Profile:
    with session_scope(session_factory_) as s:  # type: ignore[arg-type]
        saved = load_latest_profile(s)
    if saved is not None:
        return saved
    draft = loaded.data_dir / "inbox" / "profile_draft.json"
    if use_draft and draft.exists():
        typer.echo("NOTE: using the unsaved profile draft (--use-draft).", err=True)
        return load_draft(draft).profile
    typer.echo(
        "No saved profile. Run `profile parse`, review, then `profile save --yes`.", err=True
    )
    raise typer.Exit(1)


def _forbidden(loaded: LoadedConfig) -> list[str]:
    fa = load_fixed_answers(loaded.data_dir / "fixed_answers.yaml")
    return [*fa.sensitive_values(), *loaded.secrets.values()]


def _make_scorer(
    loaded: LoadedConfig, factory: object, profile: Profile, search: SearchCriteria,
    backend: str | None, with_recorder: bool,
) -> JobScorer:  # fmt: skip
    cfg = loaded.config
    recorder = (
        DbCostRecorder(factory, CostGuard(cfg.daily_spend_cap_usd, cfg.per_job_token_budget))  # type: ignore[arg-type]
        if with_recorder
        else None
    )
    decisions = _build_decisions(loaded, recorder, _forbidden(loaded), backend)
    return JobScorer(
        decisions, effective_profile(profile, search), cfg.scoring, cfg.score_threshold
    )


def discover(config: Path = ConfigOpt) -> None:
    """Fetch every target board, dedupe by job id and apply the rule filter."""
    loaded = load(config)
    targets = _targets(loaded)
    with session_scope(session_factory(loaded)) as s:
        report = run_discovery(s, targets)
    for b in report.boards:
        status = f"ERROR {b.error}" if b.error else (
            f"{b.fetched} fetched, {b.new} new, {b.changed} changed, "
                f"{b.filtered_out} filtered out, {b.closed} closed"
        )  # fmt: skip
        typer.echo(f"  {b.company:20} {b.ats:10} {status}")
    typer.echo(
        f"New jobs: {report.new}, filtered out: {report.filtered_out}, closed: {report.closed}"
    )
    typer.echo(f"Board errors: {len(report.errors)}")


def _score(loaded: LoadedConfig, limit: int | None, use_draft: bool, backend: str | None) -> None:
    factory = session_factory(loaded)
    targets = _targets(loaded, required=False)
    profile = _profile(loaded, factory, use_draft)
    scorer = _make_scorer(loaded, factory, profile, targets.search, backend, with_recorder=True)
    with session_scope(factory) as s:
        res = score_pending(s, scorer, limit)
    typer.echo(
        f"Scored {res.scored}: shortlisted {res.shortlisted}, uncertain {res.uncertain}, "
        f"rejected {res.rejected}; failed {len(res.failed)}; cost ${res.cost_usd:.4f}"
    )
    if res.stopped_by_cap:
        typer.echo("STOPPED: daily spend cap or per-job token budget reached.", err=True)


def score(
    limit: int = typer.Option(None, help="Score at most this many new jobs"),
    use_draft: bool = typer.Option(False, "--use-draft", help="Use the unsaved profile draft"),
    backend: str = typer.Option(None, help="Force fallback or jev"),
    config: Path = ConfigOpt,
) -> None:
    """Score every new job with the decision tier."""
    _score(load(config), limit, use_draft, backend)


def _shortlist(loaded: LoadedConfig, day: date, limit: int | None, save: bool) -> None:
    with session_scope(session_factory(loaded)) as s:
        report = build_report(s, day)
    text = format_report(report, limit)
    typer.echo(text)
    if save:
        out = loaded.data_dir / "reports" / f"shortlist_{day.isoformat()}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
        typer.echo(f"\nSaved {out}")


def shortlist(
    day: str = typer.Option(None, "--date", help="YYYY-MM-DD (default: today, UTC)"),
    limit: int = typer.Option(None, help="Show at most this many per section"),
    save: bool = typer.Option(False, "--save", help="Also write data/reports/shortlist_<date>.md"),
    config: Path = ConfigOpt,
) -> None:
    """Show the day's shortlisted and uncertain jobs with reasons."""
    try:
        d = date.fromisoformat(day) if day else datetime.now(UTC).date()
    except ValueError as exc:
        raise typer.BadParameter(f"--date must be YYYY-MM-DD, got {day!r}") from exc
    _shortlist(load(config), d, limit, save)


def daily(
    limit: int = typer.Option(None, help="Score at most this many new jobs"),
    use_draft: bool = typer.Option(False, "--use-draft"),
    config: Path = ConfigOpt,
) -> None:
    """discover, then score, then print the shortlist."""
    loaded = load(config)
    discover(config)
    _score(loaded, limit, use_draft, None)
    _shortlist(loaded, datetime.now(UTC).date(), None, True)


# ---- eval ---------------------------------------------------------------------------------------


def _label_paths(loaded: LoadedConfig, labels: Path | None) -> tuple[Path, Path]:
    csv_path = labels or loaded.data_dir / "labels" / "to_label.csv"
    return csv_path, csv_path.parent / "jobs.jsonl"


@eval_app.command("sample")
def eval_sample(
    n: int = typer.Option(50, help="How many jobs to sample"),
    seed: int = typer.Option(7),
    include_filtered: bool = typer.Option(False, help="Also sample jobs the rule filter drops"),
    force: bool = typer.Option(False, help="Overwrite an existing file that already has labels"),
    config: Path = ConfigOpt,
) -> None:
    """Sample diverse fetched jobs into data/labels/to_label.csv for you to label."""
    loaded = load(config)
    criteria = _targets(loaded, required=False).search
    csv_path, snap = _label_paths(loaded, None)
    if csv_path.exists() and not force:
        try:
            done, _blank = read_labels(csv_path)
        except LabelFileError:
            done = []
        if done:
            typer.echo(
                f"{csv_path} already has {len(done)} labels; use --force to overwrite.", err=True
            )
            raise typer.Exit(1)
    now = datetime.now(UTC)
    with session_scope(session_factory(loaded)) as s:
        postings = [posting_from_job(j) for j in s.query(Job).all()]
    if not include_filtered:
        postings = [p for p in postings if filter_posting(p, criteria, now).keep]
    if not postings:
        typer.echo("No fetched jobs to sample. Run `applypilot discover` first.", err=True)
        raise typer.Exit(1)
    picked = sample_diverse(postings, n, seed)
    write_to_label_csv(csv_path, picked)
    write_jobs_snapshot(snap, picked)
    companies = len({p.company for p in picked})
    typer.echo(f"Wrote {len(picked)} jobs from {companies} companies to {csv_path}")
    typer.echo(f"Fill the `label` column with yes / no / maybe (columns: {', '.join(CSV_FIELDS)}).")


@eval_app.command("run")
def eval_run(
    backend: Literal["fallback", "jev", "both"] = typer.Option("fallback"),
    labels: Path = typer.Option(None, help="Labeled CSV (default data/labels/to_label.csv)"),
    max_cost: float = typer.Option(
        1.0, help="Stop a backend once its eval spend reaches this (USD)"
    ),
    top_k: int = typer.Option(20),
    use_draft: bool = typer.Option(False, "--use-draft", help="Use the unsaved profile draft"),
    record: bool = typer.Option(
        False, "--record", help="Append the result to docs/eval_results.md"
    ),
    config: Path = ConfigOpt,
) -> None:
    """Score your labeled jobs and report agreement, cost, latency and calibration per backend."""
    loaded = load(config)
    csv_path, snap = _label_paths(loaded, labels)
    try:
        labeled, blank = read_labels(csv_path)
        jobs = read_jobs_snapshot(snap)
    except (OSError, LabelFileError) as exc:
        typer.echo(f"Cannot read the labeled set: {exc}", err=True)
        raise typer.Exit(1) from exc
    if not labeled:
        typer.echo(f"No labels yet in {csv_path} ({blank} rows blank).", err=True)
        raise typer.Exit(1)
    if blank:
        typer.echo(
            f"NOTE: {blank} rows are unlabeled and ignored; {len(labeled)} labeled.", err=True
        )
    factory = session_factory(loaded)
    profile = _profile(loaded, factory, use_draft)
    search = _targets(loaded, required=False).search
    cfg = loaded.config
    runs: list[BackendRun] = []
    for name in ("fallback", "jev") if backend == "both" else (backend,):
        try:
            scorer = _make_scorer(loaded, factory, profile, search, name, with_recorder=False)
        except ConfigError as exc:
            typer.echo(f"Skipping {name}: {exc}", err=True)
            continue
        except DecisionError as exc:
            typer.echo(f"Skipping {name}: {exc}", err=True)
            continue

        def progress(i: int, total: int, label: str = name) -> None:
            typer.echo(f"\r{label}: {i}/{total}", nl=False)

        run = run_backend(
            name, scorer, jobs, labeled, cfg.score_threshold, max_cost, top_k, progress=progress
        )
        typer.echo("")
        typer.echo(format_run(run, cfg.score_threshold))
        runs.append(run)
    if not runs:
        raise typer.Exit(1)
    out = loaded.data_dir / "evals" / f"{datetime.now(UTC):%Y%m%dT%H%M%S}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps([r.model_dump() for r in runs], indent=1), encoding="utf-8")
    typer.echo(f"\nSaved {out}")
    if record:
        append_results(loaded.base_dir / "docs" / "eval_results.md", runs, len(labeled))
        typer.echo(f"Appended to {loaded.base_dir / 'docs' / 'eval_results.md'}")
    verdicts = [passes_acceptance(r) for r in runs]
    if any(v is False for v in verdicts):
        raise typer.Exit(3)
