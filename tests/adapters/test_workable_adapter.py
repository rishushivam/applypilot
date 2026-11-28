import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from applypilot.discovery.base import AdapterError, BoardNotFound, Http, JobRef, UnsupportedUrl
from applypilot.discovery.workable import WorkableAdapter

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
PUBLIC = lambda _h: ["93.184.216.34"]  # noqa: E731  (tests never touch DNS)


def fx(name: str) -> Any:
    return json.loads((FX / name).read_text())


def http(retries: int = 1) -> Http:
    return Http(retries=retries, sleep=lambda _s: None, resolver=PUBLIC)


LIST = "https://apply.workable.com/api/v3/accounts/acme/jobs"
DETAIL = "https://apply.workable.com/api/v2/accounts/acme/jobs"


@respx.mock
def test_list_maps_fields() -> None:
    route = respx.post(LIST).mock(return_value=httpx.Response(200, json=fx("workable_list.json")))
    jobs = WorkableAdapter(http()).list_jobs("acme", company="Acme")
    assert json.loads(route.calls[0].request.content)["query"] == ""
    assert len(jobs) == 3
    j = jobs[0]
    raw = fx("workable_list.json")["results"][0]
    assert j.id == f"workable:acme:{raw['shortcode']}" and j.company == "Acme"
    assert j.title == raw["title"] and "France" in j.location
    assert j.url == f"https://apply.workable.com/acme/j/{raw['shortcode']}/"
    assert j.apply_url == j.url + "apply/"
    assert j.remote is True and j.departments == ["Product"]
    assert j.posted_at == "2026-09-21T00:00:00+00:00"
    assert j.description == ""  # the list has no descriptions


@respx.mock
def test_company_defaults_to_board() -> None:
    respx.post(LIST).mock(return_value=httpx.Response(200, json=fx("workable_list.json")))
    assert WorkableAdapter(http()).list_jobs("acme")[0].company == "acme"


@respx.mock
def test_pagination_sends_token_back_and_caps() -> None:
    first = {"results": [{"shortcode": "AAA", "title": "A"}], "nextPage": "tok1"}
    second = {"results": [{"shortcode": "BBB", "title": "B"}]}
    route = respx.post(LIST).mock(
        side_effect=[httpx.Response(200, json=first), httpx.Response(200, json=second)]
    )
    jobs = WorkableAdapter(http()).list_jobs("acme")
    assert [j.job_id for j in jobs] == ["AAA", "BBB"]
    assert json.loads(route.calls[1].request.content)["token"] == "tok1"  # noqa: S105


@respx.mock
def test_pagination_is_capped() -> None:
    from applypilot.discovery import workable

    route = respx.post(LIST).mock(
        return_value=httpx.Response(
            200, json={"results": [{"shortcode": "AAA", "title": "A"}], "nextPage": "t"}
        )
    )
    WorkableAdapter(http()).list_jobs("acme")
    assert route.call_count == workable.MAX_PAGES


@respx.mock
def test_empty_list() -> None:
    respx.post(LIST).mock(return_value=httpx.Response(200, json={"results": []}))
    assert WorkableAdapter(http()).list_jobs("acme") == []


@respx.mock
def test_malformed_item_is_skipped() -> None:
    data = {"results": ["junk", {"title": "no code"}, {"shortcode": "OK1", "title": "Fine"}]}
    respx.post(LIST).mock(return_value=httpx.Response(200, json=data))
    assert [j.job_id for j in WorkableAdapter(http()).list_jobs("acme")] == ["OK1"]


@respx.mock
def test_404_and_non_json() -> None:
    respx.post(LIST).mock(return_value=httpx.Response(404))
    with pytest.raises(BoardNotFound):
        WorkableAdapter(http()).list_jobs("acme")
    respx.post(LIST).mock(return_value=httpx.Response(200, text="<html>nope</html>"))
    with pytest.raises(AdapterError):
        WorkableAdapter(http()).list_jobs("acme")


def test_invalid_board_rejected() -> None:
    with pytest.raises(AdapterError):
        WorkableAdapter(http()).list_jobs("../evil")


@respx.mock
def test_remote_flag_values() -> None:
    data = {
        "results": [
            {"shortcode": "A1", "title": "a", "workplace": "hybrid", "remote": False},
            {"shortcode": "B1", "title": "b", "workplace": "on_site"},
            {"shortcode": "C1", "title": "c"},
        ]
    }
    respx.post(LIST).mock(return_value=httpx.Response(200, json=data))
    assert [j.remote for j in WorkableAdapter(http()).list_jobs("acme")] == [False, False, None]


@respx.mock
def test_get_job_has_plain_text_description() -> None:
    d = fx("workable_detail.json")
    d["description"] = "<p>Hello <b>world</b></p><script>x()</script>​<p>Two</p>"
    respx.get(f"{DETAIL}/DB4D7C0EC8").mock(return_value=httpx.Response(200, json=d))
    job = WorkableAdapter(http()).get_job(JobRef(ats="workable", board="acme", job_id="DB4D7C0EC8"))
    assert "Hello world" in job.description and "Two" in job.description
    assert "<" not in job.description and "​" not in job.description


def test_matches_and_parse_url() -> None:
    a = WorkableAdapter(http())
    url = "https://apply.workable.com/acme/j/db4d7c0ec8/"
    assert a.matches(url) and not a.matches("https://example.com/acme/j/X/")
    ref = a.parse_url(url)
    assert (ref.ats, ref.board, ref.job_id) == ("workable", "acme", "DB4D7C0EC8")
    assert a.parse_url("https://apply.workable.com/acme/j/DB4D7C0EC8/apply/").job_id == "DB4D7C0EC8"
    for bad in (
        "https://apply.workable.com/j/DB4D7C0EC8",  # short form: no slug, the API needs one
        "https://apply.workable.com/acme/",
        "https://evil.com/acme/j/DB4D7C0EC8/",
    ):
        with pytest.raises(UnsupportedUrl):
            a.parse_url(bad)


def test_form_schema_unreadable() -> None:
    ref = JobRef(ats="workable", board="acme", job_id="X")
    assert WorkableAdapter(http()).get_form_schema(ref).readable is False
