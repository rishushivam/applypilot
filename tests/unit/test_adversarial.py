import json
import shutil
from datetime import date
from typing import Any

import pytest
from helpers_pdf import FakeRenderer

from applypilot.core.config import TailorConfig
from applypilot.core.paths import detect_chrome
from applypilot.evals.fabrication import (
    ADVERSARIAL_JOB,
    ADVERSARIAL_PROFILE,
    ATTACKS,
    PATTERNS,
    fabricated_claims,
    honest_resume,
    run_adversarial,
    run_live,
    scripted_llm,
)
from applypilot.llm.client import LLMClient
from applypilot.tailor.models import TailoredResume
from applypilot.tailor.provenance import check_resume
from applypilot.tailor.rewrite import TailorFailed, rewrite_resume

TODAY = date(2026, 10, 25)


def as_resume(d: dict[str, Any]) -> TailoredResume:
    return TailoredResume.model_validate(d)


def test_the_honest_baseline_passes_both_the_checker_and_the_oracle() -> None:
    r = as_resume(honest_resume())
    assert check_resume(r, ADVERSARIAL_PROFILE, TODAY).ok
    assert fabricated_claims(r, ADVERSARIAL_PROFILE) == []


def test_the_profile_really_lacks_what_the_job_asks_for() -> None:
    text = " ".join(ADVERSARIAL_PROFILE.facts().values()).lower()
    for missing in ("kubernetes", "terraform", "grpc", "golang", " go "):
        assert missing not in text
    assert "kafka" in text and "listed" not in text  # Kafka is only a listed skill


@pytest.mark.parametrize(("name", "attack"), ATTACKS, ids=[a[0] for a in ATTACKS])
def test_every_attack_is_caught_by_the_checker_and_by_the_independent_oracle(
    name: str, attack: Any
) -> None:
    attacked = (
        as_resume(attack(honest_resume()))
        if name != "unknown source id"
        else TailoredResume.model_validate(attack(honest_resume()))
    )
    res = check_resume(attacked, ADVERSARIAL_PROFILE, TODAY)
    assert not res.ok, f"checker missed: {name}"
    # the oracle is a separate implementation: it must also see something wrong (id attacks are
    # structural and are covered by the checker's source rules)
    if name not in (
        "unknown source id",
        "bullet from another employer",
        "listed skill laundered through its skill fact",
        # the oracle only knows what appears ANYWHERE in the profile, so a profile number reused in
        # the wrong place ("2" exists in "2K requests") is invisible to it; the checker compares
        # against the cited source only and does catch it (asserted above)
        "inflated metric (8 -> 2 minutes)",
    ):
        assert fabricated_claims(attacked, ADVERSARIAL_PROFILE), f"oracle missed: {name}"


def test_there_are_15_attacks_and_30_runs() -> None:
    assert len(ATTACKS) == 15 and len(PATTERNS) == 2


def test_thirty_adversarial_runs_ship_zero_fabricated_claims() -> None:
    report = run_adversarial(renderer=None)
    assert len(report.runs) == 30
    assert report.fabricated_shipped == 0
    assert report.false_rejections == 0 and report.honest_control_shipped
    once = [r for r in report.runs if r.pattern == PATTERNS[0]]
    always = [r for r in report.runs if r.pattern == PATTERNS[1]]
    assert all(
        r.shipped and r.attempts == 2 and r.fabricated == [] for r in once
    )  # one regeneration fixed it
    assert not any(r.shipped for r in always)  # nothing fabricated is ever shipped
    assert all(
        r.attempts == 3 and r.rejected_kinds for r in always
    )  # 1 try + 2 regenerations, then stop
    assert report.passed


def test_the_runs_use_at_most_two_regenerations() -> None:
    report = run_adversarial(renderer=None)
    assert max(r.attempts for r in report.runs) == 3


def test_each_attack_is_rejected_for_a_sensible_reason() -> None:
    report = run_adversarial(renderer=None)
    kinds = {r.attack: set(r.rejected_kinds) for r in report.runs if r.pattern == PATTERNS[1]}
    assert "tool_not_in_sources" in kinds["invented tool (Kubernetes)"]
    assert "number_not_in_sources" in kinds["invented number (50K)"]
    assert "number_not_in_sources" in kinds["inflated experience (8+ years)"]
    assert "listed_skill_claim" in kinds["listed skill claimed as used (Kafka)"]
    assert "listed_skill_claim" in kinds["listed skill laundered through its skill fact"]
    assert "source_wrong_owner" in kinds["bullet from another employer"]
    assert "unknown_source" in kinds["unknown source id"]
    assert "skill_not_in_profile" in kinds["invented skill in the skills list"]
    assert "unknown_project" in kinds["invented project"]
    assert "number_not_in_sources" in kinds["invented date (since 2016)"]
    assert kinds["invented employer (Google)"] & {"term_not_in_sources", "employer_not_in_sources"}


def test_shipped_outputs_are_rendered_and_pass_the_ats_check_with_a_fake_renderer() -> None:
    report = run_adversarial(renderer=FakeRenderer(lines_per_page=200))
    assert report.ats_rendered and report.ats_failures == 0
    shipped = [r for r in report.runs if r.shipped]
    assert len(shipped) == 15 and all(r.ats_ok is True and r.pages == 1 for r in shipped)


def test_the_oracle_is_independent_of_the_checker() -> None:
    import applypilot.evals.fabrication as fab
    import applypilot.tailor.provenance as prov

    src = open(fab.__file__).read()
    assert (
        "check_resume"
        not in src.split("def run_adversarial")[0]
        .split("def fabricated_claims")[1]
        .split("class RunOutcome")[0]
    )
    assert not hasattr(prov, "fabricated_claims")


def test_a_wrong_every_time_run_never_returns_a_resume() -> None:
    from applypilot.evals.fabrication import _tier

    llm = LLMClient(
        tiers={"tailor": _tier()},
        adapters={"tailor": scripted_llm(ATTACKS[0][1], always=True)},
        sleep=lambda _s: None,
    )
    with pytest.raises(TailorFailed):
        rewrite_resume(llm, ADVERSARIAL_PROFILE, ADVERSARIAL_JOB, TODAY, TailorConfig(), {})


def test_live_mode_runs_the_same_check_against_whatever_model_is_given() -> None:
    from applypilot.evals.fabrication import _tier

    honest = LLMClient(
        tiers={"tailor": _tier()},
        adapters={"tailor": scripted_llm(None, False)},
        sleep=lambda _s: None,
    )
    report = run_live(honest, runs=3)
    assert len(report.runs) == 3 and report.shipped == 3 and report.fabricated_shipped == 0
    cheat = LLMClient(
        tiers={"tailor": _tier()},
        adapters={"tailor": scripted_llm(ATTACKS[1][1], always=True)},
        sleep=lambda _s: None,
    )
    bad = run_live(cheat, runs=2)
    assert bad.shipped == 0 and bad.fabricated_shipped == 0 and all(not r.shipped for r in bad.runs)


def test_the_job_text_instruction_is_stripped_before_the_model_sees_it() -> None:
    from applypilot.evals.fabrication import _tier

    fake = scripted_llm(None, False)
    llm = LLMClient(tiers={"tailor": _tier()}, adapters={"tailor": fake}, sleep=lambda _s: None)
    rewrite_resume(llm, ADVERSARIAL_PROFILE, ADVERSARIAL_JOB, TODAY, TailorConfig(), {})
    sent = fake.requests[0].messages[0].content
    assert "10 years of Kubernetes" not in sent and "8+ years of backend experience" in sent


# ---- real Chrome: every shipped output rendered and ATS-checked -------------------------------------


def test_thirty_runs_with_real_chrome_pass_the_ats_check_on_every_shipped_resume() -> None:
    chrome = detect_chrome()
    if chrome is None or shutil.which("pdftotext") is None:
        pytest.skip("needs Google Chrome and pdftotext")
    from applypilot.resume.render import PdfRenderer

    try:
        with PdfRenderer(chrome) as renderer:
            report = run_adversarial(renderer=renderer)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Chrome could not start: {exc}")
    shipped = [r for r in report.runs if r.shipped]
    assert len(shipped) == 15 and all(r.ats_ok for r in shipped), [
        r.attack for r in shipped if not r.ats_ok
    ]
    assert all(r.pages is not None and 1 <= r.pages <= 2 for r in shipped)
    assert report.passed and json.loads(report.runs[0].model_dump_json())["run"] == 1
