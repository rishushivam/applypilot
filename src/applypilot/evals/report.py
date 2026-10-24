"""Human-readable eval output and the results log."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from applypilot.evals.runner import BackendRun

ACCEPTANCE_TOP_K = 0.70


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.0f}%"


def _num(x: float | None, fmt: str) -> str:
    return "n/a" if x is None else format(x, fmt)


def passes_acceptance(run: BackendRun) -> bool | None:
    v = run.metrics.top_k_strict
    return None if v is None else v >= ACCEPTANCE_TOP_K


def format_run(run: BackendRun, threshold: int) -> str:
    m = run.metrics
    verdict = passes_acceptance(run)
    word = {True: "PASS", False: "FAIL", None: "n/a"}[verdict]
    lines = [
        f"== backend: {run.backend}  models: {', '.join(run.models) or 'n/a'} ==",
        f"scored {m.n_scored} ({m.n_yes_no} yes/no, {m.n_maybe} maybe), errors {m.errors}"
        + (", STOPPED at cost cap" if run.stopped_by_cost_cap else ""),
        f"top-{m.top_k} agreement (yes only): {_pct(m.top_k_strict)}   [acceptance >= 70%: {word}]",
        f"top-{m.top_k} lenient (yes or maybe): {_pct(m.top_k_lenient)}   recall of your yes in top-{m.top_k}: {_pct(m.recall_in_top_k)}",
        f"agreement on decided jobs: {_pct(m.agreement_decided)} (coverage {_pct(m.coverage)}); "
        f"uncertain counted wrong: {_pct(m.agreement_all)}; plain score>={threshold}: {_pct(m.accuracy_threshold)}",
        f"cost: ${m.cost_total:.4f} total, ${_num(m.cost_per_job, '.5f')} per scored job",
        f"latency per job: p50 {_num(m.latency_p50_ms, '.0f')} ms, p95 {_num(m.latency_p95_ms, '.0f')} ms",
        f"fell back to the LLM backend on {m.fell_back} job(s)",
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
    return "\n".join(lines)


def results_row(run: BackendRun, labeled: int, when: datetime | None = None) -> str:
    m = run.metrics
    when = when or datetime.now(UTC)
    return (
        f"| {when:%Y-%m-%d %H:%M} | {run.backend} | {', '.join(run.models)} | {m.n_scored}/{labeled} | "
        f"{_pct(m.top_k_strict)} | {_pct(m.agreement_decided)} | {_pct(m.coverage)} | "
        f"${_num(m.cost_per_job, '.5f')} | {_num(m.latency_p50_ms, '.0f')} ms | "
        f"{'yes' if m.calibration_monotonic else 'no' if m.calibration_monotonic is False else 'n/a'} |"
    )


RESULTS_HEADER = (
    "| when (UTC) | backend | model(s) | scored/labeled | top-20 yes | agreement (decided) | coverage | "
    "cost/job | p50 latency | calibration rises |\n|---|---|---|---|---|---|---|---|---|---|\n"
)


def append_results(path: Path, runs: list[BackendRun], labeled: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text("# Eval results (scoring, live runs)\n\n" + RESULTS_HEADER)
    with path.open("a", encoding="utf-8") as fh:
        for run in runs:
            fh.write(results_row(run, labeled) + "\n")
