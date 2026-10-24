"""LLM call logging and spend / token caps (shared by LLMClient and DecisionClient)."""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from applypilot.core.db import session_scope
from applypilot.core.models import LLMCall, utcnow_iso
from applypilot.llm.types import CallRecord


class CostCapExceeded(RuntimeError):
    """A spend or token budget would be exceeded; the caller stops the job and notifies."""


class CostGuard:
    def __init__(self, daily_cap_usd: float, per_job_token_budget: int) -> None:
        self.daily_cap_usd = daily_cap_usd
        self.per_job_token_budget = per_job_token_budget


def _day_prefix(now: str) -> str:
    return now[:10]  # ISO-8601 UTC date


def spend_today(session: Session, now: str) -> float:
    total = session.scalar(
        select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0)).where(
            LLMCall.created_at.like(f"{_day_prefix(now)}%")
        )
    )
    return float(total or 0.0)


def tokens_for_job(session: Session, job_id: str) -> int:
    total = session.scalar(
        select(func.coalesce(func.sum(LLMCall.input_tokens + LLMCall.output_tokens), 0)).where(
            LLMCall.job_id == job_id
        )
    )
    return int(total or 0)


class DbCostRecorder:
    """Implements the before/record hooks used by LLMClient and DecisionClient."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        guard: CostGuard,
        clock: Callable[[], str] = utcnow_iso,
    ) -> None:
        self._factory = factory
        self._guard = guard
        self._clock = clock

    def before(self, job_id: str | None) -> None:
        with session_scope(self._factory) as s:
            spent = spend_today(s, self._clock())
            if spent >= self._guard.daily_cap_usd:
                raise CostCapExceeded(
                    f"daily spend cap reached (${spent:.4f} >= ${self._guard.daily_cap_usd:.2f})"
                )
            if job_id is not None:
                used = tokens_for_job(s, job_id)
                if used >= self._guard.per_job_token_budget:
                    raise CostCapExceeded(
                        f"per-job token budget reached for {job_id} "
                        f"({used} >= {self._guard.per_job_token_budget})"
                    )

    def record(self, rec: CallRecord) -> None:
        with session_scope(self._factory) as s:
            s.add(
                LLMCall(
                    job_id=rec.job_id,
                    purpose=rec.purpose,
                    model=rec.model,
                    input_tokens=rec.usage.input_tokens + rec.usage.cached_input_tokens,
                    output_tokens=rec.usage.output_tokens,
                    cost_usd=rec.cost_usd,
                    created_at=self._clock(),
                )
            )
