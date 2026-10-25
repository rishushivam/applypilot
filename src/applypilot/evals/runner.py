"""Run the scorer over the labeled jobs for one backend and collect per-job results."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable

from pydantic import BaseModel

from applypilot.core.costs import CostCapExceeded
from applypilot.discovery.base import JobPosting
from applypilot.evals.cache import ScoreCache
from applypilot.evals.labels import LabeledJob
from applypilot.evals.metrics import EvalRow, Metrics, compute_metrics
from applypilot.llm.client import DailyCapReached
from applypilot.llm.decision import DecisionError
from applypilot.scoring.scorer import JobScorer, ScoreResult, uncertain_causes


class BackendRun(BaseModel):
    backend: str
    models: list[str]
    rows: list[EvalRow]
    metrics: Metrics
    errors: list[str] = []
    stopped_by_cost_cap: bool = False
    stopped_by_daily_cap: bool = False
    daily_cap_message: str = ""
    total_labeled: int = 0
    cached: int = 0  # rows reused from the cache (not paid for in this run)
    spent_usd: float = 0.0  # what THIS run paid
    uncertain_causes: dict[str, int] = {}  # why jobs were not decided (a job can count in several)
    results: dict[str, ScoreResult] = {}  # full per-job detail, for diagnosis


def run_backend(
    name: str,
    scorer: JobScorer,
    jobs: dict[str, JobPosting],
    labels: list[LabeledJob],
    threshold: int,
    max_cost_usd: float,
    top_k: int = 20,
    progress: Callable[[int, int], None] | None = None,
    cache: ScoreCache | None = None,
    key_fn: Callable[[JobPosting], str] | None = None,
    resume: bool = False,
) -> BackendRun:
    """resume=True reads the cache; the cache is always written, so --resume never repays."""
    rows: list[EvalRow] = []
    errors: list[str] = []
    models: set[str] = set()
    spent = 0.0
    cached = 0
    results: dict[str, ScoreResult] = {}
    causes: Counter[str] = Counter()
    stopped = False
    daily = ""
    todo = [lb for lb in labels if lb.job_id in jobs]
    for i, lb in enumerate(todo, start=1):
        key = key_fn(jobs[lb.job_id]) if cache and key_fn else None
        hit = cache.get(key) if (cache and key and resume) else None
        if hit is None and spent >= max_cost_usd:
            stopped = True
            break
        if hit is not None:
            r, from_cache = hit, True
            cached += 1
        else:
            try:
                r = scorer.score(jobs[lb.job_id], lb.job_id)
            except DecisionError as exc:
                errors.append(f"{lb.job_id}: {exc}")  # the provider's full text, never cut
                continue
            except DailyCapReached:
                daily = f"daily cap reached, {len(rows)} of {len(todo)} scored"
                break
            except CostCapExceeded:
                stopped = True
                break
            from_cache = False
            spent += r.cost_usd
            if cache and key:
                cache.put(key, r)
        models.add(r.model)
        results[lb.job_id] = r
        causes.update(uncertain_causes(r, threshold, scorer.margin))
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
                cached=from_cache,
            )  # fmt: skip
        )
        if progress:
            progress(i, len(todo))
    missing = [lb.job_id for lb in labels if lb.job_id not in jobs]
    errors += [f"{j}: not in the jobs snapshot" for j in missing]
    return BackendRun(
        backend=name,
        models=sorted(models),
        rows=rows,
        metrics=compute_metrics(rows, threshold, top_k, errors=len(errors)),
        errors=errors,
        stopped_by_cost_cap=stopped,
        stopped_by_daily_cap=bool(daily),
        daily_cap_message=daily,
        total_labeled=len(labels),
        cached=cached,
        spent_usd=spent,
        uncertain_causes=dict(causes),
        results=results,
    )
