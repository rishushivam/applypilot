"""Run the scorer over the labeled jobs for one backend and collect per-job results."""

from __future__ import annotations

from collections.abc import Callable

from pydantic import BaseModel

from applypilot.core.costs import CostCapExceeded
from applypilot.discovery.base import JobPosting
from applypilot.evals.labels import LabeledJob
from applypilot.evals.metrics import EvalRow, Metrics, compute_metrics
from applypilot.llm.decision import DecisionUnavailable
from applypilot.scoring.scorer import JobScorer


class BackendRun(BaseModel):
    backend: str
    models: list[str]
    rows: list[EvalRow]
    metrics: Metrics
    errors: list[str] = []
    stopped_by_cost_cap: bool = False


def run_backend(
    name: str,
    scorer: JobScorer,
    jobs: dict[str, JobPosting],
    labels: list[LabeledJob],
    threshold: int,
    max_cost_usd: float,
    top_k: int = 20,
    progress: Callable[[int, int], None] | None = None,
) -> BackendRun:
    rows: list[EvalRow] = []
    errors: list[str] = []
    models: set[str] = set()
    spent = 0.0
    stopped = False
    todo = [lb for lb in labels if lb.job_id in jobs]
    for i, lb in enumerate(todo, start=1):
        if spent >= max_cost_usd:
            stopped = True
            break
        try:
            r = scorer.score(jobs[lb.job_id], lb.job_id)
        except DecisionUnavailable as exc:
            errors.append(f"{lb.job_id}: {str(exc)[:120]}")
            continue
        except CostCapExceeded:
            stopped = True
            break
        spent += r.cost_usd
        models.add(r.model)
        rows.append(
            EvalRow(
                job_id=lb.job_id,
                label=lb.label,
                score=r.score,
                bucket=r.bucket,
                confidence=r.confidence,
                cost_usd=r.cost_usd,
                latency_ms=r.latency_ms,
                fell_back=r.fell_back,
            )  # fmt: skip
        )
        if progress:
            progress(i, len(todo))
    missing = [lb.job_id for lb in labels if lb.job_id not in jobs]
    errors += [f"{j}: not in jobs.jsonl snapshot" for j in missing]
    return BackendRun(
        backend=name,
        models=sorted(models),
        rows=rows,
        metrics=compute_metrics(rows, threshold, top_k, errors=len(errors)),
        errors=errors,
        stopped_by_cost_cap=stopped,
    )
