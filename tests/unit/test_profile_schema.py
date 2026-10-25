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


# ---- fix 1: blank values are NOT answers ---------------------------------------------------------


def test_blank_and_whitespace_core_fields_count_as_unanswered_everywhere() -> None:
    fa = FixedAnswers.model_validate(
        {
            "work_authorization": "   ",
            "notice_period": "",
            "salary_expectation": "\t\n",
            "relocation": "Open to relocation",
            "needs_sponsorship": False,
            "demographics": {"gender": "  ", "pronouns": "they/them"},
            "extra": {"visa": "", "note": " kept "},
        }
    )
    assert fa.keys() == ["needs_sponsorship", "relocation", "demographics.pronouns", "extra.note"]
    for key in (
        "work_authorization",
        "notice_period",
        "salary_expectation",
        "demographics.gender",
        "extra.visa",
    ):
        assert fa.get(key) is None
    assert fa.get("extra.note") == "kept"  # surrounding whitespace is trimmed
    assert sorted(fa.sensitive_values()) == ["No", "Open to relocation", "kept", "they/them"]
    assert "" not in fa.sensitive_values() and not any(
        v.strip() == "" for v in fa.sensitive_values()
    )


def test_answers_are_trimmed_and_false_is_a_real_answer() -> None:
    fa = FixedAnswers.model_validate(
        {"work_authorization": "  Authorized  ", "needs_sponsorship": False}
    )
    assert fa.get("work_authorization") == "Authorized" and fa.get("needs_sponsorship") == "No"


def test_unanswered_lists_key_names_only() -> None:
    fa = FixedAnswers.model_validate(
        {
            "work_authorization": "SECRET-A",
            "notice_period": " ",
            "demographics": {"gender": "SECRET-G"},
        }
    )
    core, optional = fa.unanswered()
    assert core == ["needs_sponsorship", "notice_period", "salary_expectation", "relocation"]
    assert "demographics.gender" not in optional and "demographics.pronouns" in optional
    assert "SECRET" not in repr((core, optional)) and "SECRET" not in repr(fa)


def test_check_command_lists_unanswered_keys_by_name_and_never_prints_values(
    tmp_path: Any, monkeypatch: Any
) -> None:
    from typer.testing import CliRunner

    from applypilot import cli

    data = tmp_path / "data"
    data.mkdir()
    (data / "fixed_answers.yaml").write_text(
        "work_authorization: SECRET-WORK-AUTH\nnotice_period: '   '\nsalary_expectation: SECRET-SALARY\n"
        "demographics:\n  gender: SECRET-GENDER\n"
    )
    monkeypatch.setattr(cli, "_run", lambda _name: None)
    r = CliRunner().invoke(cli.app, ["check", "--config", str(tmp_path / "config.yaml")])
    assert r.exit_code == 0
    assert "UNANSWERED core keys" in r.output
    for name in ("needs_sponsorship", "notice_period", "relocation"):
        assert name in r.output
    assert "work_authorization" not in r.output.split("UNANSWERED core keys")[1].split("\n")[0]
    assert (
        "SECRET" not in r.output and "SECRET" not in r.stderr_bytes.decode()
        if hasattr(r, "stderr_bytes")
        else True
    )


def test_check_command_handles_a_missing_or_broken_fixed_answers_file(tmp_path: Any) -> None:
    from applypilot.cli import fixed_answers_lines

    assert "not found" in fixed_answers_lines(tmp_path / "nope.yaml")[0]
    bad = tmp_path / "bad.yaml"
    bad.write_text("favorite_color: SECRET-BLUE\n")  # unknown key: invalid file
    line = fixed_answers_lines(bad)[0]
    assert "could not be read" in line and "SECRET" not in line


def test_an_unquoted_yaml_yes_or_no_is_read_as_that_word() -> None:
    from applypilot.profile.fixed_answers import FixedAnswers

    fa = FixedAnswers.model_validate({"work_authorization": True, "relocation": False})
    assert fa.get("work_authorization") == "Yes" and fa.get("relocation") == "No"
