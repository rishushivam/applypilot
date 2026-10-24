from typing import Any

import pytest
from pydantic import ValidationError

from applypilot.profile.fixed_answers import FixedAnswers, load_fixed_answers
from applypilot.profile.schema import Profile


def _profile(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "contact": {"name": "Jane Doe", "email": "jane@example.com"},
        "experiences": [
            {
                "id": "acme",
                "company": "Acme",
                "role": "Engineer",
                "start": "2021-03",
                "end": None,
                "bullets": [
                    {"id": "b1", "text": "Built the billing service in Python."},
                    {"id": "b2", "text": "Cut p99 latency by 40%."},
                ],
            },
            {
                "id": "globex",
                "company": "Globex",
                "role": "Intern",
                "start": "2020",
                "end": "2020-09",
                "bullets": [{"id": "b1", "text": "Wrote ETL jobs."}],
            },
        ],
        "skills": [
            {"name": "Python", "experience_ids": ["acme", "globex"]},
            {"name": "SQL", "experience_ids": ["globex"]},
        ],
    }
    base.update(over)
    return base


def test_valid_profile_parses() -> None:
    p = Profile.model_validate(_profile())
    assert p.experiences[0].bullets[1].id == "b2"


def test_fact_keys_are_unique_and_stable() -> None:
    facts = Profile.model_validate(_profile()).facts()
    assert facts["exp:acme:b1"] == "Built the billing service in Python."
    assert "exp:globex:b1" in facts  # same bullet id under another experience is fine
    assert facts["contact.email"] == "jane@example.com"
    assert facts["skill:python"] == "Python"
    assert len(facts) == len(set(facts))


def test_duplicate_experience_ids_rejected() -> None:
    d = _profile()
    d["experiences"][1]["id"] = "acme"
    with pytest.raises(ValidationError, match="unique"):
        Profile.model_validate(d)


def test_duplicate_bullet_ids_within_experience_rejected() -> None:
    d = _profile()
    d["experiences"][0]["bullets"][1]["id"] = "b1"
    with pytest.raises(ValidationError, match="unique"):
        Profile.model_validate(d)


def test_skill_must_reference_existing_experience() -> None:
    d = _profile()
    d["skills"][0]["experience_ids"] = ["acme", "nope"]
    with pytest.raises(ValidationError, match="nope"):
        Profile.model_validate(d)


def test_skill_must_be_linked_or_explicitly_listed() -> None:
    d = _profile()
    d["skills"][0] = {"name": "Rust"}
    with pytest.raises(ValidationError):
        Profile.model_validate(d)
    d["skills"][0] = {"name": "Rust", "listed": True}  # in the candidate's own skills section
    assert Profile.model_validate(d).skills[0].listed


def test_skill_can_link_to_project() -> None:
    d = _profile(projects=[{"id": "side", "name": "Side", "bullets": [{"id": "b1", "text": "x"}]}])
    d["skills"].append({"name": "Go", "project_ids": ["side"]})
    Profile.model_validate(d)
    d["skills"].append({"name": "Zig", "project_ids": ["ghost"]})
    with pytest.raises(ValidationError, match="ghost"):
        Profile.model_validate(d)


def test_duplicate_skill_names_rejected_case_insensitively() -> None:
    d = _profile()
    d["skills"].append({"name": "python", "experience_ids": ["acme"]})
    with pytest.raises(ValidationError, match="unique"):
        Profile.model_validate(d)


@pytest.mark.parametrize("bad", ["2021-13", "March 2021", "21-03", "2021-3"])
def test_bad_dates_rejected(bad: str) -> None:
    d = _profile()
    d["experiences"][0]["start"] = bad
    with pytest.raises(ValidationError):
        Profile.model_validate(d)


def test_bad_ids_and_blank_text_rejected() -> None:
    d = _profile()
    d["experiences"][0]["id"] = "Has Space"
    with pytest.raises(ValidationError):
        Profile.model_validate(d)
    d = _profile()
    d["experiences"][0]["bullets"][0]["text"] = "  "
    with pytest.raises(ValidationError):
        Profile.model_validate(d)


def test_unknown_fields_rejected() -> None:
    with pytest.raises(ValidationError):
        Profile.model_validate(_profile(salary_expectation="100k"))


def test_profile_has_no_fixed_answer_fields() -> None:
    assert not {"work_authorization", "needs_sponsorship", "demographics"} & set(
        Profile.model_fields
    )


def test_salary_range_must_be_ordered() -> None:
    with pytest.raises(ValidationError):
        Profile.model_validate(_profile(preferences={"salary_min": 10, "salary_max": 5}))


# ---- FixedAnswers --------------------------------------------------------------------------------


def test_fixed_answers_lookup_and_repr_hides_values() -> None:
    fa = FixedAnswers.model_validate(
        {
            "work_authorization": "Citizen",
            "needs_sponsorship": False,
            "notice_period": "30 days",
            "demographics": {"gender": "SECRET-VALUE"},
        }
    )
    assert fa.get("work_authorization") == "Citizen"
    assert fa.get("needs_sponsorship") == "No"
    assert fa.get("demographics.gender") == "SECRET-VALUE"
    assert fa.get("salary_expectation") is None and fa.get("demographics.race") is None
    assert "SECRET-VALUE" not in repr(fa) and "Citizen" not in repr(fa) and "Citizen" not in str(fa)
    assert "work_authorization" in repr(fa)


def test_fixed_answers_keys_listing() -> None:
    fa = FixedAnswers.model_validate({"notice_period": "1 month", "extra": {"visa_type": "H1B"}})
    assert set(fa.keys()) == {"notice_period", "extra.visa_type"}


def test_load_fixed_answers_missing_file_is_empty(tmp_path: Any) -> None:
    assert load_fixed_answers(tmp_path / "nope.yaml").keys() == []


def test_load_fixed_answers_from_yaml(tmp_path: Any) -> None:
    p = tmp_path / "fixed_answers.yaml"
    p.write_text("work_authorization: Citizen\nneeds_sponsorship: true\n")
    fa = load_fixed_answers(p)
    assert fa.get("needs_sponsorship") == "Yes"


def test_fixed_answers_unknown_top_level_key_rejected() -> None:
    with pytest.raises(ValidationError):
        FixedAnswers.model_validate({"favorite_color": "blue"})
