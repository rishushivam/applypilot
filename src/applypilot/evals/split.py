"""Split an eval run by job location (India and non-India results read separately)."""

from __future__ import annotations

import re
from collections.abc import Callable

from applypilot.discovery.base import JobPosting
from applypilot.evals.metrics import compute_metrics
from applypilot.evals.runner import BackendRun
from applypilot.scoring.scorer import uncertain_causes

_INDIA = re.compile(
    r"(?<![a-z])(india|bengaluru|bangalore|gurugram|gurgaon|delhi|new delhi|noida|hyderabad|pune|mumbai|"
    r"chennai|kolkata|ahmedabad|jaipur|kochi|chandigarh|indore|thiruvananthapuram|coimbatore|ncr)(?![a-z])",
    re.IGNORECASE,
)


def is_india(location: str) -> bool:
    """True when any listed location is in India (a job listed in several places counts if one is)."""
    return bool(_INDIA.search(location))


def subset_run(
    run: BackendRun,
    jobs: dict[str, JobPosting],
    keep: Callable[[str], bool],
    name: str,
    threshold: int,
    margin: int,
    top_k: int,
) -> BackendRun:
    """The same run restricted to the jobs whose location passes `keep`."""
    rows = [r for r in run.rows if r.job_id in jobs and keep(jobs[r.job_id].location)]
    results = {j: res for j, res in run.results.items() if j in {r.job_id for r in rows}}
    causes: dict[str, int] = {}
    for res in results.values():
        for c in uncertain_causes(res, threshold, margin):
            causes[c] = causes.get(c, 0) + 1
    return BackendRun(
        backend=f"{run.backend} [{name}]",
        models=run.models,
        rows=rows,
        metrics=compute_metrics(rows, threshold, top_k),
        total_labeled=len(rows),
        cached=sum(1 for r in rows if r.cached),
        spent_usd=0.0,
        uncertain_causes=causes,
        results=results,
    )
