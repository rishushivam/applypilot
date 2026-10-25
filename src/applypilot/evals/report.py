"""Human-readable eval output and the results log."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from applypilot.evals.metrics import Metrics
from applypilot.evals.runner import BackendRun

ACCEPTANCE_TOP_K = 0.70
A3_MIN_YES = 25  # amendment A3 needs a pool with at least this many yes labels
A3_R_PRECISION = 0.70
A3_MARGIN = 0.10  # R-precision must beat the base rate by at least 10 percentage points


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.0f}%"


def _gain(m: Metrics) -> str:
    if m.r_precision is None or m.base_rate is None:
        return "n/a"
    return f"{(m.r_precision - m.base_rate) * 100:+.0f} points"


def _num(x: float | None, fmt: str) -> str:
    return "n/a" if x is None else format(x, fmt)


def acceptance(run: BackendRun) -> tuple[str, bool | None]:
    """Which criterion applies to this run and whether it passes.

    A3 (docs/spec_amendments.md): R-precision >= 70% AND R-precision beats the base rate by at least
    10 percentage points, on a pool with >= 25 yes labels. Lift is reported but is not the test: when
    most jobs are yes the best possible lift is small (a 68% base rate caps it at 1.47x).
    Below 25 yes labels the original spec criterion (strict top-20 >= 70%) applies, but only if 70%
    is reachable (at least 14 yes labels); otherwise there is no valid verdict. If the base rate is
    so high that beating it by 10 points is impossible, there is no verdict either.
    """
    m = run.metrics
    if m.n_yes >= A3_MIN_YES:
        if m.r_precision is None or m.base_rate is None:
            return "A3", None
        if 1.0 - m.base_rate < A3_MARGIN:
            return "none (base rate too high to measure)", None
        beats = m.r_precision - m.base_rate >= A3_MARGIN - 1e-9
        return "A3", m.r_precision >= A3_R_PRECISION and beats
    if m.n_yes * 1.0 >= ACCEPTANCE_TOP_K * m.top_k and m.top_k_strict is not None:
        return "spec top-20", m.top_k_strict >= ACCEPTANCE_TOP_K
    return "none (too few yes labels)", None


def passes_acceptance(run: BackendRun) -> bool | None:
    return acceptance(run)[1]


def _scored_label(run: BackendRun) -> str:
    n, total = run.metrics.n_scored, run.total_labeled or run.metrics.n_scored
    return f"{n}/{total}" if n >= total else f"partial: {n}/{total}"


def format_run(run: BackendRun, threshold: int) -> str:
    m = run.metrics
    name, verdict = acceptance(run)
    word = {True: "PASS", False: "FAIL", None: "n/a"}[verdict]
    lines = [
        f"== backend: {run.backend}  models: {', '.join(run.models) or 'n/a'} ==",
        f"scored {_scored_label(run)} ({m.n_yes_no} yes/no, {m.n_maybe} maybe; {m.n_yes} yes), errors {m.errors}"
        + (f", {run.cached} from cache" if run.cached else "")
        + (", STOPPED at cost cap" if run.stopped_by_cost_cap else ""),
    ]
    if run.stopped_by_daily_cap:
        lines.append(
            f"!! {run.daily_cap_message}. Resume tomorrow with --resume (cached jobs are free)."
        )
    lines += [
        f"acceptance [{name}]: {word}",
        f"base rate {_pct(m.base_rate)} (a random ranking scores this)   maximum possible lift {_num(m.max_lift, '.2f')}x",
        f"R-precision (k={m.n_yes}): {_pct(m.r_precision)}   lift {_num(m.lift, '.2f')}x   "
        f"gain over base rate {_gain(m)}   [A3: R-precision >= 70% and >= +10 points over the base rate, "
        f">= {A3_MIN_YES} yes labels]",
        f"precision@10 {_pct(m.precision_at_10)}   recall@10 {_pct(m.recall_at_10)}   recall@20 {_pct(m.recall_at_20)}",
        f"top-{m.top_k} strict (yes only): {_pct(m.top_k_strict)}   lenient (yes or maybe): {_pct(m.top_k_lenient)}",
        f"agreement on decided jobs: {_pct(m.agreement_decided)} (coverage {_pct(m.coverage)}); "
        f"uncertain counted wrong: {_pct(m.agreement_all)}; plain score>={threshold}: {_pct(m.accuracy_threshold)}",
        f"cost: ${m.cost_total:.4f} total, ${_num(m.cost_per_job, '.5f')} per scored job; paid this run ${run.spent_usd:.4f}",
        f"latency per job: p50 {_num(m.latency_p50_ms, '.0f')} ms, p95 {_num(m.latency_p95_ms, '.0f')} ms",
        f"fell back to the LLM backend on {m.fell_back} job(s)",
        *(
            ["why jobs were not decided (a job can have several causes):"]
            + [
                f"   {n:3d}  {why}"
                for why, n in sorted(run.uncertain_causes.items(), key=lambda kv: -kv[1])
            ]
            if run.uncertain_causes
            else []
        ),
        "calibration (decision confidence -> accuracy of the score>=threshold call):",
    ]
    for b in m.calibration:
        lines.append(f"   {b.lo:.2f}-{b.hi:.2f}: n={b.n:3d} accuracy {_pct(b.accuracy)}")
    mono = {
        True: "yes",
        False: "NO (higher confidence is not more accurate)",
        None: "too little data",
    }
    lines.append(f"   accuracy rises with confidence: {mono[m.calibration_monotonic]}")
    lines += [f"   ! {e}" for e in run.errors[:5]]
    if len(run.errors) > 5:
        lines.append(f"   ... and {len(run.errors) - 5} more (full text in the saved JSON)")
    return "\n".join(lines)


def results_row(run: BackendRun, labeled: int, when: datetime | None = None) -> str:
    m = run.metrics
    when = when or datetime.now(UTC)
    mono = "yes" if m.calibration_monotonic else "no" if m.calibration_monotonic is False else "n/a"
    return (
        f"| {when:%Y-%m-%d %H:%M} | {run.backend} | {', '.join(run.models)} | {_scored_label(run)} | "
        f"{_pct(m.top_k_strict)} | {m.n_yes} | {_pct(m.base_rate)} | {_pct(m.r_precision)} | "
        f"{_num(m.lift, '.2f')}x of {_num(m.max_lift, '.2f')}x | "
        f"{_pct(m.agreement_decided)} | {_pct(m.coverage)} | ${_num(m.cost_per_job, '.5f')} | "
        f"{_num(m.latency_p50_ms, '.0f')} ms | {mono} |"
    )


RESULTS_HEADER = (
    "| when (UTC) | backend | model(s) | scored | top-20 yes | yes labels | base rate | R-precision | lift (max) | "
    "agreement (decided) | coverage | cost/job | p50 latency | calibration rises |\n"
    "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|\n"
)


def append_results(path: Path, runs: list[BackendRun], labeled: int) -> int:
    """Append one row per run that scored something. Returns how many rows were written.

    A run with 0 scored jobs writes nothing; a partial run is labelled "partial: N/M".
    """
    useful = [r for r in runs if r.metrics.n_scored > 0 and r.models]
    if not useful:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (
        path.read_text(encoding="utf-8")
        if path.exists()
        else "# Eval results (scoring, live runs)\n"
    )
    if RESULTS_HEADER.splitlines()[0] not in text:  # new columns: start a new table block
        text += ("" if text.endswith("\n\n") else "\n") + RESULTS_HEADER
    for run in useful:
        text += results_row(run, labeled) + "\n"
    path.write_text(text, encoding="utf-8")
    return len(useful)
