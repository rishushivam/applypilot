"""Pipeline commands: discover, score, shortlist, daily, and the scoring eval."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import typer

from applypilot.apply.report import in_progress_lines
from applypilot.apply.service import reconcile_stale
from applypilot.cli_common import ConfigOpt, DataDirOpt, load, session_factory, where
from applypilot.core.config import Config, ConfigError, LoadedConfig
from applypilot.core.costs import CostGuard, DbCostRecorder
from applypilot.core.db import session_scope
from applypilot.core.models import Job
from applypilot.discovery.base import JobPosting
from applypilot.discovery.dedupe import posting_from_job, refilter_new
from applypilot.discovery.filters import filter_posting
from applypilot.discovery.pipeline import matches_only, run_discovery
from applypilot.discovery.targets import SearchCriteria, Targets, TargetsError, load_targets
from applypilot.evals.cache import ScoreCache, make_key
from applypilot.evals.labels import (
    CSV_FIELDS,
    LabelFileError,
    has_labels,
    read_jobs_snapshot,
    read_labels,
    sample_diverse,
    snapshot_path,
    write_jobs_snapshot,
    write_to_label_csv,
)
from applypilot.evals.pool import scored_pool
from applypilot.evals.report import append_results, format_run, passes_acceptance
from applypilot.evals.runner import BackendRun, run_backend
from applypilot.evals.split import is_india, subset_run
from applypilot.evals.suggest import suggest
from applypilot.llm.decision import DecisionClient, DecisionError
from applypilot.profile.fixed_answers import FixedAnswers, load_fixed_answers
from applypilot.profile.parser import load_draft, load_latest_profile
from applypilot.profile.schema import Profile
from applypilot.scoring.profile_summary import effective_profile, profile_summary
from applypilot.scoring.report import build_report, format_report
from applypilot.scoring.rescore import format_moves, rescore_skipped
from applypilot.scoring.scorer import JobScorer, rubric_version, score_pending

eval_app = typer.Typer(
    no_args_is_help=True, help="Scoring eval against your labels (live, costs money)."
)


def _build_decisions(
    loaded: LoadedConfig,
    recorder: DbCostRecorder | None,
    forbidden: dict[str, str],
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
            typer.echo(f"{exc}\n{where(loaded)}", err=True)
            raise typer.Exit(1) from exc
        return Targets()
    except TargetsError as exc:  # the file exists but is unusable: say what to fix, no traceback
        typer.echo(f"{path} cannot be used: {exc}", err=True)
        raise typer.Exit(1) from exc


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


def forbidden_values(
    fixed: FixedAnswers, secrets: list[str], disclosed: str
) -> tuple[dict[str, str], list[str]]:
    """Values that must never reach a model, keyed by NAME for error messages.

    A fixed answer whose value already appears in `disclosed` (the profile text we send on purpose,
    for example a company name that is both an answer and an employer in the profile) is not
    blocked: the request cannot reveal more than the profile already does. Returns the guarded
    values and the key names that were exempted (names only, never values).
    """
    guarded: dict[str, str] = {}
    exempt: list[str] = []
    low = disclosed.lower()
    for key in list(fixed.keys()):  # FixedAnswers.keys() is a method, not a dict view
        value = fixed.get(key)
        if not value:
            continue
        if value.lower() in low:
            exempt.append(key)
        else:
            guarded[key] = value
    for i, secret in enumerate(secrets):
        guarded[f"secret #{i + 1}"] = secret
    return guarded, exempt


def _forbidden(loaded: LoadedConfig, disclosed: str = "") -> dict[str, str]:
    fa = load_fixed_answers(loaded.data_dir / "fixed_answers.yaml")
    guarded, exempt = forbidden_values(fa, loaded.secrets.values(), disclosed)
    if exempt:
        typer.echo(
            "NOTE: these fixed answers also appear in your profile text, which is sent by design, "
            f"so they are not blocked: {', '.join(exempt)}",
            err=True,
        )
    return guarded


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
    effective = effective_profile(profile, search)
    disclosed = json.dumps(profile_summary(effective, date.today()), ensure_ascii=False)
    decisions = _build_decisions(loaded, recorder, _forbidden(loaded, disclosed), backend)
    return JobScorer(decisions, effective, cfg.scoring, cfg.score_threshold)


def discover(
    only: list[str] = typer.Option(
        [], "--only", help="Only this board: its company name or ats:board:region (repeatable)"
    ),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Fetch every enabled target board, dedupe by job id and apply the rule filter."""
    loaded = load(config, data_dir)
    targets = _targets(loaded)
    if only and not any(matches_only(c, only) and c.enabled for c in targets.companies):
        typer.echo(f"No enabled company matches {', '.join(only)}.", err=True)
        raise typer.Exit(1)
    with session_scope(session_factory(loaded)) as s:
        scope: dict[str, Any] = {"only": only} if only else {}  # default call shape unchanged
        report = run_discovery(s, targets, **scope)
    for b in report.boards:
        status = f"ERROR {b.error}" if b.error else (
            f"{b.fetched} fetched, {b.new} new, {b.changed} changed, "
                f"{b.filtered_out} filtered out, {b.closed} closed"
        )  # fmt: skip
        typer.echo(f"  {b.company:20} {b.ats:10} {status}")
    typer.echo(
        f"New jobs: {report.new}, filtered out: {report.filtered_out}, "
        f"repeats skipped: {report.duplicates}, closed: {report.closed}"
    )
    typer.echo(f"Board errors: {len(report.errors)}")


def refilter(config: Path = ConfigOpt, data_dir: Path | None = DataDirOpt) -> None:
    """Re-apply the rule filter to jobs still `new` and skip the ones that no longer pass."""
    loaded = load(config, data_dir)
    targets = _targets(loaded)
    with session_scope(session_factory(loaded)) as s:
        dropped = refilter_new(s, targets.search)
    reasons = Counter(r.split(":")[0] for rs in dropped.values() for r in rs)
    typer.echo(f"Skipped {len(dropped)} job(s) that no longer pass the filter.")
    for why, n in reasons.most_common():
        typer.echo(f"  {n:4d}  {why}")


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
    if res.stopped_by_daily_cap:
        typer.echo(
            f"STOPPED: {res.daily_cap_message}. Run again after the provider quota resets.",
            err=True,
        )


def score(
    limit: int = typer.Option(None, help="Score at most this many new jobs"),
    use_draft: bool = typer.Option(False, "--use-draft", help="Use the unsaved profile draft"),
    backend: str = typer.Option(None, help="Force fallback or jev"),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Score every new job with the decision tier."""
    _score(load(config, data_dir), limit, use_draft, backend)


def _shortlist(loaded: LoadedConfig, day: date, limit: int | None, save: bool) -> None:
    with session_scope(session_factory(loaded)) as s:
        reconcile_stale(s)  # a process that died mid-fill or mid-submit is parked, not hidden
        report = build_report(s, day)
        waiting = in_progress_lines(s)
    text = format_report(report, limit)
    if waiting:
        text += "\n\n" + "\n".join(waiting)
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
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Show the day's shortlisted and uncertain jobs with reasons."""
    try:
        d = date.fromisoformat(day) if day else datetime.now(UTC).date()
    except ValueError as exc:
        raise typer.BadParameter(f"--date must be YYYY-MM-DD, got {day!r}") from exc
    _shortlist(load(config, data_dir), d, limit, save)


def daily(
    limit: int = typer.Option(None, help="Score at most this many new jobs"),
    use_draft: bool = typer.Option(False, "--use-draft"),
    only: list[str] = typer.Option(
        [], "--only", help="Only this board: its company name or ats:board:region (repeatable)"
    ),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """discover, then score, then print the shortlist."""
    loaded = load(config, data_dir)
    discover(only, config, data_dir)
    _score(loaded, limit, use_draft, None)
    _shortlist(loaded, datetime.now(UTC).date(), None, True)


# ---- eval ---------------------------------------------------------------------------------------


def _label_paths(loaded: LoadedConfig, labels: Path | None) -> tuple[Path, Path]:
    csv_path = labels or loaded.data_dir / "labels" / "to_label.csv"
    return csv_path, snapshot_path(csv_path, must_exist=True)


def config_fingerprint(cfg: Config, backend: str) -> str:
    """Everything outside the posting and profile that can change a score or its bucket."""
    tier = cfg.tiers.score
    raw = json.dumps(
        {
            "backend": backend,
            "scoring": cfg.scoring.model_dump(),
            "threshold": cfg.score_threshold,
            "thresholds": cfg.decision.thresholds.model_dump(),
            "model": tier.model,
            "extra": tier.extra_params,
            "temperature": tier.temperature,
            "native": tier.capabilities.structured_output,
            "jev": cfg.decision.jev.model,
        },
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


@eval_app.command("sample")
def eval_sample(
    n: int = typer.Option(50, help="How many jobs to sample"),
    seed: int = typer.Option(7),
    include_filtered: bool = typer.Option(False, help="Also sample jobs the rule filter drops"),
    from_scores: bool = typer.Option(
        False,
        "--from-scores",
        help="Draw from ALL jobs already scored in the database (any bucket)",
    ),
    suggest_labels: bool = typer.Option(
        None,
        "--suggest/--no-suggest",
        help="Add a rule-based `suggested` column (default: on with --from-scores)",
    ),
    out: Path = typer.Option(None, "--out", help="Where to write the sheet"),
    force: bool = typer.Option(
        False, help="Overwrite an existing UNLABELED sheet (a labeled sheet is never overwritten)"
    ),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Sample jobs into a label sheet (default data/labels/to_label.csv) for you to label."""
    loaded = load(config, data_dir)
    criteria = _targets(loaded, required=False).search
    default_name = "to_label_v2.csv" if from_scores else "to_label.csv"
    csv_path = out or loaded.data_dir / "labels" / default_name
    snap = snapshot_path(csv_path)
    if csv_path.exists() and has_labels(csv_path):
        labeled, _blank = read_labels(csv_path)
        typer.echo(
            f"{csv_path} already has {len(labeled)} labels and is never overwritten, "
            "not even with --force. Pass --out to write a new sheet.",
            err=True,
        )
        raise typer.Exit(1)
    if csv_path.exists() and not force:
        typer.echo(f"{csv_path} exists (no labels yet); pass --force to replace it.", err=True)
        raise typer.Exit(1)
    now = datetime.now(UTC)
    with session_scope(session_factory(loaded)) as s:
        if from_scores:
            postings = scored_pool(s)
        else:
            postings = [posting_from_job(j) for j in s.query(Job).all()]
            if not include_filtered:
                postings = [p for p in postings if filter_posting(p, criteria, now).keep]
    if not postings:
        hint = (
            "Run `applypilot discover` and `applypilot score` first."
            if from_scores
            else "Run `applypilot discover` first."
        )
        typer.echo(f"No jobs to sample. {hint}", err=True)
        raise typer.Exit(1)
    picked = sample_diverse(postings, n, seed)
    use_suggest = from_scores if suggest_labels is None else suggest_labels
    suggestions = (
        {p.id: f"{lab}: {why}" for p in picked for lab, why in [suggest(p)]}
        if use_suggest
        else None
    )
    write_to_label_csv(csv_path, picked, suggestions)
    write_jobs_snapshot(snap, picked)
    companies = len({p.company for p in picked})
    typer.echo(
        f"Wrote {len(picked)} of {len(postings)} jobs from {companies} companies to {csv_path}"
    )
    if suggestions:
        counts = Counter(v.split(":")[0] for v in suggestions.values())
        typer.echo(f"Suggested (rule-based, the eval ignores it): {dict(counts)}")
    typer.echo(f"Fill the `label` column with yes / no / maybe (columns: {', '.join(CSV_FIELDS)}).")


@eval_app.command("run")
def eval_run(
    backend: Literal["fallback", "jev", "both"] = typer.Option("fallback"),
    labels: Path = typer.Option(None, help="Labeled CSV (default data/labels/to_label.csv)"),
    max_cost: float = typer.Option(
        1.0, help="Stop a backend once its eval spend reaches this (USD)"
    ),
    top_k: int = typer.Option(20),
    resume: bool = typer.Option(
        False,
        "--resume",
        help="Reuse scores already paid for (data/evals/cache); never score twice",
    ),
    use_draft: bool = typer.Option(False, "--use-draft", help="Use the unsaved profile draft"),
    record: bool = typer.Option(
        False, "--record", help="Append the result to docs/eval_results.md"
    ),
    india_split: bool = typer.Option(
        True, "--india-split/--no-india-split", help="Also print India-only and non-India subsets"
    ),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Score your labeled jobs and report agreement, cost, latency and calibration per backend."""
    loaded = load(config, data_dir)
    csv_path, snap = _label_paths(loaded, labels)
    try:
        labeled, blank = read_labels(csv_path)
        jobs = read_jobs_snapshot(snap)
    except (OSError, LabelFileError) as exc:
        typer.echo(f"Cannot read the labeled set: {exc}\n{where(loaded)}", err=True)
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
    cache = ScoreCache(loaded.data_dir / "evals" / "cache")
    version = rubric_version()
    runs: list[BackendRun] = []
    for name in ("fallback", "jev") if backend == "both" else (backend,):
        try:
            scorer = _make_scorer(loaded, factory, profile, search, name, with_recorder=False)
        except (ConfigError, DecisionError) as exc:
            typer.echo(f"Skipping {name}: {exc}", err=True)
            continue
        model = cfg.decision.jev.model if name == "jev" else cfg.tiers.score.model
        fingerprint = config_fingerprint(cfg, name)

        def key_fn(
            p: JobPosting,
            _n: str = name,
            _m: str = model,
            _s: JobScorer = scorer,
            _f: str = fingerprint,
        ) -> str:
            return make_key(p.content_hash, _n, _m, version, _s.profile_fingerprint, _f)

        def progress(i: int, total: int, label: str = name) -> None:
            typer.echo(f"\r{label}: {i}/{total}", nl=False)

        run = run_backend(
            name, scorer, jobs, labeled, cfg.score_threshold, max_cost, top_k,
            progress=progress, cache=cache, key_fn=key_fn, resume=resume,
        )  # fmt: skip
        typer.echo("")
        typer.echo(format_run(run, cfg.score_threshold))
        if india_split and run.rows:
            for label, keep in (
                ("India only", is_india),
                ("non-India", lambda loc: not is_india(loc)),
            ):
                sub = subset_run(
                    run, jobs, keep, label, cfg.score_threshold, cfg.scoring.uncertain_margin, top_k
                )
                typer.echo("")
                typer.echo(format_run(sub, cfg.score_threshold))
        runs.append(run)
    if not runs:
        raise typer.Exit(1)
    out = loaded.data_dir / "evals" / f"{datetime.now(UTC):%Y%m%dT%H%M%S}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps([r.model_dump() for r in runs], indent=1), encoding="utf-8")
    typer.echo(f"\nSaved {out}")
    if record:
        results = loaded.base_dir / "docs" / "eval_results.md"
        written = append_results(results, runs, len(labeled))
        typer.echo(
            f"Recorded {written} row(s) in {results}"
            if written
            else "Nothing recorded: no job was scored."
        )
    if any(passes_acceptance(r) is False for r in runs):
        raise typer.Exit(3)
    if any(r.stopped_by_daily_cap for r in runs):
        raise typer.Exit(4)  # incomplete: run again tomorrow with --resume


def rescore(
    state: str = typer.Option("skipped", "--state", help="Only `skipped` is supported"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would move; change nothing"),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Re-judge skipped jobs from their saved dimension results with the CURRENT weights. No model."""
    if state != "skipped":
        raise typer.BadParameter("only --state skipped is supported")
    loaded = load(config, data_dir)
    with session_scope(session_factory(loaded)) as s:
        moves = rescore_skipped(s, loaded.config.scoring, loaded.config.score_threshold, dry_run)
    typer.echo(format_moves(moves, dry_run))


def unskip(
    job_id: str = typer.Argument(..., help="Job id (or a unique part of it)"),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Bring a skipped job back (to shortlisted) so it can be applied to."""
    from applypilot.cli_tailor import _resolve_job
    from applypilot.core.states import IllegalTransition, JobState, transition

    loaded = load(config, data_dir)
    with session_scope(session_factory(loaded)) as s:
        jid = _resolve_job(s, job_id)
        try:
            transition(s, jid, JobState.SHORTLISTED, "user", note="unskipped by you")
        except IllegalTransition as exc:
            typer.echo(f"Refused: {exc}", err=True)
            raise typer.Exit(2) from exc
    typer.echo(f"{jid} is shortlisted again.")
