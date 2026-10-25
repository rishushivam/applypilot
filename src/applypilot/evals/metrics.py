"""Eval metrics. Pure functions over per-job results; no I/O."""

from __future__ import annotations

from math import ceil

from pydantic import BaseModel

CAL_EDGES = (0.0, 0.5, 0.7, 0.85, 1.0001)


class EvalRow(BaseModel):
    job_id: str
    label: str  # yes | no | maybe
    score: int
    bucket: str  # shortlist | uncertain | reject
    confidence: float
    cost_usd: float
    latency_ms: float
    fell_back: bool = False
    cached: bool = False  # reused from the eval cache: not paid for in this run


class CalBucket(BaseModel):
    lo: float
    hi: float
    n: int
    accuracy: float | None  # threshold prediction vs your yes/no label; None if n == 0


class Metrics(BaseModel):
    n_scored: int
    n_yes_no: int
    n_maybe: int
    agreement_decided: float | None  # shortlist/reject vs yes/no, excluding uncertain and maybe
    coverage: float | None  # share of yes/no jobs the system decided (not uncertain)
    agreement_all: float | None  # uncertain counts as wrong
    accuracy_threshold: float | None  # score >= threshold vs yes/no, ignoring confidence
    top_k: int
    top_k_strict: float | None  # share of the system's top K you labeled yes
    top_k_lenient: float | None  # yes or maybe
    n_yes: int  # yes labels among the scored jobs
    base_rate: float | None  # n_yes / n_scored: what random picking would achieve
    r_precision: float | None  # share of yes inside the top R, R = n_yes
    lift: float | None  # r_precision / base_rate
    max_lift: float | None  # 1 / base_rate: the best lift any ranking could reach on this pool
    precision_at_10: float | None
    recall_at_10: float | None
    recall_at_20: float | None
    recall_in_top_k: float | None  # of your yes labels, share inside the top K
    cost_total: float
    cost_per_job: float | None
    latency_p50_ms: float | None
    latency_p95_ms: float | None
    calibration: list[CalBucket]
    calibration_monotonic: bool | None
    fell_back: int
    errors: int = 0


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(ceil(pct / 100 * len(ordered)) - 1, 0)]


def _ratio(num: int | float, den: int | float) -> float | None:
    return num / den if den else None


def compute_metrics(
    rows: list[EvalRow], threshold: int, top_k: int = 20, errors: int = 0
) -> Metrics:
    yes_no = [r for r in rows if r.label in ("yes", "no")]
    maybe = [r for r in rows if r.label == "maybe"]

    decided = [r for r in yes_no if r.bucket != "uncertain"]
    correct = sum(1 for r in decided if (r.bucket == "shortlist") == (r.label == "yes"))
    thr_correct = sum(1 for r in yes_no if (r.score >= threshold) == (r.label == "yes"))

    ranked = sorted(rows, key=lambda r: (-r.score, -r.confidence, r.job_id))[:top_k]
    top_yes = sum(1 for r in ranked if r.label == "yes")
    top_maybe = sum(1 for r in ranked if r.label == "maybe")
    all_yes = sum(1 for r in rows if r.label == "yes")
    by_rank = sorted(rows, key=lambda r: (-r.score, -r.confidence, r.job_id))
    top_r = by_rank[:all_yes]
    r_prec = _ratio(sum(1 for r in top_r if r.label == "yes"), all_yes)
    base = _ratio(all_yes, len(rows))
    lift = r_prec / base if r_prec is not None and base else None

    def hits(k: int) -> int:
        return sum(1 for r in by_rank[:k] if r.label == "yes")

    ten = by_rank[:10]

    cal: list[CalBucket] = []
    for lo, hi in zip(CAL_EDGES, CAL_EDGES[1:], strict=False):
        inside = [r for r in yes_no if lo <= r.confidence < hi]
        ok = sum(1 for r in inside if (r.score >= threshold) == (r.label == "yes"))
        cal.append(
            CalBucket(lo=lo, hi=min(hi, 1.0), n=len(inside), accuracy=_ratio(ok, len(inside)))
        )
    seen = [b.accuracy for b in cal if b.n >= 3 and b.accuracy is not None]
    monotonic = None if len(seen) < 2 else all(a <= b for a, b in zip(seen, seen[1:], strict=False))

    costs = [r.cost_usd for r in rows]
    lat = [r.latency_ms for r in rows]
    return Metrics(
        n_scored=len(rows),
        n_yes_no=len(yes_no),
        n_maybe=len(maybe),
        agreement_decided=_ratio(correct, len(decided)),
        coverage=_ratio(len(decided), len(yes_no)),
        agreement_all=_ratio(correct, len(yes_no)),
        accuracy_threshold=_ratio(thr_correct, len(yes_no)),
        top_k=len(ranked),
        top_k_strict=_ratio(top_yes, len(ranked)),
        top_k_lenient=_ratio(top_yes + top_maybe, len(ranked)),
        n_yes=all_yes,
        base_rate=base,
        r_precision=r_prec,
        lift=lift,
        max_lift=1 / base if base else None,
        precision_at_10=_ratio(hits(10), len(ten)),
        recall_at_10=_ratio(hits(10), all_yes),
        recall_at_20=_ratio(hits(20), all_yes),
        recall_in_top_k=_ratio(top_yes, all_yes),
        cost_total=sum(costs),
        cost_per_job=_ratio(sum(costs), len(rows)),
        latency_p50_ms=percentile(lat, 50),
        latency_p95_ms=percentile(lat, 95),
        calibration=cal,
        calibration_monotonic=monotonic,
        fell_back=sum(1 for r in rows if r.fell_back),
        errors=errors,
    )
