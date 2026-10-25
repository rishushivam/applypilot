"""The user's own role-specific summaries: chosen by code, accepted only if grounded in the profile."""

from __future__ import annotations

from test_resume import PROFILE, TODAY

from applypilot.core.config import TailorConfig
from applypilot.profile.schema import Profile
from applypilot.resume.extras import SummaryVariant
from applypilot.tailor.assemble import assemble, impact
from applypilot.tailor.summary import MAX_LEN, choose_summary, focus_hits, render_text

BASE = assemble(PROFILE, {}, TailorConfig(min_relevance=0), TODAY)

DEFAULT = SummaryVariant(
    name="default",
    text="Backend engineer with {years} years at ixigo and Policybazaar. Redis, Python, .NET Core.",
)
BOOKING = SummaryVariant(
    name="booking",
    focus=["booking", "bookings"],
    text="Backend engineer improving booking services at ixigo with Redis and Python.",
)
AI = SummaryVariant(
    name="ai", focus=["llm", "ai"], text="Built an AI career platform with LangGraph at ixigo."
)


def pick(variants: list[SummaryVariant], title: str = "", desc: str = "") -> str | None:
    c = choose_summary(variants, PROFILE, BASE, title, desc, TODAY)
    return c.name if c else None


# ---- selection is plain code -----------------------------------------------------------------------


def test_title_words_count_triple_and_description_words_once() -> None:
    assert focus_hits(BOOKING, "Booking Platform Engineer", "") == 3
    assert focus_hits(BOOKING, "Engineer", "we run bookings at scale") == 1
    assert focus_hits(BOOKING, "Engineer", "payments") == 0
    assert focus_hits(AI, "Engineer", "an unrelated daily workflow") == 0  # whole words only


def test_the_best_matching_variant_wins_and_the_default_is_the_fallback() -> None:
    assert pick([DEFAULT, BOOKING, AI], "Booking Engineer") == "booking"
    assert pick([DEFAULT, BOOKING, AI], "Engineer", "uses an LLM") == "ai"
    assert pick([DEFAULT, BOOKING, AI], "Engineer", "nothing relevant here") == "default"
    assert pick([BOOKING], "Engineer", "nothing relevant") is None  # no default, no match
    assert pick([], "Booking Engineer") is None


def test_years_come_from_the_profile_never_from_the_text() -> None:
    assert "{years}" not in render_text(DEFAULT, PROFILE, TODAY)
    assert "2.4 years" in render_text(DEFAULT, PROFILE, TODAY)


# ---- grounding: nothing the profile does not contain may get through ------------------------------


def _skipped(variant: SummaryVariant, title: str = "x") -> str:
    c = choose_summary([variant, DEFAULT], PROFILE, BASE, title, "", TODAY)
    assert c is not None and c.name == "default"  # fell back to the grounded default
    return c.skipped.get(variant.name, "")


def test_an_invented_number_is_rejected() -> None:
    v = SummaryVariant(
        name="liar", focus=["x"], text="Scaled booking services 100x at ixigo with Redis."
    )
    assert "100" in _skipped(v)


def test_an_invented_employer_or_tool_is_rejected() -> None:
    employer = SummaryVariant(
        name="employer", focus=["x"], text="Backend engineer at Google with Redis."
    )
    tool = SummaryVariant(
        name="tool", focus=["x"], text="Backend engineer at ixigo running Kubernetes."
    )
    assert _skipped(employer) and "google" in _skipped(employer).lower()
    assert _skipped(tool) and "kubernetes" in _skipped(tool).lower()


def test_too_long_or_empty_text_is_rejected() -> None:
    long = SummaryVariant(name="long", focus=["x"], text="Redis. " * (MAX_LEN // 5))
    assert "longer" in _skipped(long)


def test_the_users_own_listed_skill_is_allowed_but_only_that_rule_is_relaxed() -> None:
    p = PROFILE.model_copy(deep=True)
    p.skills.append(
        type(p.skills[0])(name="Kafka", listed=True)
    )  # in the skills section, tied to no role
    base = assemble(p, {}, TailorConfig(min_relevance=0), TODAY)
    ok = SummaryVariant(name="kafka", focus=["x"], text="Backend engineer at ixigo. Redis, Kafka.")
    bad = SummaryVariant(
        name="bad", focus=["x"], text="Backend engineer at ixigo. Redis, Kafka, 99x."
    )
    assert choose_summary([ok], p, base, "x", "", TODAY).name == "kafka"  # type: ignore[union-attr]
    got = choose_summary([bad, DEFAULT], p, base, "x", "", TODAY)
    assert got is not None and got.name == "default" and "99" in got.skipped["bad"]


def test_sources_are_profile_facts_only_never_contact_data() -> None:
    c = choose_summary([DEFAULT], PROFILE, BASE, "", "", TODAY)
    assert c is not None
    assert all(s == "derived:years" or s.startswith(("exp:", "proj:")) for s in c.source_ids)
    assert not any("contact" in s or "link" in s for s in c.source_ids)


def test_an_empty_profile_experience_list_does_not_crash() -> None:
    p = Profile.model_validate(
        {"contact": {"name": "A", "email": "a@b.example"}, "experiences": [], "skills": []}
    )
    b = assemble(p, {}, TailorConfig(min_relevance=0), TODAY)
    got = choose_summary([DEFAULT], p, b, "", "", TODAY)
    assert got is None or got.name == "default"  # never raises


# ---- bullets: measurable results break relevance ties ----------------------------------------------


def test_impact_counts_distinct_measurable_results() -> None:
    assert impact("Scaled bookings 16x (3K to 50K/day) at 99.9% success") == 4
    assert impact("Built a thing") == 0 and impact("same 5 and 5") == 1


def test_relevance_still_beats_impact_and_ties_go_to_the_most_measurable_bullet() -> None:
    p = PROFILE.model_copy(deep=True)
    p.experiences[0].bullets = [
        type(p.experiences[0].bullets[0])(id="plain", text="Owned on-call for booking services."),
        type(p.experiences[0].bullets[0])(id="big", text="Cut incidents 40% and latency 3x."),
        type(p.experiences[0].bullets[0])(id="relevant", text="Maintained docs."),
    ]
    levels = {"exp:ixigo:plain": 1, "exp:ixigo:big": 1, "exp:ixigo:relevant": 2}
    t = assemble(p, levels, TailorConfig(min_relevance=0, bullets_recent=3), TODAY)
    order = [b.source_ids[0].split(":")[-1] for b in t.experiences[0].bullets]
    assert order == ["relevant", "big", "plain"]  # relevance first, then the measurable one
