import csv
import json
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from applypilot import cli_pipeline
from applypilot.cli import app
from applypilot.cli_common import load, session_factory
from applypilot.core.config import (
    Capabilities,
    DecisionConfig,
    DecisionTask,
    ScoringConfig,
    TierConfig,
)
from applypilot.core.db import session_scope
from applypilot.core.models import Job, Score
from applypilot.discovery.base import JobPosting
from applypilot.discovery.dedupe import ingest, upsert_jobs
from applypilot.discovery.filters import filter_posting, seniority_of
from applypilot.discovery.targets import SearchCriteria
from applypilot.evals.cache import ScoreCache, make_key
from applypilot.evals.labels import (
    LabeledJob,
    read_labels,
    sample_diverse,
    snapshot_path,
    write_jobs_snapshot,
    write_to_label_csv,
)
from applypilot.evals.metrics import EvalRow, compute_metrics
from applypilot.evals.pool import scored_pool
from applypilot.evals.report import acceptance, append_results, format_run
from applypilot.evals.runner import BackendRun, run_backend
from applypilot.evals.suggest import suggest
from applypilot.llm.client import (
    DailyCapReached,
    LLMClient,
    Pacer,
    ProviderError,
    ProviderRequest,
    classify_rate_limit,
)
from applypilot.llm.decision import Answer, BackendName, DecisionClient, NoulQuestion, Question
from applypilot.llm.fake import FakeLLM
from applypilot.llm.fake_decision import FakeDecisionClient, Responder
from applypilot.llm.fallback import FallbackDecisionClient
from applypilot.profile.schema import Profile
from applypilot.scoring.scorer import JobScorer, rubric_version, score_pending

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
runner = CliRunner()


def post(i: int, company: str = "Acme", title: str = "Backend Engineer", **kw: Any) -> JobPosting:
    base: dict[str, Any] = dict(
        id=f"lever:{company.lower()}:{i}", ats="lever", board=company.lower(), job_id=str(i),
        company=company, title=title, location="India", description=f"Python payments job {i}",
        url=f"https://jobs.lever.co/{company.lower()}/{i}",
    )  # fmt: skip
    base.update(kw)
    return JobPosting(**base)


# ================= A1: rate limits ==================================================================

GROQ_TPD = (
    "Error code: 429 - {'error': {'message': 'Rate limit reached for model `openai/gpt-oss-120b` in "
    "organization `org_x` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 199710, "
    "Requested 2410. Please try again in 6m30s.', 'type': 'tokens', 'code': 'rate_limit_exceeded'}}"
)
GROQ_TPM = (
    "Error code: 429 - {'error': {'message': 'Rate limit reached for model `openai/gpt-oss-20b` on "
    "tokens per minute (TPM): Limit 8000, Used 7800, Requested 2400. Please try again in 1.5s.'}}"
)
GEMINI_DAY = "429 RESOURCE_EXHAUSTED. Quota exceeded for metric generate_content_free_tier_requests, limit: 20 PerDay per model"
GEMINI_MIN = "429 RESOURCE_EXHAUSTED. Quota exceeded: GenerateRequestsPerMinutePerProjectPerModel-FreeTier, retry in 31s"


@pytest.mark.parametrize(
    ("message", "daily"),
    [
        (GROQ_TPD, True),
        (GROQ_TPM, False),
        (GEMINI_DAY, True),
        (GEMINI_MIN, False),
        ("429 too many requests", False),
    ],
)
def test_classify_rate_limit_daily_versus_per_minute(message: str, daily: bool) -> None:
    err = classify_rate_limit(message, 3.0)
    assert isinstance(err, DailyCapReached) is daily
    assert err.rate_limited and err.retry_after == 3.0 and str(err) == message  # full text kept


def tier(**kw: Any) -> TierConfig:
    base: dict[str, Any] = dict(
        provider="fake", model="m", input_price_per_mtok=1, output_price_per_mtok=1,
        capabilities=Capabilities(structured_output=True),
    )  # fmt: skip
    base.update(kw)
    return TierConfig(**base)


class Out:
    pass


from pydantic import BaseModel  # noqa: E402


class Ans(BaseModel):
    ok: bool


OK = '{"ok": true}'


def client(fake: FakeLLM, sleeps: list[float], **cfg: Any) -> LLMClient:
    return LLMClient(tiers={"score": tier(**cfg)}, adapters={"score": fake}, sleep=sleeps.append)


def test_daily_cap_stops_immediately_without_waiting_or_retrying() -> None:
    def respond(_r: ProviderRequest) -> str:
        raise classify_rate_limit(GROQ_TPD, 390.0)

    fake = FakeLLM(respond)
    sleeps: list[float] = []
    with pytest.raises(DailyCapReached, match="tokens per day"):
        client(fake, sleeps).complete_structured("score", "s", [], Ans, 10)
    assert len(fake.requests) == 1 and sleeps == []


def test_per_minute_limits_are_waited_out_not_failed() -> None:
    calls = {"n": 0}

    def respond(_r: ProviderRequest) -> str:
        calls["n"] += 1
        if calls["n"] <= 3:
            raise classify_rate_limit(GROQ_TPM, None)
        return OK

    fake = FakeLLM(respond)
    sleeps: list[float] = []
    res = client(fake, sleeps).complete_structured("score", "s", [], Ans, 10)
    assert res.parsed.ok and len(fake.requests) == 4
    assert sleeps == [15.0, 30.0, 60.0]  # exponential, capped at 90


def test_retry_after_from_the_provider_is_honoured_when_longer() -> None:
    calls = {"n": 0}

    def respond(_r: ProviderRequest) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise classify_rate_limit(GROQ_TPM, 47.0)
        return OK

    sleeps: list[float] = []
    client(FakeLLM(respond), sleeps).complete_structured("score", "s", [], Ans, 10)
    assert sleeps == [47.0]


def test_rate_limit_waits_are_bounded_and_the_final_error_keeps_its_full_text() -> None:
    long = "429 " + "x" * 1500 + " tokens per minute"

    def respond(_r: ProviderRequest) -> str:
        raise classify_rate_limit(long, None)

    fake = FakeLLM(respond)
    sleeps: list[float] = []
    with pytest.raises(ProviderError) as e:
        client(fake, sleeps, rate_limit_waits=2).complete_structured("score", "s", [], Ans, 10)
    assert str(e.value) == long and len(fake.requests) == 3 and len(sleeps) == 2


def test_rate_limit_waits_do_not_use_up_the_structured_output_retries() -> None:
    seq = iter(["rl", "bad", "rl", "bad", OK])

    def respond(_r: ProviderRequest) -> str:
        item = next(seq)
        if item == "rl":
            raise classify_rate_limit(GROQ_TPM, None)
        return "not json" if item == "bad" else OK

    res = client(FakeLLM(respond), []).complete_structured("score", "s", [], Ans, 10)
    assert res.parsed.ok  # two waits + two bad answers + one good one


def test_pacer_spaces_calls_by_the_requests_per_minute_setting() -> None:
    now = {"t": 100.0}
    sleeps: list[float] = []

    def sleep(s: float) -> None:
        sleeps.append(s)
        now["t"] += s

    p = Pacer(30, clock=lambda: now["t"], sleep=sleep)  # 30/min -> 2 s apart
    p.wait()  # first call: immediate
    p.wait()
    now["t"] += 0.5
    p.wait()
    assert sleeps == [2.0, pytest.approx(1.5)]
    Pacer(None, sleep=sleep).wait()  # no pacing configured: never sleeps
    assert len(sleeps) == 2


def test_llm_client_paces_each_tier_separately() -> None:
    sleeps: list[float] = []
    fake = FakeLLM([OK])
    c = LLMClient(
        tiers={"score": tier(requests_per_minute=60)},
        adapters={"score": fake},
        sleep=sleeps.append,
        clock=lambda: 0.0,
    )
    c.complete_structured("score", "s", [], Ans, 10)
    c.complete_structured("score", "s", [], Ans, 10)
    assert sleeps == [1.0]  # the clock never advances, so the second call waits the full gap


def test_fenced_and_wrapped_json_is_accepted() -> None:
    for text in (
        '```json\n{"ok": true}\n```',
        'Here you go:\n```\n{"ok": true}\n```\nThanks',
        'Sure! {"ok": true} done',
    ):
        assert client(FakeLLM([text]), []).complete_structured("score", "s", [], Ans, 10).parsed.ok


def test_daily_cap_passes_through_the_fallback_backend_and_decision_client() -> None:
    def respond(_r: ProviderRequest) -> str:
        raise classify_rate_limit(GROQ_TPD, None)

    llm = LLMClient(
        tiers={t: tier() for t in ("score", "map", "agent")},
        adapters={t: FakeLLM(respond) for t in ("score", "map", "agent")},
        sleep=lambda _s: None,
    )
    dc = DecisionClient(DecisionConfig(), FallbackDecisionClient(llm, {"score": "m"}), None)
    with pytest.raises(DailyCapReached):  # not wrapped into DecisionUnavailable, not retried
        dc.decide(DecisionTask.SCORE, "s", [NoulQuestion(id="n", statement="x")])


# ================= scorer, runner and batch behaviour ===============================================

PROFILE = Profile.model_validate(
    {
        "contact": {"name": "J", "email": "j@x.io"},
        "preferences": {"roles": ["backend"], "dealbreakers": ["needs US visa"]},
    }
)


def good(levels: int = 3, conf: float = 0.97) -> Responder:
    def respond(_t: DecisionTask, qs: Sequence[Question]) -> list[Answer]:
        out: list[Answer] = []
        for q in qs:
            if isinstance(q, NoulQuestion):
                out.append(
                    Answer(
                        id=q.id,
                        kind="noul",
                        value=False,
                        probabilities={"true": 0.02, "false": 0.98},
                        confidence=conf,
                    )
                )
            else:
                rubric = q.rubric  # type: ignore[union-attr]
                lab = rubric[min(levels, len(rubric) - 1)]
                p = {r: (1 - conf) / (len(rubric) - 1) for r in rubric}
                p[lab] = conf
                out.append(
                    Answer(id=q.id, kind=q.kind, value=lab, probabilities=p, confidence=conf)
                )
        return out

    return respond


class DailyCapAfter:
    """Backend that works n times, then hits the provider's daily cap."""

    name: BackendName = "fallback"
    model = "m"

    def __init__(self, n: int) -> None:
        self.n, self.calls = n, 0
        self._inner = FakeDecisionClient(responder=good(), cost_usd=0.01)

    def decide(self, task: DecisionTask, state: Any, questions: Sequence[Question]) -> Any:
        self.calls += 1
        if self.calls > self.n:
            raise classify_rate_limit(GROQ_TPD, None)
        return self._inner.decide(task, state, questions)


def scorer_for(backend: Any, samples: int = 1) -> JobScorer:
    return JobScorer(
        DecisionClient(DecisionConfig(), backend, None),
        PROFILE,
        ScoringConfig(borderline_samples=samples),
        70,
    )


def labels_for(jobs: dict[str, JobPosting], labels: list[str]) -> list[LabeledJob]:
    return [LabeledJob(job_id=j, label=lab) for j, lab in zip(jobs, labels, strict=True)]


def test_runner_stops_on_the_daily_cap_with_a_clear_message_and_keeps_what_it_scored() -> None:
    jobs = {p.id: p for p in (post(i) for i in range(1, 6))}
    run = run_backend(
        "fallback",
        scorer_for(DailyCapAfter(2)),
        jobs,
        labels_for(jobs, ["yes", "no", "no", "yes", "no"]),
        70,
        5.0,
    )
    assert run.stopped_by_daily_cap and run.daily_cap_message == "daily cap reached, 2 of 5 scored"
    assert len(run.rows) == 2 and run.errors == [] and run.metrics.n_scored == 2
    text = format_run(run, 70)
    assert (
        "daily cap reached, 2 of 5 scored" in text and "--resume" in text and "partial: 2/5" in text
    )


def test_runner_keeps_the_providers_full_error_text() -> None:
    long = "x" * 1400
    from applypilot.llm.decision import DecisionBackendError

    jobs = {post(1).id: post(1)}
    run = run_backend(
        "fallback",
        scorer_for(FakeDecisionClient(always_fail=DecisionBackendError(long))),
        jobs, labels_for(jobs, ["yes"]), 70, 1.0,
    )  # fmt: skip
    assert len(run.errors) == 1 and long in run.errors[0]  # no 120-character cut


class Session:
    pass


def test_score_pending_stops_on_the_daily_cap_and_says_how_far_it_got(tmp_path: Path) -> None:
    from applypilot.core.db import make_engine, make_session_factory, sqlite_url, upgrade

    url = sqlite_url(tmp_path / "d.sqlite")
    upgrade(url)
    factory = make_session_factory(make_engine(url))
    sc = scorer_for(DailyCapAfter(1))
    with session_scope(factory) as s:
        upsert_jobs(s, [post(i) for i in range(1, 5)])
        res = score_pending(s, sc)
    assert res.stopped_by_daily_cap and res.scored == 1
    assert res.daily_cap_message == "daily cap reached, 1 of 4 scored"


# ================= A2: cache and --resume ==========================================================


class CountingBackend:
    name: BackendName = "fallback"
    model = "m"

    def __init__(self, cost: float = 0.01) -> None:
        self.calls = 0
        self._inner = FakeDecisionClient(responder=good(), cost_usd=cost)

    def decide(self, task: DecisionTask, state: Any, questions: Sequence[Question]) -> Any:
        self.calls += 1
        return self._inner.decide(task, state, questions)


def key_fn_for(sc: JobScorer, model: str = "m", cfg: str = "c") -> Any:
    return lambda p: make_key(
        p.content_hash, "fallback", model, rubric_version(), sc.profile_fingerprint, cfg
    )


def test_cache_key_changes_with_every_input() -> None:
    base = ("h", "fallback", "m", "r1", "p1", "c1")
    k = make_key(*base)
    assert k == make_key(*base)
    for i, other in enumerate(("h2", "jev", "m2", "r2", "p2", "c2")):
        changed = list(base)
        changed[i] = other
        assert make_key(*changed) != k, i


def test_rubric_version_is_stable_and_profile_fingerprint_follows_the_profile() -> None:
    assert rubric_version() == rubric_version()
    a = scorer_for(CountingBackend()).profile_fingerprint
    other = PROFILE.model_copy(
        update={"preferences": PROFILE.preferences.model_copy(update={"dealbreakers": ["other"]})}
    )
    b = JobScorer(
        DecisionClient(DecisionConfig(), CountingBackend(), None), other, ScoringConfig(), 70
    ).profile_fingerprint
    assert a != b


def test_resume_never_scores_or_pays_twice(tmp_path: Path) -> None:
    jobs = {p.id: p for p in (post(i) for i in range(1, 5))}
    labels = labels_for(jobs, ["yes", "no", "yes", "no"])
    cache = ScoreCache(tmp_path / "cache")
    be = CountingBackend(cost=0.01)
    sc = scorer_for(be)
    first = run_backend(
        "fallback", sc, jobs, labels, 70, 5.0, cache=cache, key_fn=key_fn_for(sc), resume=False
    )
    assert be.calls == 4 and first.spent_usd == pytest.approx(0.04) and first.cached == 0
    assert len(list((tmp_path / "cache").glob("*.json"))) == 4  # written even without --resume
    again = run_backend(
        "fallback", sc, jobs, labels, 70, 5.0, cache=cache, key_fn=key_fn_for(sc), resume=True
    )
    assert be.calls == 4  # no new model call
    assert again.cached == 4 and again.spent_usd == 0.0
    assert [r.cached for r in again.rows] == [True] * 4
    assert again.metrics.cost_total == pytest.approx(
        0.04
    )  # reports what scoring costs, not what this run paid
    assert "4 from cache" in format_run(again, 70) and "paid this run $0.0000" in format_run(
        again, 70
    )


def test_without_resume_the_cache_is_not_read(tmp_path: Path) -> None:
    jobs = {post(1).id: post(1)}
    cache, be = ScoreCache(tmp_path), CountingBackend()
    sc = scorer_for(be)
    for _ in range(2):
        run_backend(
            "fallback",
            sc,
            jobs,
            labels_for(jobs, ["yes"]),
            70,
            5.0,
            cache=cache,
            key_fn=key_fn_for(sc),
            resume=False,
        )
    assert be.calls == 2


def test_resume_after_a_daily_cap_scores_only_the_remaining_jobs(tmp_path: Path) -> None:
    jobs = {p.id: p for p in (post(i) for i in range(1, 6))}
    labels = labels_for(jobs, ["yes", "no", "yes", "no", "no"])
    cache = ScoreCache(tmp_path)
    capped = scorer_for(DailyCapAfter(3))
    r1 = run_backend(
        "fallback",
        capped,
        jobs,
        labels,
        70,
        5.0,
        cache=cache,
        key_fn=key_fn_for(capped),
        resume=True,
    )
    assert r1.metrics.n_scored == 3 and r1.stopped_by_daily_cap
    be = CountingBackend()
    sc = scorer_for(be)
    r2 = run_backend(
        "fallback", sc, jobs, labels, 70, 5.0, cache=cache, key_fn=key_fn_for(sc), resume=True
    )
    assert (
        be.calls == 2
        and r2.cached == 3
        and r2.metrics.n_scored == 5
        and not r2.stopped_by_daily_cap
    )


def test_a_changed_posting_or_model_is_a_cache_miss(tmp_path: Path) -> None:
    cache, be = ScoreCache(tmp_path), CountingBackend()
    sc = scorer_for(be)
    jobs = {post(1).id: post(1)}
    run_backend(
        "fallback",
        sc,
        jobs,
        labels_for(jobs, ["yes"]),
        70,
        5.0,
        cache=cache,
        key_fn=key_fn_for(sc),
        resume=True,
    )
    edited = {post(1).id: post(1, description="a different description")}
    run_backend(
        "fallback",
        sc,
        edited,
        labels_for(edited, ["yes"]),
        70,
        5.0,
        cache=cache,
        key_fn=key_fn_for(sc),
        resume=True,
    )
    run_backend(
        "fallback",
        sc,
        jobs,
        labels_for(jobs, ["yes"]),
        70,
        5.0,
        cache=cache,
        key_fn=key_fn_for(sc, model="m2"),
        resume=True,
    )
    assert be.calls == 3


def test_a_damaged_cache_entry_is_just_a_miss_and_writes_are_atomic(tmp_path: Path) -> None:
    cache = ScoreCache(tmp_path)
    assert cache.get("nope") is None
    (tmp_path / "bad.json").write_text("{not json")
    assert cache.get("bad") is None
    be = CountingBackend()
    sc = scorer_for(be)
    r = sc.score(post(1))
    cache.put("k", r)
    assert cache.get("k") == r and not list(tmp_path.glob("*.tmp"))


def test_cached_runs_do_not_count_toward_the_cost_cap(tmp_path: Path) -> None:
    jobs = {p.id: p for p in (post(i) for i in range(1, 4))}
    labels = labels_for(jobs, ["yes", "no", "no"])
    cache, be = ScoreCache(tmp_path), CountingBackend(cost=0.6)
    sc = scorer_for(be)
    run_backend("fallback", sc, jobs, labels, 70, 100.0, cache=cache, key_fn=key_fn_for(sc))
    r = run_backend(
        "fallback", sc, jobs, labels, 70, 0.5, cache=cache, key_fn=key_fn_for(sc), resume=True
    )
    assert r.cached == 3 and not r.stopped_by_cost_cap


# ================= A3: --record ====================================================================


def _run(n_scored: int, total: int, models: list[str] | None = None) -> BackendRun:
    rows = [
        EvalRow(
            job_id=f"j{i}",
            label="yes" if i % 5 == 0 else "no",
            score=90 - i,
            bucket="uncertain",
            confidence=0.7,
            cost_usd=0.001,
            latency_ms=100.0,
        )
        for i in range(n_scored)
    ]
    return BackendRun(
        backend="fallback",
        models=models if models is not None else ["gpt-x"],
        rows=rows,
        metrics=compute_metrics(rows, 70),
        total_labeled=total,
    )


def test_record_writes_nothing_for_a_run_with_zero_scored_jobs(tmp_path: Path) -> None:
    p = tmp_path / "res.md"
    assert append_results(p, [_run(0, 50, models=[])], 50) == 0
    assert not p.exists()
    p.write_text("# existing\n")
    assert append_results(p, [_run(0, 50, models=[])], 50) == 0 and p.read_text() == "# existing\n"


def test_record_labels_partial_runs_and_records_the_model(tmp_path: Path) -> None:
    p = tmp_path / "res.md"
    assert (
        append_results(
            p, [_run(28, 50, ["openai/gpt-oss-120b"]), _run(50, 50, ["gemini-3.5-flash-lite"])], 50
        )
        == 2
    )
    rows = [ln for ln in p.read_text().splitlines() if ln.startswith("| 20")]
    assert "partial: 28/50" in rows[0] and "openai/gpt-oss-120b" in rows[0]
    assert (
        "| 50/50 |" in rows[1] and "gemini-3.5-flash-lite" in rows[1] and "partial" not in rows[1]
    )


def test_record_adds_a_new_header_block_when_the_columns_changed(tmp_path: Path) -> None:
    p = tmp_path / "res.md"
    p.write_text("# Eval results\n\n| when | old |\n|---|---|\n| x | y |\n")
    append_results(p, [_run(5, 5)], 5)
    text = p.read_text()
    assert "| x | y |" in text and text.count("| when (UTC) |") == 1
    assert "R-precision" in text and "lift (max)" in text and "base rate" in text


# ================= A4: metrics and amendment A2 ====================================================


def _rows(labels_in_rank_order: list[str]) -> list[EvalRow]:
    n = len(labels_in_rank_order)
    return [
        EvalRow(
            job_id=f"j{i:03d}",
            label=lab,
            score=100 - i,
            bucket="uncertain",
            confidence=0.7,
            cost_usd=0.0,
            latency_ms=1.0,
        )
        for i, lab in enumerate(labels_in_rank_order)
    ][:n]


def test_r_precision_lift_precision_and_recall_by_hand() -> None:
    # ranks: yes, no, yes, no, no, yes, no, no, no, no, no, no  -> 3 yes of 12, R = 3
    m = compute_metrics(_rows(["yes", "no", "yes", "no", "no", "yes"] + ["no"] * 6), 70, top_k=5)
    assert m.n_yes == 3 and m.base_rate == pytest.approx(3 / 12)
    assert m.r_precision == pytest.approx(2 / 3)  # top 3 hold 2 yes
    assert m.lift == pytest.approx((2 / 3) / (3 / 12))  # 2.67x
    assert m.top_k_strict == pytest.approx(2 / 5) and m.precision_at_10 == pytest.approx(3 / 10)
    assert m.recall_at_10 == 1.0 and m.recall_at_20 == 1.0


def test_metrics_with_no_yes_labels_do_not_divide_by_zero() -> None:
    m = compute_metrics(_rows(["no"] * 5), 70)
    assert m.n_yes == 0 and m.r_precision is None and m.lift is None and m.recall_at_10 is None
    assert m.base_rate == 0.0


def _run_from(labels: list[str], top_k: int = 20) -> BackendRun:
    rows = _rows(labels)
    return BackendRun(
        backend="fallback",
        models=["m"],
        rows=rows,
        metrics=compute_metrics(rows, 70, top_k),
        total_labeled=len(rows),
    )


def test_amendment_a3_applies_from_25_yes_labels_and_ignores_lift() -> None:
    # 25 yes of 100 ranked first: R-precision 100% vs base 25% -> pass
    assert acceptance(_run_from(["yes"] * 25 + ["no"] * 75)) == ("A3", True)
    # R-precision 60% (15 of the top 25) -> fails the 70% floor
    assert acceptance(_run_from(["yes"] * 15 + ["no"] * 10 + ["yes"] * 10 + ["no"] * 65)) == (
        "A3",
        False,
    )


def test_a3_on_the_users_real_pool_shape_68_percent_base_rate() -> None:
    # 34 yes of 50: base rate 68%, the best possible lift is only 1.47x (A2's 2x could never pass)
    perfect = _run_from(["yes"] * 34 + ["no"] * 16)
    assert acceptance(perfect) == ("A3", True)  # 100% beats 68% by 32 points
    assert perfect.metrics.max_lift == pytest.approx(
        50 / 34
    ) and perfect.metrics.lift == pytest.approx(50 / 34)
    # 70% R-precision is only +2 points over a 68% base rate: not enough
    labels = ["yes"] * 24 + ["no"] * 10 + ["yes"] * 10 + ["no"] * 6  # top 34 hold 24 yes = 70.6%
    assert acceptance(_run_from(labels)) == ("A3", False)
    # exactly +10 points passes: base 60% (30 of 50) and R-precision 70% (21 of the top 30)
    edge = _run_from(["yes"] * 21 + ["no"] * 9 + ["yes"] * 9 + ["no"] * 11)
    assert edge.metrics.base_rate == pytest.approx(
        0.6
    ) and edge.metrics.r_precision == pytest.approx(0.7)
    assert acceptance(edge) == ("A3", True)


def test_a3_has_no_verdict_when_the_base_rate_makes_the_margin_impossible() -> None:
    name, verdict = acceptance(_run_from(["yes"] * 46 + ["no"] * 4))  # base rate 92%
    assert verdict is None and "base rate too high" in name


def test_report_prints_base_rate_and_maximum_possible_lift_with_every_result() -> None:
    text = format_run(_run_from(["yes"] * 34 + ["no"] * 16), 70)
    assert "base rate 68%" in text and "maximum possible lift 1.47x" in text
    assert "gain over base rate +32 points" in text and "A3" in text


def test_below_25_yes_the_original_criterion_applies_only_if_it_is_reachable() -> None:
    assert acceptance(_run_from(["yes"] * 14 + ["no"] * 30))[0] == "spec top-20"
    assert acceptance(_run_from(["yes"] * 14 + ["no"] * 30))[1] is True  # 14 of top 20 = 70%
    assert acceptance(_run_from(["no"] * 8 + ["yes"] * 14 + ["no"] * 30))[1] is False  # 12 of 20
    name, verdict = acceptance(_run_from(["yes"] * 5 + ["no"] * 45))  # the user's real label set
    assert verdict is None and "too few yes" in name


def test_amendment_text_is_in_the_spec_amendments_file() -> None:
    text = (ROOT / "docs" / "spec_amendments.md").read_text()
    assert (
        "## A2" in text and "## A3" in text and "1.47x" in text and "10 percentage points" in text
    )


# ================= A5/A6 and B8: CLI ===============================================================


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    cfg = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config.groq.example.yaml", cfg)
    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path)
    loaded = load(cfg)
    state: dict[str, Any] = {
        "cfg": cfg,
        "loaded": loaded,
        "factory": session_factory(loaded),
        "backend": CountingBackend(),
        "root": tmp_path,
    }

    def fake_decisions(
        loaded_: Any, recorder: Any, forbidden: list[str], backend: str | None
    ) -> DecisionClient:
        return DecisionClient(DecisionConfig(), state["backend"], None)

    monkeypatch.setattr(cli_pipeline, "_build_decisions", fake_decisions)
    return state


def run(env: dict[str, Any], *args: str) -> Any:
    return runner.invoke(app, [*args, "--config", str(env["cfg"])])


def seed_scored(env: dict[str, Any], postings: list[JobPosting], buckets: list[str]) -> None:
    with session_scope(env["factory"]) as s:
        ingest(s, postings, SearchCriteria())
        for p, b in zip(postings, buckets, strict=True):
            s.add(
                Score(
                    job_id=p.id,
                    score=90 if b == "shortlist" else 20,
                    bucket=b,
                    backend="fallback",
                    model="m",
                )
            )


def test_from_scores_samples_every_scored_job_not_only_the_best(env: dict[str, Any]) -> None:
    posts = [post(i, company=f"C{i % 3}") for i in range(1, 13)]
    seed_scored(env, posts, ["shortlist"] * 2 + ["uncertain"] * 4 + ["reject"] * 6)
    with session_scope(env["factory"]) as s:
        s.add(
            Job(id="lever:never:1", source="discovery", title="Not scored")
        )  # unscored: not in the pool
    r = run(env, "eval", "sample", "--from-scores", "--n", "12")
    assert r.exit_code == 0, r.output
    path = env["root"] / "data" / "labels" / "to_label_v2.csv"
    rows = list(csv.DictReader(path.open()))
    assert {x["job_id"] for x in rows} == {
        p.id for p in posts
    }  # rejects included: an honest base rate
    assert "suggested" in rows[0] and all(x["label"] == "" for x in rows)
    snap = env["root"] / "data" / "labels" / "to_label_v2.jobs.jsonl"
    assert (
        snap.exists() and not (env["root"] / "data" / "labels" / "jobs.jsonl").exists()
    )  # v1 snapshot untouched
    assert "Suggested (rule-based, the eval ignores it)" in r.output


def test_scored_pool_contains_all_buckets_once_even_with_several_score_rows(
    env: dict[str, Any],
) -> None:
    posts = [post(1), post(2)]
    seed_scored(env, posts, ["reject", "shortlist"])
    with session_scope(env["factory"]) as s:
        s.add(
            Score(job_id=posts[0].id, score=10, bucket="reject", backend="fallback", model="m")
        )  # scored twice
        assert sorted(p.id for p in scored_pool(s)) == sorted(p.id for p in posts)


def test_v1_snapshot_is_not_overwritten_by_a_v2_sheet(env: dict[str, Any]) -> None:
    labels = env["root"] / "data" / "labels"
    labels.mkdir(parents=True)
    write_jobs_snapshot(labels / "jobs.jsonl", [post(99)])
    (labels / "to_label.csv").write_text("job_id,label\nlever:acme:99,yes\n")
    seed_scored(env, [post(1)], ["uncertain"])
    assert run(env, "eval", "sample", "--from-scores").exit_code == 0
    assert "lever:acme:99" in (labels / "jobs.jsonl").read_text()
    assert snapshot_path(labels / "to_label.csv") == labels / "jobs.jsonl"
    assert snapshot_path(labels / "to_label_v2.csv") == labels / "to_label_v2.jobs.jsonl"
    # reading an older sheet falls back to the shared jobs.jsonl only while its own snapshot is missing
    assert snapshot_path(labels / "x.csv", must_exist=True) == labels / "jobs.jsonl"
    write_jobs_snapshot(labels / "x.jobs.jsonl", [post(5)])
    assert snapshot_path(labels / "x.csv", must_exist=True) == labels / "x.jobs.jsonl"


def test_eval_ignores_the_suggested_column(env: dict[str, Any]) -> None:
    posts = [
        post(1, title="Senior Backend Engineer"),
        post(2, title="Brand Designer"),
        post(3, title="Software Engineer"),
    ]
    labels_dir = env["root"] / "data" / "labels"
    path = labels_dir / "to_label_v2.csv"
    write_to_label_csv(path, posts, {p.id: f"{suggest(p)[0]}: {suggest(p)[1]}" for p in posts})
    write_jobs_snapshot(snapshot_path(path), posts)
    # nothing labeled yet: suggestions must NOT be treated as labels
    labeled, blank = read_labels(path)
    assert labeled == [] and blank == 3
    r = run(env, "eval", "run", "--labels", str(path), "--use-draft")
    assert r.exit_code == 1 and "No labels yet" in r.output
    # the human labels differ from the suggestions: only the human labels count
    rows = list(csv.DictReader(path.open()))
    for row, lab in zip(rows, ["no", "yes", "maybe"], strict=True):
        row["label"] = lab
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    labeled, _ = read_labels(path)
    assert [x.label for x in labeled] == ["no", "yes", "maybe"]
    assert (
        rows[0]["suggested"].startswith("yes") and labeled[0].label == "no"
    )  # human beat the suggestion


def test_eval_sample_never_overwrites_a_labeled_sheet_even_with_force_and_out_works(
    env: dict[str, Any],
) -> None:
    seed_scored(env, [post(i) for i in range(1, 4)], ["uncertain"] * 3)
    assert run(env, "eval", "sample", "--n", "3").exit_code == 0
    path = env["root"] / "data" / "labels" / "to_label.csv"
    rows = list(csv.DictReader(path.open()))
    rows[0]["label"] = "yes"
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    before = path.read_text()
    r = run(env, "eval", "sample", "--n", "3", "--force")
    assert r.exit_code == 1 and "never overwritten" in r.output and path.read_text() == before
    assert (
        run(
            env, "eval", "sample", "--n", "3", "--out", str(env["root"] / "elsewhere.csv")
        ).exit_code
        == 0
    )
    # an unlabeled sheet needs --force to be replaced
    assert (
        run(
            env, "eval", "sample", "--n", "3", "--out", str(env["root"] / "elsewhere.csv")
        ).exit_code
        == 1
    )
    assert (
        run(
            env,
            "eval",
            "sample",
            "--n",
            "3",
            "--out",
            str(env["root"] / "elsewhere.csv"),
            "--force",
        ).exit_code
        == 0
    )


def test_data_dir_option_and_the_clear_message_for_a_config_outside_the_project(
    env: dict[str, Any], tmp_path_factory: pytest.TempPathFactory
) -> None:
    elsewhere = tmp_path_factory.mktemp("conf")
    shutil.copy(env["cfg"], elsewhere / "config.yaml")
    r = runner.invoke(app, ["discover", "--config", str(elsewhere / "config.yaml")])
    assert r.exit_code == 1
    assert (
        "targets.example.yaml" in r.output and "looked in" in r.output and "--data-dir" in r.output
    )
    assert str(elsewhere / "data") in r.output  # tells where it looked
    # the project's data folder, found through --data-dir
    (env["root"] / "data" / "targets.yaml").write_text("companies: []\n")
    ok = runner.invoke(
        app,
        [
            "discover",
            "--config",
            str(elsewhere / "config.yaml"),
            "--data-dir",
            str(env["root"] / "data"),
        ],
    )
    assert ok.exit_code == 0 and "New jobs: 0" in ok.output


def test_missing_config_names_the_current_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    r = runner.invoke(app, ["discover", "--config", "nope.yaml"])
    assert r.exit_code == 1 and str(tmp_path) in r.output and "--config" in r.output


def test_resume_flag_end_to_end_second_run_is_free(env: dict[str, Any]) -> None:
    save = env["factory"]
    from applypilot.profile.parser import save_profile

    with session_scope(save) as s:
        save_profile(s, PROFILE, confirmed=True)
    seed_scored(env, [post(i) for i in range(1, 4)], ["uncertain"] * 3)
    assert run(env, "eval", "sample", "--n", "3").exit_code == 0
    path = env["root"] / "data" / "labels" / "to_label.csv"
    rows = list(csv.DictReader(path.open()))
    for row, lab in zip(rows, ["yes", "no", "no"], strict=True):
        row["label"] = lab
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    be: CountingBackend = env["backend"]
    first = run(env, "eval", "run", "--top-k", "3")
    calls_after_first = be.calls
    second = run(env, "eval", "run", "--top-k", "3", "--resume")
    assert calls_after_first > 0 and be.calls == calls_after_first  # nothing scored again
    assert "3 from cache" in second.output and "paid this run $0.0000" in second.output
    assert "from cache" not in first.output


def test_record_cli_writes_nothing_when_nothing_was_scored(env: dict[str, Any]) -> None:
    from applypilot.llm.decision import DecisionBackendError
    from applypilot.profile.parser import save_profile

    with session_scope(env["factory"]) as s:
        save_profile(s, PROFILE, confirmed=True)
    seed_scored(env, [post(1), post(2)], ["uncertain"] * 2)
    run(env, "eval", "sample", "--n", "2")
    path = env["root"] / "data" / "labels" / "to_label.csv"
    rows = list(csv.DictReader(path.open()))
    rows[0]["label"], rows[1]["label"] = "yes", "no"
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    env["backend"] = FakeDecisionClient(always_fail=DecisionBackendError("provider down"))
    r = run(env, "eval", "run", "--record")
    assert (
        "Nothing recorded" in r.output and not (env["root"] / "docs" / "eval_results.md").exists()
    )
    assert "provider down" in r.output


def test_daily_cap_exit_code_4_and_message_in_the_cli(env: dict[str, Any]) -> None:
    from applypilot.profile.parser import save_profile

    with session_scope(env["factory"]) as s:
        save_profile(s, PROFILE, confirmed=True)
    seed_scored(env, [post(i) for i in range(1, 5)], ["uncertain"] * 4)
    run(env, "eval", "sample", "--n", "4")
    path = env["root"] / "data" / "labels" / "to_label.csv"
    rows = list(csv.DictReader(path.open()))
    for row, lab in zip(rows, ["yes", "no", "yes", "no"], strict=True):
        row["label"] = lab
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    env["backend"] = DailyCapAfter(2)
    r = run(env, "eval", "run", "--top-k", "2", "--record")
    assert r.exit_code == 4 and "daily cap reached, 2 of 4 scored" in r.output
    assert "partial: 2/4" in (env["root"] / "docs" / "eval_results.md").read_text()


# ================= B7: real targets, seniority, title keywords ======================================


def test_seniority_of_handles_new_grad_and_intern() -> None:
    assert seniority_of("Software Engineer, New Grad") == "junior"
    assert seniority_of("Software Engineer, New Grad (2027)") == "junior"
    assert seniority_of("Software Engineer Intern") == "intern"
    assert seniority_of("Backend Engineering Internship") == "intern"
    assert seniority_of("Internal Tools Engineer") == "mid"  # "internal" is not "intern"


NOW = __import__("datetime").datetime(2026, 10, 25, tzinfo=__import__("datetime").UTC)


def test_title_keywords_drop_new_grad_and_intern_titles_but_not_descriptions() -> None:
    c = SearchCriteria(
        seniority=["junior", "mid", "senior"], excluded_title_keywords=["intern", "new grad"]
    )
    assert not filter_posting(
        post(1, title="Software Engineer, New Grad"), c, NOW
    ).keep  # junior is allowed: the keyword catches it
    assert not filter_posting(post(2, title="Software Engineer Intern"), c, NOW).keep
    assert filter_posting(post(3, title="Internal Tools Engineer"), c, NOW).keep  # word boundary
    mentor = post(
        4, title="Backend Engineer", description="You will mentor interns and new grad hires."
    )
    assert filter_posting(mentor, c, NOW).keep  # description mentions do not matter
    wide = SearchCriteria(excluded_keywords=["intern", "new grad"])
    assert not filter_posting(
        mentor, wide, NOW
    ).keep  # the description-wide field WOULD wrongly drop it


def test_targets_template_documents_the_title_only_field() -> None:
    from applypilot.discovery.targets import load_targets

    t = load_targets(ROOT / "data" / "targets.example.yaml")
    assert t.search.excluded_title_keywords == []
    assert "excluded_title_keywords" in (ROOT / "data" / "targets.example.yaml").read_text()


# ================= B8: sampler on the real matched-jobs scores =====================================


def _matched() -> list[dict[str, Any]]:
    data: list[dict[str, Any]] = json.loads((FIXTURES / "matched_scores.json").read_text())
    return data


def test_sampler_on_the_53_matched_jobs_keeps_the_honest_base_rate(env: dict[str, Any]) -> None:
    matched = _matched()
    assert len(matched) == 53
    posts = [
        JobPosting(id=m["id"], ats=m["id"].split(":")[0], board=m["id"].split(":")[1], job_id=m["id"].split(":")[2],
                   company=m["company"], title=m["title"], location=m["location"], url=m["url"], description="stub")
        for m in matched
    ]  # fmt: skip
    with session_scope(env["factory"]) as s:
        upsert_jobs(s, posts)
        for m in matched:
            s.add(
                Score(
                    job_id=m["id"],
                    score=m["score"],
                    bucket=m["bucket"],
                    backend="fallback",
                    model="gemini",
                )
            )
    r = run(env, "eval", "sample", "--from-scores", "--n", "53")
    assert r.exit_code == 0, r.output
    rows = list(csv.DictReader((env["root"] / "data" / "labels" / "to_label_v2.csv").open()))
    assert len(rows) == 53 and {x["job_id"] for x in rows} == {m["id"] for m in matched}
    buckets = {m["id"]: m["bucket"] for m in matched}
    in_sheet = [buckets[x["job_id"]] for x in rows]
    assert (
        in_sheet.count("shortlist") == 3
        and in_sheet.count("reject") == 6
        and in_sheet.count("uncertain") == 44
    )
    sugg = [x["suggested"].split(":")[0] for x in rows]
    assert set(sugg) <= {"yes", "no", "maybe"} and sugg.count("yes") > 0 and sugg.count("no") > 0
    smaller = sample_diverse(posts, 20, seed=3)
    assert (
        len(smaller) == 20 and len({p.company for p in smaller}) >= 8
    )  # spread over many companies


@pytest.mark.parametrize(
    ("title", "label"),
    [
        ("Senior Software Engineer (Backend)", "yes"),
        ("Software Engineer 3", "yes"),
        ("Full Stack Engineer", "yes"),
        ("Backend Engineer, Payments", "yes"),
        ("Software Engineer Intern", "no"),
        ("Software Engineer, New Grad", "no"),
        ("Staff Backend Engineer", "no"),
        ("Principal Software Engineer", "no"),
        ("Machine Learning Engineer", "no"),
        ("Senior Software Engineer, ML Platform", "no"),
        ("Product Designer", "no"),
        ("Security Engineer", "no"),
        ("Engineering Manager, Payments", "no"),
        ("Director of Engineering", "no"),
        ("Android Engineer", "no"),
        ("Solutions Engineer", "no"),
        ("Account Executive", "no"),
        ("Associate Software Engineer", "maybe"),
        ("Site Reliability Engineer", "maybe"),
        ("Data Engineer", "maybe"),
        ("Platform Engineer", "maybe"),
    ],
)
def test_suggest_follows_the_users_rule(title: str, label: str) -> None:
    got, reason = suggest(post(1, title=title))
    assert got == label and reason


def test_suggest_on_the_real_matched_titles_never_says_yes_to_excluded_kinds() -> None:
    import re

    bad = re.compile(
        r"\b(intern|new grad|staff|principal|machine learning|ml|design|security|manager|director)\b",
        re.I,
    )
    for m in _matched():
        label, _ = suggest(post(1, title=m["title"]))
        if bad.search(m["title"]):
            assert label == "no", m["title"]


# ================= C10: one decision log line per score call =======================================


def test_a_decision_log_line_is_written_per_score_call_with_all_fields() -> None:
    from structlog.testing import capture_logs

    fake = FakeDecisionClient(responder=good(), cost_usd=0.002, model="fake-model")
    sc = JobScorer(
        DecisionClient(DecisionConfig(), fake, None),
        PROFILE,
        ScoringConfig(borderline_samples=1),
        70,
    )
    with capture_logs() as logs:
        sc.score(post(1), job_id="lever:acme:1")
    (line,) = [e for e in logs if e["event"] == "decision"]
    assert line["backend"] == "fallback" and line["model"] == "fake-model"
    assert (
        line["latency_ms"] >= 0 and line["cost_usd"] == 0.002 and line["job_id"] == "lever:acme:1"
    )
    assert len(line["confidences"]) == 4 and line["task"] == "score"  # 3 dimensions + 1 dealbreaker


def test_resampled_borderline_jobs_log_one_line_per_call() -> None:
    from structlog.testing import capture_logs

    fake = FakeDecisionClient(responder=good(levels=2), cost_usd=0.001)  # score 67: borderline
    sc = JobScorer(
        DecisionClient(DecisionConfig(), fake, None),
        PROFILE,
        ScoringConfig(borderline_samples=3),
        70,
    )
    with capture_logs() as logs:
        r = sc.score(post(1))
    assert r.samples == 3 and len([e for e in logs if e["event"] == "decision"]) == 3


def _unused(_: Any) -> None:
    return None


# ================= C9 diagnostics: why was a job not decided? =====================================


def _result(**kw: Any) -> Any:
    from applypilot.scoring.scorer import DealbreakerResult, DimensionResult, ScoreResult

    dims = kw.pop(
        "dims", [("role_fit", "green", 0), ("seniority", "green", 0), ("skills", "green", 0)]
    )
    dbs = kw.pop("dbs", [])
    base: dict[str, Any] = dict(
        score=60, bucket="uncertain", reasons=[], dealbreakers=[], confidence=0.8, backend="fallback",
        model="m", cost_usd=0.0, latency_ms=1.0,
    )  # fmt: skip
    base.update(kw)
    return ScoreResult(
        dimensions=[
            DimensionResult(
                name=n, level=2, label="x", position=0.6, confidence=0.7, flag=f, spread=sp
            )
            for n, f, sp in dims
        ],
        dealbreaker_details=[
            DealbreakerResult(
                text="d", p_true=0.3, confidence=0.7, flag="red", triggered=False, unsure=u
            )
            for u in dbs
        ],
        **base,
    )


def test_uncertain_causes_name_every_rule_that_fired() -> None:
    from applypilot.scoring.scorer import uncertain_causes

    assert uncertain_causes(_result(bucket="reject"), 70, 7) == []
    assert uncertain_causes(
        _result(dims=[("role_fit", "red", 0), ("seniority", "green", 0), ("skills", "green", 0)]),
        70,
        7,
    ) == ["low confidence (red dimension)"]
    assert uncertain_causes(
        _result(dims=[("role_fit", "red", 2), ("seniority", "green", 0), ("skills", "green", 0)]),
        70,
        7,
    ) == ["resamples disagree by 2+ levels"]
    assert uncertain_causes(_result(dbs=[True]), 70, 7) == ["unsure dealbreaker"]
    assert uncertain_causes(_result(score=66), 70, 7) == [
        "score within the margin below the threshold"
    ]
    assert uncertain_causes(_result(integrity_flags=["x"], score=90), 70, 7) == [
        "integrity gate flagged the posting"
    ]
    both = uncertain_causes(
        _result(
            score=66,
            dbs=[True],
            dims=[("role_fit", "red", 0), ("seniority", "green", 0), ("skills", "green", 0)],
        ),
        70,
        7,
    )
    assert len(both) == 3
    assert uncertain_causes(_result(score=40), 70, 7) == ["other"]


def test_runner_saves_full_results_and_counts_causes_and_the_report_prints_them() -> None:
    class Low(CountingBackend):
        def __init__(self) -> None:
            super().__init__()
            self._inner = FakeDecisionClient(
                responder=good(conf=0.5)
            )  # red under the strict thresholds

    jobs = {p.id: p for p in (post(i) for i in range(1, 4))}
    run = run_backend(
        "fallback", scorer_for(Low()), jobs, labels_for(jobs, ["yes", "no", "no"]), 70, 5.0
    )
    assert set(run.results) == set(jobs) and run.results[next(iter(jobs))].dimensions[0].spread == 0
    assert run.uncertain_causes == {"low confidence (red dimension)": 3}
    text = format_run(run, 70)
    assert "why jobs were not decided" in text and "3  low confidence (red dimension)" in text
    assert "results" in json.loads(run.model_dump_json())  # saved with the run for later diagnosis


# ================= fix 3: refilter =================================================================


def test_refilter_new_skips_failures_through_the_state_machine_with_a_note(
    env: dict[str, Any],
) -> None:
    from sqlalchemy import select

    from applypilot.core.models import Event
    from applypilot.discovery.dedupe import refilter_new

    posts = [
        post(1, title="Backend Engineer"),
        post(2, title="Graduate Software Engineer"),
        post(3, title="University Recruiter, Engineering"),
        post(4, title="Campus Software Engineer"),
        post(5, title="Software Engineer, Early Career"),
        post(6, title="Postgraduate Research Engineer"),  # "postgraduate" is a different word
        post(7, title="Graduate Backend Engineer", id="lever:acme:7"),
    ]
    crit = SearchCriteria(
        excluded_title_keywords=["graduate", "university", "campus", "early career"]
    )
    with session_scope(env["factory"]) as s:
        upsert_jobs(s, posts)
        s.get(Job, "lever:acme:7").state = "shortlisted"  # type: ignore[union-attr]  # progressed: never touched
        dropped = refilter_new(s, crit)
        assert sorted(dropped) == ["lever:acme:2", "lever:acme:3", "lever:acme:4", "lever:acme:5"]
        states = {j.id: j.state for j in s.scalars(select(Job)).all()}
        assert states["lever:acme:1"] == "new" and states["lever:acme:6"] == "new"
        assert states["lever:acme:7"] == "shortlisted"
        notes = [e.note for e in s.scalars(select(Event)).all()]
        assert len(notes) == 4 and all(
            n and n.startswith("refilter: excluded title keyword") for n in notes
        )
        assert refilter_new(s, crit) == {}  # idempotent: nothing left to drop


def test_refilter_command_uses_the_targets_file(env: dict[str, Any]) -> None:
    (env["root"] / "data" / "targets.yaml").write_text(
        "companies: []\nsearch:\n  excluded_title_keywords: [graduate, campus]\n"
    )
    with session_scope(env["factory"]) as s:
        upsert_jobs(s, [post(1, title="Graduate Engineer"), post(2, title="Backend Engineer")])
    r = run(env, "refilter")
    assert (
        r.exit_code == 0 and "Skipped 1 job(s)" in r.output and "excluded title keyword" in r.output
    )
    with session_scope(env["factory"]) as s:
        assert s.get(Job, "lever:acme:1").state == "skipped"  # type: ignore[union-attr]
        assert s.get(Job, "lever:acme:2").state == "new"  # type: ignore[union-attr]


def test_the_active_targets_exclude_graduate_university_campus_and_early_career() -> None:
    from applypilot.discovery.targets import load_targets

    path = ROOT / "data" / "targets.yaml"
    if not path.exists():
        pytest.skip("no local data/targets.yaml (it is user data, not in git)")
    words = set(load_targets(path).search.excluded_title_keywords)
    assert {"intern", "new grad", "graduate", "university", "campus", "early career"} <= words


# ================= India / non-India split =========================================================


@pytest.mark.parametrize(
    ("loc", "india"),
    [
        ("Bengaluru, India", True), ("Gurugram", True), ("Bangalore; Hyderabad", True), ("Remote - India", True),
        ("Seattle; Bengaluru", True), ("New Delhi", True), ("Noida, Uttar Pradesh", True),
        ("San Francisco, CA", False), ("Toronto, Canada", False), ("Indianapolis, IN", False),
        ("Remote - US", False), ("", False), ("Dublin, Ireland", False),
    ],
)  # fmt: skip
def test_is_india(loc: str, india: bool) -> None:
    from applypilot.evals.split import is_india

    assert is_india(loc) is india


def test_subset_runs_have_their_own_base_rate_and_max_lift(env: dict[str, Any]) -> None:
    from applypilot.evals.split import is_india, subset_run

    jobs: dict[str, JobPosting] = {}
    labels = []
    for i in range(1, 9):
        loc = "Bengaluru, India" if i <= 4 else "Seattle, WA"
        p = post(i, location=loc)
        jobs[p.id] = p
        labels.append("yes" if i in (1, 2, 3, 5) else "no")
    sc = scorer_for(CountingBackend())
    run = run_backend("fallback", sc, jobs, labels_for(jobs, labels), 70, 5.0)
    india = subset_run(run, jobs, is_india, "India only", 70, 7, 20)
    other = subset_run(run, jobs, lambda loc: not is_india(loc), "non-India", 70, 7, 20)
    assert india.metrics.n_scored == 4 and other.metrics.n_scored == 4
    assert india.metrics.base_rate == 0.75 and india.metrics.max_lift == pytest.approx(1 / 0.75)
    assert other.metrics.base_rate == 0.25 and other.metrics.max_lift == pytest.approx(4.0)
    assert india.backend == "fallback [India only]" and run.metrics.n_scored == 8
    assert "base rate 75%" in format_run(india, 70) and "maximum possible lift 4.00x" in format_run(
        other, 70
    )


# ================= privacy guard: names, not values; exemption for what the profile already says =====


def test_forbidden_values_exempts_values_the_profile_already_discloses() -> None:
    from applypilot.cli_pipeline import forbidden_values
    from applypilot.profile.fixed_answers import FixedAnswers

    fa = FixedAnswers.model_validate(
        {
            "work_authorization": "SECRET-AUTH-VALUE",
            "extra": {
                "previously_employed_by_company": "Policybazaar",
                "visa": "Never-Mentioned-Visa",
            },
        }
    )
    guarded, exempt = forbidden_values(
        fa, ["sk-secret-key"], '{"experience": [{"company": "Policybazaar"}]}'
    )
    assert exempt == ["extra.previously_employed_by_company"]  # names only
    assert set(guarded) == {"work_authorization", "extra.visa", "secret #1"}
    assert "Policybazaar" not in guarded.values()  # the disclosed value is not guarded
    assert (
        guarded["work_authorization"] == "SECRET-AUTH-VALUE"
    )  # a value the profile does not contain stays blocked


def test_the_guard_message_names_the_protected_key_and_never_the_value() -> None:
    from applypilot.llm.decision import PrivacyViolation

    fake = FakeDecisionClient(responder=good())
    dc = DecisionClient(
        DecisionConfig(), fake, None, forbidden={"work_authorization": "Top-Secret-Status"}
    )
    q = NoulQuestion(id="n", statement="applicant has Top-Secret-Status clearance")
    with pytest.raises(PrivacyViolation) as e:
        dc.decide(DecisionTask.SCORE, "text", [q])
    assert "work_authorization" in str(e.value) and "Top-Secret-Status" not in str(e.value)
    assert fake.calls == []  # nothing was sent anywhere


def test_a_disclosed_value_no_longer_blocks_scoring_end_to_end(env: dict[str, Any]) -> None:
    from applypilot.profile.parser import save_profile

    prof = Profile.model_validate(
        {
            "contact": {"name": "J", "email": "j@x.io"},
            "experiences": [
                {
                    "id": "pb",
                    "company": "Policybazaar",
                    "role": "Engineer",
                    "start": "2024-01",
                    "bullets": [],
                }
            ],
            "skills": [{"name": "Python", "experience_ids": ["pb"]}],
        }
    )
    with session_scope(env["factory"]) as s:
        save_profile(s, prof, confirmed=True)
    (env["root"] / "data" / "fixed_answers.yaml").write_text(
        "extra:\n  previously_employed_by_company: Policybazaar\nrelocation: Open to relocate anywhere\n"
    )
    # the real guard, not the test double
    import applypilot.cli_pipeline as cp

    seen: dict[str, Any] = {}

    def capture(
        loaded: Any, recorder: Any, forbidden: dict[str, str], backend: Any
    ) -> DecisionClient:
        seen["forbidden"] = forbidden
        return DecisionClient(DecisionConfig(), CountingBackend(), None, forbidden=forbidden)

    import pytest as _pt

    mp = _pt.MonkeyPatch()
    mp.setattr(cp, "_build_decisions", capture)
    try:
        seed_scored(env, [post(1)], ["uncertain"])
        r = run(env, "eval", "sample", "--n", "1")
        assert r.exit_code == 0
        path = env["root"] / "data" / "labels" / "to_label.csv"
        rows = list(csv.DictReader(path.open()))
        rows[0]["label"] = "yes"
        with path.open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        out = run(env, "eval", "run")
    finally:
        mp.undo()
    assert "extra.previously_employed_by_company" in out.output and "Policybazaar" not in out.output
    assert set(seen["forbidden"]) == {"relocation"}
    assert "scored 1/1" in out.output or "scored 1" in out.output
