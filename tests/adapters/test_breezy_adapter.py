import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from applypilot.discovery.base import AdapterError, BoardNotFound, Http, JobRef, UnsupportedUrl
from applypilot.discovery.breezy import BreezyAdapter

FX = Path(__file__).resolve().parents[1] / "fixtures" / "ats"
URL = "https://acme.breezy.hr/json"


def fx() -> Any:
    return json.loads((FX / "breezy_list.json").read_text())


def http(retries: int = 1) -> Http:
    return Http(retries=retries, sleep=lambda _s: None, resolver=lambda _h: ["93.184.216.34"])


@respx.mock
def test_maps_fields() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json=fx()))
    jobs = BreezyAdapter(http()).list_jobs("acme")
    first = fx()[0]
    assert len(jobs) == 3
    j = jobs[0]
    assert j.id == f"breezy:acme:{first['id']}" and j.job_id == first["id"]
    assert j.title == first["name"] and j.url == first["url"] == j.apply_url
    assert j.company == first["company"]["name"]
    assert j.location == first["location"]["name"]
    assert j.description == ""
    assert j.posted_at == "2026-07-27T03:24:57+00:00"
    assert BreezyAdapter(http()).parse_url(j.url).job_id == j.job_id


@respx.mock
def test_company_argument_and_hybrid_is_not_remote() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json=fx()))
    j = BreezyAdapter(http()).list_jobs("acme", company="Acme")[0]
    assert j.company == "Acme"
    assert j.remote is False  # is_remote true but remote_details says hybrid


@respx.mock
def test_remote_flag() -> None:
    data = fx()
    data[0]["location"] = {"name": "Anywhere", "is_remote": True}
    data[0]["locations"] = [data[0]["location"]]
    data[1]["location"] = {"name": "Austin", "is_remote": False}
    data[1]["locations"] = [data[1]["location"]]
    respx.get(URL).mock(return_value=httpx.Response(200, json=data))
    jobs = BreezyAdapter(http()).list_jobs("acme")
    assert jobs[0].remote is True and jobs[1].remote is None


@respx.mock
def test_empty_list() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json=[]))
    assert BreezyAdapter(http()).list_jobs("acme") == []


@respx.mock
def test_malformed_item_skipped() -> None:
    data = fx() + [{"id": "abcdef123456"}, "junk", {"name": "no id"}]
    respx.get(URL).mock(return_value=httpx.Response(200, json=data))
    assert len(BreezyAdapter(http()).list_jobs("acme")) == 3


@respx.mock
def test_hidden_characters_removed_from_title() -> None:
    data = fx()
    data[0]["name"] = "Eng​ineer"
    respx.get(URL).mock(return_value=httpx.Response(200, json=data))
    assert BreezyAdapter(http()).list_jobs("acme")[0].title == "Engineer"


@respx.mock
def test_404_and_bad_json() -> None:
    respx.get(URL).mock(return_value=httpx.Response(404))
    with pytest.raises(BoardNotFound):
        BreezyAdapter(http()).list_jobs("acme")
    respx.get(URL).mock(return_value=httpx.Response(200, text="<html>nope</html>"))
    with pytest.raises(AdapterError):
        BreezyAdapter(http()).list_jobs("acme")
    respx.get(URL).mock(return_value=httpx.Response(200, json={"a": 1}))
    with pytest.raises(AdapterError):
        BreezyAdapter(http()).list_jobs("acme")


def test_invalid_board_rejected() -> None:
    with pytest.raises(AdapterError):
        BreezyAdapter(http()).list_jobs("../evil")


def test_matches_and_parse_url() -> None:
    a = BreezyAdapter(http())
    good = "https://acme.breezy.hr/p/da464d516375-account-manager?x=1"
    assert a.matches(good)
    ref = a.parse_url(good)
    assert (ref.ats, ref.board, ref.job_id) == ("breezy", "acme", "da464d516375")
    assert not a.matches("https://breezy.hr/p/da464d516375")
    assert not a.matches("https://example.com/p/da464d516375")
    for bad in ("https://acme.breezy.hr/", "https://example.com/p/da464d516375-x"):
        with pytest.raises(UnsupportedUrl):
            a.parse_url(bad)


@respx.mock
def test_get_job_adds_the_page_description_and_form_is_unreadable() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json=fx()))
    other = fx()[1]
    page = respx.get(f"https://acme.breezy.hr/p/{other['id']}").mock(
        return_value=httpx.Response(200, text=JOB_PAGE)
    )
    a = BreezyAdapter(http())
    ref = JobRef(ats="breezy", board="acme", job_id=other["id"])
    job = a.get_job(ref)
    assert job.title == other["name"] and "book of accounts" in job.description
    assert page.call_count == 1
    assert a.get_form_schema(ref).readable is False
    respx.get("https://acme.breezy.hr/p/000000000000").mock(
        return_value=httpx.Response(404, text="")
    )
    with pytest.raises(AdapterError):
        a.get_job(JobRef(ats="breezy", board="acme", job_id="000000000000"))


JOB_PAGE = """<html><head>
<script type="application/ld+json">{"@type":"WebSite","name":"Acme"}</script>
<script type="application/ld+json">{"@type":"JobPosting","title":"Account Manager",
"description":"&lt;p&gt;Own the &lt;b&gt;book&lt;/b&gt; of accounts.&lt;/p&gt;"}</script>
</head><body></body></html>"""


@respx.mock
def test_detail_reads_the_description_from_the_job_page_in_one_request() -> None:
    first = fx()[0]
    route = respx.get(f"https://acme.breezy.hr/p/{first['id']}").mock(
        return_value=httpx.Response(200, text=JOB_PAGE)
    )
    ad = BreezyAdapter(http())
    posting = ad._posting("acme", first, None)
    out = ad.detail(posting)
    assert route.call_count == 1 and "book of accounts" in out.description
    assert "<" not in out.description and out.title == posting.title
    assert ad.has_detail_call


@respx.mock
def test_detail_without_a_job_posting_block_raises_and_bad_ids_are_refused() -> None:
    first = fx()[0]
    respx.get(f"https://acme.breezy.hr/p/{first['id']}").mock(
        return_value=httpx.Response(200, text="<html></html>")
    )
    ad = BreezyAdapter(http())
    with pytest.raises(AdapterError):
        ad.detail(ad._posting("acme", first, None))
    bad = ad._posting("acme", first, None).model_copy(update={"job_id": "../x"})
    with pytest.raises(AdapterError, match="invalid Breezy job id"):
        ad.detail(bad)
