from pathlib import Path

import pytest
from sqlalchemy import select

from applypilot.core.costs import (
    CostCapExceeded,
    CostGuard,
    DbCostRecorder,
    spend_today,
    tokens_for_job,
)
from applypilot.core.db import make_engine, make_session_factory, session_scope, sqlite_url, upgrade
from applypilot.core.models import LLMCall
from applypilot.llm.types import CallRecord, Prices, Usage

NOW = "2026-10-24T12:00:00+00:00"


def test_cost_counts_cached_tokens_at_cached_price() -> None:
    p = Prices(input_per_mtok=2.0, output_per_mtok=10.0, cached_input_per_mtok=0.2)
    u = Usage(input_tokens=1_000_000, output_tokens=100_000, cached_input_tokens=5_000_000)
    assert p.cost(u) == pytest.approx(2.0 + 1.0 + 1.0)


def test_usage_adds() -> None:
    assert Usage(input_tokens=1, output_tokens=2, cached_input_tokens=3) + Usage(
        input_tokens=10
    ) == Usage(input_tokens=11, output_tokens=2, cached_input_tokens=3)


@pytest.fixture
def factory(tmp_path: Path):  # type: ignore[no-untyped-def]
    url = sqlite_url(tmp_path / "c.sqlite")
    upgrade(url)
    return make_session_factory(make_engine(url))


def _rec(job: str | None, cost: float, toks: int = 100, purpose: str = "score") -> CallRecord:
    return CallRecord(
        job_id=job, purpose=purpose, model="m", usage=Usage(input_tokens=toks), cost_usd=cost
    )


def test_recorder_writes_llm_calls(factory) -> None:  # type: ignore[no-untyped-def]
    r = DbCostRecorder(
        factory, CostGuard(daily_cap_usd=1.0, per_job_token_budget=1000), clock=lambda: NOW
    )
    r.record(_rec("j1", 0.25))
    with session_scope(factory) as s:
        (row,) = s.scalars(select(LLMCall)).all()
        assert (row.job_id, row.purpose, row.model, row.cost_usd, row.created_at) == (
            "j1", "score", "m", 0.25, NOW,
        )  # fmt: skip


def test_daily_cap_breach_raises_before_next_call(factory) -> None:  # type: ignore[no-untyped-def]
    r = DbCostRecorder(
        factory, CostGuard(daily_cap_usd=1.0, per_job_token_budget=10_000), clock=lambda: NOW
    )
    r.before("j1")  # fine, nothing spent
    r.record(_rec("j1", 0.6))
    r.before("j1")  # 0.6 < 1.0
    r.record(_rec("j2", 0.5))
    with pytest.raises(CostCapExceeded, match="daily"):
        r.before("j3")


def test_cap_applies_to_calls_without_job(factory) -> None:  # type: ignore[no-untyped-def]
    r = DbCostRecorder(
        factory, CostGuard(daily_cap_usd=0.1, per_job_token_budget=10), clock=lambda: NOW
    )
    r.record(_rec(None, 0.2))
    with pytest.raises(CostCapExceeded):
        r.before(None)


def test_per_job_token_budget(factory) -> None:  # type: ignore[no-untyped-def]
    r = DbCostRecorder(
        factory, CostGuard(daily_cap_usd=100, per_job_token_budget=250), clock=lambda: NOW
    )
    r.record(_rec("j1", 0.0, toks=200))
    r.before("j1")
    r.record(_rec("j1", 0.0, toks=100))
    with pytest.raises(CostCapExceeded, match="job"):
        r.before("j1")
    r.before("other-job")  # budgets are per job


def test_spend_today_ignores_other_days(factory) -> None:  # type: ignore[no-untyped-def]
    with session_scope(factory) as s:
        s.add(
            LLMCall(
                job_id="a",
                purpose="x",
                model="m",
                cost_usd=5.0,
                created_at="2026-10-23T23:59:00+00:00",
            )
        )
        s.add(
            LLMCall(
                job_id="a",
                purpose="x",
                model="m",
                cost_usd=0.3,
                created_at="2026-10-24T00:01:00+00:00",
            )
        )
        assert spend_today(s, NOW) == pytest.approx(0.3)
        assert tokens_for_job(s, "a") == 0


def test_zero_cap_blocks_everything(factory) -> None:  # type: ignore[no-untyped-def]
    r = DbCostRecorder(
        factory, CostGuard(daily_cap_usd=0, per_job_token_budget=10), clock=lambda: NOW
    )
    with pytest.raises(CostCapExceeded):
        r.before(None)
