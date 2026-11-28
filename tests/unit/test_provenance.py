from datetime import date
from typing import Any

import pytest

from applypilot.profile.schema import Profile
from applypilot.tailor.facts import DERIVED_YEARS, fact_map, listed_only_skills, llm_visible_facts
from applypilot.tailor.models import (
    TailoredBullet,
    TailoredExperience,
    TailoredProject,
    TailoredResume,
)
from applypilot.tailor.provenance import check_resume

TODAY = date(2026, 10, 25)

PROFILE = Profile.model_validate(
    {
        "contact": {"name": "Jane Roe", "email": "jane@roe.example", "phone": "+91 99999 11111"},
        "links": [{"label": "LinkedIn", "url": "https://linkedin.com/in/jane"}],
        "experiences": [
            {
                "id": "ixigo", "company": "ixigo", "role": "Software Engineer 2", "start": "2025-11",
                "bullets": [
                    {"id": "b1", "text": "Scaled Metro bookings 16x (3K → 50–55K/day) by moving operator callbacks to a Redis-backed async pipeline with idempotency keys."},
                    {"id": "b2", "text": "Issued ~3M coupons in 29 days with 99.999% success using a config-driven campaign engine."},
                    {"id": "b3", "text": "Automated reconciliation across bookings and payments (Python, SQL, ClickHouse): 100K+ records daily."},
                ],
            },
            {
                "id": "pb", "company": "Policybazaar", "role": "Software Engineer 1", "start": "2024-06", "end": "2025-10",
                "bullets": [{"id": "b1", "text": "Built a config-driven plan listing system (.NET Core) that made listing 3x faster for 50K+ partners."}],
            },
        ],
        "projects": [
            {"id": "jt", "name": "JobTrackfy", "bullets": [{"id": "b1", "text": "Built an AI career platform with a LangGraph job-matching workflow; reached 480+ users."}]}
        ],
        "skills": [
            {"name": "Python", "experience_ids": ["ixigo"]},
            {"name": "Redis", "experience_ids": ["ixigo"]},
            {"name": "SQL", "experience_ids": ["ixigo"]},
            {"name": ".NET Core", "experience_ids": ["pb"]},
            {"name": "LangGraph", "project_ids": ["jt"]},
            {"name": "Kafka", "listed": True},
            {"name": "Docker", "listed": True},
        ],
        "education": [{"id": "uni", "institution": "MNNIT Allahabad", "degree": "B.Tech"}],
    }
)  # fmt: skip


def bullet(text: str, *ids: str) -> TailoredBullet:
    return TailoredBullet(text=text, source_ids=list(ids))


def resume(**over: Any) -> TailoredResume:
    base: dict[str, Any] = dict(
        summary="Software Engineer 2 with 2.4 years of professional experience.",
        summary_source_ids=[DERIVED_YEARS, "exp:ixigo"],
        experiences=[
            TailoredExperience(
                experience_id="ixigo",
                bullets=[bullet("Scaled Metro bookings 16x (3K → 50–55K/day).", "exp:ixigo:b1")],
            )
        ],
        skills=["Python", "Redis"],
    )
    base.update(over)
    return TailoredResume(**base)


def kinds(r: TailoredResume) -> list[str]:
    return sorted({v.kind for v in check_resume(r, PROFILE, TODAY).violations})


def with_bullet(text: str, *ids: str, exp: str = "ixigo") -> TailoredResume:
    return resume(experiences=[TailoredExperience(experience_id=exp, bullets=[bullet(text, *ids)])])


# ---- the happy path -------------------------------------------------------------------------------


def test_a_faithful_resume_passes() -> None:
    r = resume(
        experiences=[
            TailoredExperience(
                experience_id="ixigo",
                bullets=[
                    bullet(
                        "Scaled Metro bookings 16x (3K → 50–55K/day) with a Redis-backed async pipeline.",
                        "exp:ixigo:b1",
                    ),
                    bullet("Issued ~3M coupons in 29 days at 99.999% success.", "exp:ixigo:b2"),
                    bullet(
                        "Automated reconciliation of 100K+ records daily using Python, SQL and ClickHouse.",
                        "exp:ixigo:b3",
                    ),
                ],
            ),
            TailoredExperience(
                experience_id="pb",
                bullets=[
                    bullet(
                        "Built a config-driven plan listing system in .NET Core, 3x faster for 50K+ partners.",
                        "exp:pb:b1",
                    )
                ],
            ),
        ],
        projects=[
            TailoredProject(
                project_id="jt",
                bullets=[
                    bullet(
                        "Built an AI career platform with a LangGraph workflow; reached 480+ users.",
                        "proj:jt:b1",
                    )
                ],
            )
        ],
        skills=["Python", "Redis", "SQL", ".NET Core", "LangGraph", "Kafka"],
    )
    res = check_resume(r, PROFILE, TODAY)
    assert res.ok, res.short()
    assert res.violations == [] and res.short() == ""


def test_verbatim_bullets_always_pass() -> None:
    for exp in PROFILE.experiences:
        for b in exp.bullets:
            r = with_bullet(b.text, f"exp:{exp.id}:{b.id}", exp=exp.id)
            assert check_resume(r, PROFILE, TODAY).ok, (exp.id, b.id)


def test_rewording_with_the_same_facts_passes() -> None:
    r = with_bullet(
        "Moved operator callbacks onto a Redis-backed async pipeline, scaling Metro bookings 16x.",
        "exp:ixigo:b1",
    )
    assert check_resume(r, PROFILE, TODAY).ok


def test_plural_and_possessive_forms_are_not_flagged() -> None:
    r = with_bullet(
        "Scaled bookings with idempotency key handling in the Metro pipelines.", "exp:ixigo:b1"
    )
    assert check_resume(r, PROFILE, TODAY).ok


# ---- sources --------------------------------------------------------------------------------------


def test_unknown_missing_and_wrong_owner_sources() -> None:
    assert "unknown_source" in kinds(with_bullet("Scaled Metro bookings 16x.", "exp:ixigo:b99"))
    with pytest.raises(ValueError):
        bullet("x")  # at least one source id is required by the schema itself
    r = with_bullet(
        "Built a config-driven plan listing system.", "exp:pb:b1"
    )  # pb bullet inside ixigo
    assert "source_wrong_owner" in kinds(r)
    r = with_bullet("Scaled Metro bookings 16x.", "exp:ixigo:b1", "exp:pb:b1")  # mixing employers
    assert "source_wrong_owner" in kinds(r)


def test_a_skill_source_must_be_linked_to_the_bullets_own_experience() -> None:
    r = with_bullet(
        "Scaled Metro bookings 16x.", "exp:ixigo:b1", "skill:net-core"
    )  # .NET Core is Policybazaar's
    assert "source_wrong_owner" in kinds(r)
    r = with_bullet("Scaled Metro bookings 16x with Redis.", "exp:ixigo:b1", "skill:redis")
    assert check_resume(r, PROFILE, TODAY).ok


def test_unknown_experience_project_and_duplicates() -> None:
    assert "unknown_experience" in kinds(
        resume(experiences=[TailoredExperience(experience_id="google", bullets=[])])
    )
    twice = [
        TailoredExperience(experience_id="ixigo", bullets=[]),
        TailoredExperience(experience_id="ixigo", bullets=[]),
    ]
    assert "duplicate_experience" in kinds(resume(experiences=twice))
    assert "unknown_project" in kinds(
        resume(projects=[TailoredProject(project_id="nope", bullets=[])])
    )
    dup = [
        TailoredProject(project_id="jt", bullets=[]),
        TailoredProject(project_id="jt", bullets=[]),
    ]
    assert "duplicate_project" in kinds(resume(projects=dup))


# ---- numbers, dates, tools, employers, proper nouns ------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Scaled Metro bookings 20x.",  # wrong number
        "Scaled Metro bookings 16x for 5M users.",  # invented number
        "Scaled Metro bookings 16x in 2019.",  # invented year
        "Issued ~3M coupons at 99.9% success.",  # near miss
        "Scaled bookings 16 percent.",  # 16 without the x
    ],
)
def test_numbers_and_years_must_be_in_the_cited_sources(text: str) -> None:
    assert "number_not_in_sources" in kinds(with_bullet(text, "exp:ixigo:b1"))


def test_number_forms_commas_plus_and_ranges_match() -> None:
    r = with_bullet(
        "Handled 100,000+ records daily and 50–55K bookings.", "exp:ixigo:b1", "exp:ixigo:b3"
    )
    assert "number_not_in_sources" in kinds(r)  # 100,000 is not the 100K of the source
    r = with_bullet("Scaled to 50–55K/day, up from 3K, a 16x gain.", "exp:ixigo:b1")
    assert check_resume(r, PROFILE, TODAY).ok


@pytest.mark.parametrize(
    "tool",
    [
        "Kubernetes",
        "Terraform",
        "AWS",
        "Spring Boot",
        "Kafka",
        "TensorFlow",
        "Node.js",
        "Go",
        "C++",
    ],
)
def test_invented_tools_are_rejected(tool: str) -> None:
    if tool == "Kafka":
        pytest.skip("Kafka is listed in this profile: covered by the listed-skill tests")
    assert kinds(with_bullet(f"Scaled Metro bookings 16x using {tool}.", "exp:ixigo:b1")) != []


def test_lowercase_tool_names_are_caught_too() -> None:
    r = with_bullet("scaled metro bookings 16x on kubernetes with terraform", "exp:ixigo:b1")
    assert "tool_not_in_sources" in kinds(r)


def test_go_the_language_is_caught_but_go_the_word_is_not() -> None:
    assert "tool_not_in_sources" in kinds(
        with_bullet("Scaled Metro bookings 16x with Go services.", "exp:ixigo:b1")
    )
    assert check_resume(
        with_bullet("Scaled Metro bookings 16x to go live faster.", "exp:ixigo:b1"), PROFILE, TODAY
    ).ok


def test_another_employer_or_unknown_proper_noun_is_rejected() -> None:
    assert "term_not_in_sources" in kinds(
        with_bullet("Scaled Metro bookings 16x at Google for Uber riders.", "exp:ixigo:b1")
    )
    assert "employer_not_in_sources" in kinds(
        with_bullet("Scaled Metro bookings 16x, as at Policybazaar.", "exp:ixigo:b1")
    )
    assert "term_not_in_sources" in kinds(
        with_bullet("Scaled Metro bookings 16x using SOLID and TDD.", "exp:ixigo:b1")
    )


def test_inner_capital_and_digit_tokens_count_as_terms() -> None:
    # gRPC is a known tool: reported as a tool; "ZooKeeper" is only recognisable by its inner capital
    assert "tool_not_in_sources" in kinds(
        with_bullet("Scaled Metro bookings 16x with gRPC-gateway.", "exp:ixigo:b1")
    )
    assert "term_not_in_sources" in kinds(
        with_bullet("Scaled Metro bookings 16x coordinated by ZooKeeper.", "exp:ixigo:b1")
    )
    assert "term_not_in_sources" in kinds(
        with_bullet("Scaled Metro bookings 16x on Python3 runtimes.", "exp:ixigo:b1")
    )


def test_the_pronoun_i_is_not_a_claim() -> None:
    # essays are written in the first person; "I" mid-sentence must not read as a proper noun
    assert "term_not_in_sources" not in kinds(
        with_bullet("Scaled Metro bookings 16x, and I owned the Redis pipeline.", "exp:ixigo:b1")
    )
    assert "term_not_in_sources" in kinds(
        with_bullet("Scaled Metro bookings 16x, and Zorblax owned the pipeline.", "exp:ixigo:b1")
    )


def test_first_word_capitalisation_alone_is_not_a_claim() -> None:
    assert check_resume(
        with_bullet(
            "Designed a Redis-backed async pipeline that scaled Metro bookings 16x.", "exp:ixigo:b1"
        ),
        PROFILE,
        TODAY,
    ).ok
    assert check_resume(
        with_bullet(
            "Scaled Metro bookings 16x. Automated reconciliation.", "exp:ixigo:b1", "exp:ixigo:b3"
        ),
        PROFILE,
        TODAY,
    ).ok


def test_the_experiences_own_role_and_dates_count_as_context() -> None:
    r = with_bullet(
        "Worked as Software Engineer 2 since 2025 and scaled Metro bookings 16x.", "exp:ixigo:b1"
    )
    assert check_resume(r, PROFILE, TODAY).ok
    assert "number_not_in_sources" in kinds(
        with_bullet("Worked there since 2021, scaling Metro bookings 16x.", "exp:ixigo:b1")
    )


def test_the_same_problem_is_reported_once_per_claim() -> None:
    r = with_bullet("Kubernetes on Kubernetes and Kubernetes again, 16x.", "exp:ixigo:b1")
    assert (
        sum(1 for v in check_resume(r, PROFILE, TODAY).violations if "ubernetes" in v.detail) == 1
    )


# ---- listed skills (docs/phase2_requirements.md) ---------------------------------------------------


def test_a_listed_skill_may_be_in_the_skills_section() -> None:
    assert check_resume(resume(skills=["Python", "Kafka", "Docker"]), PROFILE, TODAY).ok


def test_a_listed_skill_may_not_be_claimed_in_a_bullet() -> None:
    r = with_bullet("Scaled Metro bookings 16x using Kafka streams.", "exp:ixigo:b1")
    assert "listed_skill_claim" in kinds(r)
    assert "tool_not_in_sources" not in kinds(r)  # reported as the more specific kind


def test_citing_the_listed_skill_fact_does_not_launder_the_claim() -> None:
    r = with_bullet("Scaled Metro bookings 16x using Kafka streams.", "exp:ixigo:b1", "skill:kafka")
    assert "listed_skill_claim" in kinds(r)
    r = resume(
        summary="Engineer with hands-on Docker and Kafka experience.",
        summary_source_ids=["skill:docker", "skill:kafka"],
    )
    assert "listed_skill_claim" in kinds(r)


def test_a_listed_skill_is_fine_in_a_bullet_that_really_mentions_it() -> None:
    prof = PROFILE.model_copy(deep=True)
    prof.experiences[0].bullets[0].text += " Deployed with Kafka consumers."
    r = with_bullet("Deployed Kafka consumers while scaling Metro bookings 16x.", "exp:ixigo:b1")
    assert check_resume(r, prof, TODAY).ok  # the source bullet itself shows use


# ---- summary and skills ----------------------------------------------------------------------------


def test_summary_numbers_must_come_from_the_derived_years_fact() -> None:
    assert check_resume(resume(), PROFILE, TODAY).ok
    assert "number_not_in_sources" in kinds(
        resume(summary="Engineer with 5 years of experience.", summary_source_ids=[DERIVED_YEARS])
    )
    assert "number_not_in_sources" in kinds(
        resume(summary="Engineer with 2+ years of experience.", summary_source_ids=[DERIVED_YEARS])
    )


def test_summary_needs_valid_sources() -> None:
    assert "unknown_source" in kinds(resume(summary_source_ids=["exp:nope"]))
    assert "term_not_in_sources" in kinds(
        resume(summary="Engineer at Stripe.", summary_source_ids=[DERIVED_YEARS])
    )


def test_skills_must_exist_and_not_repeat() -> None:
    assert "skill_not_in_profile" in kinds(resume(skills=["Python", "Kubernetes"]))
    assert "duplicate_skill" in kinds(resume(skills=["Python", "python"]))
    assert check_resume(resume(skills=["Python", ".NET Core", "SQL"]), PROFILE, TODAY).ok


def test_result_helpers() -> None:
    res = check_resume(
        with_bullet("Scaled bookings 99x on Kubernetes at Google.", "exp:ixigo:b1"), PROFILE, TODAY
    )
    assert not res.ok and len(res.violations) >= 3
    text = res.short(limit=2)
    assert "[experience:ixigo#1]" in text and "and " in text and "more" in text


# ---- facts ----------------------------------------------------------------------------------------


def test_facts_include_a_derived_years_fact_and_hide_contact_data_from_models() -> None:
    facts = fact_map(PROFILE, TODAY)
    assert facts[DERIVED_YEARS] == "2.4 years of professional experience"
    visible = llm_visible_facts(PROFILE, TODAY)
    assert DERIVED_YEARS in visible and "exp:ixigo:b1" in visible and "skill:python" in visible
    blob = " ".join(visible.values()) + " ".join(visible)
    for secret in ("jane@roe.example", "99999", "Jane Roe", "linkedin.com"):
        assert secret not in blob
    assert not any(k.startswith(("contact.", "link:")) for k in visible)


def test_listed_only_skills() -> None:
    assert listed_only_skills(PROFILE) == {"kafka": "Kafka", "docker": "Docker"}
