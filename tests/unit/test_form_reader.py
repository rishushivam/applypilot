from pathlib import Path
from typing import Any

from helpers_apply import (
    FIXED,
    PROFILE,
    TODAY,
    FakeDriver,
    add_tailored_job,
    driver_factory,
    make_factory,
)

from applypilot.apply import action_cache, service
from applypilot.apply.form_reader import fingerprint, schema_from_controls
from applypilot.core.db import session_scope
from applypilot.core.models import Job
from applypilot.discovery.base import FormSchema

LEVER = [
    {
        "kind": "text",
        "name": "name",
        "id": "",
        "label": "Full name",
        "required": True,
        "options": [],
    },
    {"kind": "text", "name": "email", "id": "", "label": "Email", "required": True, "options": []},
    {
        "kind": "file",
        "name": "resume",
        "id": "resume-upload-input",
        "label": "Resume/CV",
        "required": True,
        "options": [],
    },
    {
        "kind": "text",
        "name": "urls[LinkedIn]",
        "id": "",
        "label": "LinkedIn URL",
        "required": False,
        "options": [],
    },
    {
        "kind": "radio",
        "name": "eeo[gender]",
        "id": "",
        "label": "Gender",
        "required": False,
        "options": [
            {"label": "Male", "value": "Male"},
            {"label": "Decline to self-identify", "value": "d"},
        ],
    },
    {
        "kind": "select",
        "name": "cards[x][field0]",
        "id": "",
        "label": "Are you authorized to work in India?",
        "required": True,
        "options": [{"label": "Yes", "value": "Yes"}, {"label": "No", "value": "No"}],
    },
    {
        "kind": "text",
        "name": "",
        "id": "",
        "label": "",
        "required": False,
        "options": [],
    },  # nothing to address it by
    {
        "kind": "text",
        "name": "email",
        "id": "",
        "label": "Email again",
        "required": False,
        "options": [],
    },  # duplicate name
]


def test_controls_become_a_schema_with_code_classified_sensitive_fields() -> None:
    s = schema_from_controls(LEVER, "lever", "paytm", "abc")
    assert s.source == "browser" and s.readable
    by = {f.name: f for f in s.fields}
    assert list(by) == [
        "name",
        "email",
        "resume",
        "urls[LinkedIn]",
        "eeo[gender]",
        "cards[x][field0]",
    ]
    assert by["resume"].type == "file" and by["eeo[gender]"].type == "single_select"
    assert (
        by["eeo[gender]"].sensitive and by["cards[x][field0]"].sensitive
    )  # decided by code, not the ATS
    assert not by["name"].sensitive and by["name"].required and not by["urls[LinkedIn]"].required


def test_an_unnamed_control_with_a_label_is_addressed_by_that_label_and_an_empty_page_is_unreadable() -> (
    None
):
    s = schema_from_controls(
        [
            {
                "kind": "text",
                "name": "",
                "id": "",
                "label": "Why Notion?",
                "required": True,
                "options": [],
            }
        ],
        "ashby",
        "notion",
        "u",
    )
    assert s.fields[0].name == "label:why-notion"
    empty = schema_from_controls([], "ashby", "notion", "u")
    assert not empty.readable and not empty.fields


def test_the_fingerprint_is_stable_and_changes_with_the_form() -> None:
    a = fingerprint(["INPUT|text|name|", "INPUT|file|resume|x"])
    assert a == fingerprint(["INPUT|text|name|", "INPUT|file|resume|x"])
    assert a != fingerprint(["INPUT|text|name|", "INPUT|file|resume|x", "TEXTAREA||q|"])


def test_the_action_cache_stores_only_valid_schemas(tmp_path: Path) -> None:
    factory = make_factory(tmp_path)
    good = schema_from_controls(LEVER, "lever", "paytm", "abc")
    with session_scope(factory) as s:
        assert action_cache.get(s, "lever", "fp1") is None
        assert action_cache.put(s, "lever", "fp1", good)
        assert not action_cache.put(
            s, "lever", "fp2", FormSchema(ats="lever", board="b", job_id="j", readable=False)
        )
    with session_scope(factory) as s:
        hit = action_cache.get(s, "lever", "fp1")
        assert hit is not None and len(hit.fields) == 6
        assert (
            action_cache.get(s, "ashby", "fp1") is None
            and action_cache.get(s, "lever", "fp2") is None
        )


class Adapter:
    ats = "lever"

    def get_form_schema(self, ref: Any) -> FormSchema:
        return FormSchema(
            ats="lever", board="paytm", job_id="abc", readable=False, note="no public schema"
        )


def test_a_lever_form_is_read_from_the_page_then_filled_and_the_shape_is_cached(
    tmp_path: Path,
) -> None:
    factory = make_factory(tmp_path)
    add_tailored_job(
        factory, tmp_path, "https://jobs.lever.co/paytm/abc/apply", job_id="lever:paytm:abc"
    )
    with session_scope(factory) as s:
        j = s.get(Job, "lever:paytm:abc")
        assert j is not None
        j.ats = "lever"
        j.meta_json = j.meta_json.replace('"ats":"greenhouse"', '"ats":"lever"')
    driver = FakeDriver()
    driver.schema_to_read = schema_from_controls(LEVER, "lever", "paytm", "abc")
    driver.fingerprint = "shape-1"
    with session_scope(factory) as s:
        res = service.prepare_application(
            s, "lever:paytm:abc", profile=PROFILE, fixed=FIXED, today=TODAY, adapter=Adapter(),  # type: ignore[arg-type]
            open_driver=driver_factory(driver), shots_dir=tmp_path / "shots",
        )  # fmt: skip
    assert res.state == "awaiting_review", res.reason
    with session_scope(factory) as s:
        pkg = service.load_package(service.latest_application(s, "lever:paytm:abc"))  # type: ignore[arg-type]
        assert action_cache.get(s, "lever", "shape-1") is not None
    by = {f.name: f for f in pkg.fields}
    assert by["name"].value == "Jane Roe" and by["email"].value == "jane@roe.example"
    assert (
        by["resume"].source == "resume" and by["eeo[gender]"].source == "fixed_answers"
    )  # sensitive: only from FixedAnswers


def test_a_survey_is_sensitive_whatever_its_question_says() -> None:
    controls = [
        {
            "kind": "radio", "name": "surveysResponses[abc][responses][field0]", "id": "",
            "label": "What is your age range?", "required": False,
            "options": [{"label": "17 or younger", "value": "a"}],
        },
        {"kind": "text", "name": "eeo[x]", "id": "", "label": "Anything", "required": False, "options": []},
    ]  # fmt: skip
    schema = schema_from_controls(controls, "lever", "b", "1")
    assert all(f.sensitive and f.section == "compliance" for f in schema.fields)


def test_an_ashby_yes_no_pair_is_one_single_select_with_two_options() -> None:
    controls = [
        {
            "kind": "yesno", "name": "q1", "id": "", "path": "q1",
            "label": "Do you require sponsorship?", "required": True,
            "options": [{"label": "Yes", "value": "yes"}, {"label": "No", "value": "no"}],
        }
    ]  # fmt: skip
    (f,) = schema_from_controls(controls, "ashby", "b", "1").fields
    assert (
        f.type == "single_select" and f.sensitive and [o.label for o in f.options] == ["Yes", "No"]
    )


def test_a_control_with_only_a_field_path_is_addressed_by_it() -> None:
    controls = [{"kind": "text", "name": "", "id": "", "path": "_systemfield_location", "label": "Location", "required": True, "options": []}]  # fmt: skip
    (f,) = schema_from_controls(controls, "ashby", "b", "1").fields
    assert f.name == "_systemfield_location"


def test_city_spellings_and_country_codes_compare_equal() -> None:
    from applypilot.apply.mapper import other_spelling, place_words

    assert place_words("Gurgaon, Haryana, IND")[0] == place_words("Gurugram, India")[0]
    assert set(place_words("Gurugram, India")) <= set(place_words("Gurgaon, Haryana, India"))
    assert other_spelling("Gurugram") == "gurgaon" and other_spelling("Pune") is None
