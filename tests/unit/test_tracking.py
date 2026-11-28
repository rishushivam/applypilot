"""Application tracking: an unconfirmed submit can be settled from the web UI, and a Submit pressed
in the browser extension is recorded (as unconfirmed: a click is not proof the site accepted it)."""

from typing import Any

from test_apply_cli import env  # noqa: F401
from test_extension_api import auth, client, hooks
from test_web_app import login, make_client, post

from applypilot.core.db import session_scope
from applypilot.core.models import Event, Job
from applypilot.extension_service import ExtensionService
from applypilot.web.extension_api import PageInfo

UNCONFIRMED = "web:careers.example.com:abc123"


def add_job(env: dict[str, Any], jid: str, state: str) -> None:
    with session_scope(env["factory"]) as s:
        s.add(Job(id=jid, source="extension", company="Example", title="Engineer", state=state))
        s.add(Event(job_id=jid, from_state=None, to_state=state, note="test"))


def state_of(env: dict[str, Any], jid: str) -> str:
    with session_scope(env["factory"]) as s:
        job = s.get(Job, jid)
        assert job is not None
        return str(job.state)


# ---- settling an unconfirmed submit ------------------------------------------------------------


def test_manual_page_offers_sent_or_not_sent_for_an_unconfirmed_job(env: dict[str, Any]) -> None:
    add_job(env, UNCONFIRMED, "submitted_unconfirmed")
    add_job(env, "web:careers.example.com:fail", "needs_attention")
    c = make_client(env)
    login(c)
    page = c.get("/manual").text
    # the unconfirmed job asks the one question that matters; the failed one keeps Retry and Skip
    assert f"/manual/{UNCONFIRMED}/sent" in page and f"/manual/{UNCONFIRMED}/not-sent" in page
    assert f"/manual/{UNCONFIRMED}/retry" not in page and f"/manual/{UNCONFIRMED}/skip" not in page
    assert "/manual/web:careers.example.com:fail/retry" in page


def test_confirming_sent_moves_to_submitted_and_is_logged(env: dict[str, Any]) -> None:
    add_job(env, UNCONFIRMED, "submitted_unconfirmed")
    c = make_client(env)
    csrf = login(c)
    assert "ok=" in post(c, f"/manual/{UNCONFIRMED}/sent", csrf).headers["location"]
    assert state_of(env, UNCONFIRMED) == "submitted"
    with session_scope(env["factory"]) as s:
        last = s.query(Event).filter_by(job_id=UNCONFIRMED).order_by(Event.id.desc()).first()
        assert (
            last is not None and last.to_state == "submitted" and "confirmed" in (last.note or "")
        )


def test_not_sent_returns_the_job_to_needs_attention(env: dict[str, Any]) -> None:
    add_job(env, UNCONFIRMED, "submitted_unconfirmed")
    c = make_client(env)
    csrf = login(c)
    assert "ok=" in post(c, f"/manual/{UNCONFIRMED}/not-sent", csrf).headers["location"]
    assert state_of(env, UNCONFIRMED) == "needs_attention"


def test_confirming_a_job_in_another_state_is_refused_and_changes_nothing(
    env: dict[str, Any],
) -> None:
    add_job(env, "web:careers.example.com:x", "shortlisted")
    c = make_client(env)
    csrf = login(c)
    assert "err=" in post(c, "/manual/web:careers.example.com:x/sent", csrf).headers["location"]
    assert "err=" in post(c, "/manual/web:careers.example.com:nope/sent", csrf).headers["location"]
    assert state_of(env, "web:careers.example.com:x") == "shortlisted"


# ---- the extension reports a Submit -------------------------------------------------------------


def services(env: dict[str, Any]) -> ExtensionService:
    from test_learning import services as make

    return make(env)


def page(url: str = "https://careers.example.com/apply/1") -> PageInfo:
    return PageInfo(url=url, title="Engineer - Example", company="careers.example.com")


def test_a_submit_in_the_extension_is_tracked_as_unconfirmed_once(env: dict[str, Any]) -> None:
    svc = services(env)
    first = svc.applied(page())
    again = svc.applied(page())
    assert first["created"] is True and again["created"] is False
    assert first["id"] == again["id"] and first["state"] == "submitted_unconfirmed"
    with session_scope(env["factory"]) as s:
        job = s.get(Job, first["id"])
        assert job is not None and job.source == "extension" and job.ats == "web"
        assert job.apply_url == "https://careers.example.com/apply/1"
        assert s.query(Event).filter_by(job_id=first["id"]).count() == 1  # not logged twice
    # a different posting is a different record
    assert svc.applied(page("https://careers.example.com/apply/2"))["id"] != first["id"]


def test_a_known_job_is_never_moved_by_the_extension(env: dict[str, Any]) -> None:
    add_job(env, "greenhouse:acme:9", "shortlisted")
    with session_scope(env["factory"]) as s:
        job = s.get(Job, "greenhouse:acme:9")
        assert job is not None
        job.apply_url = "https://boards.greenhouse.io/acme/jobs/9"
    out = services(env).applied(page("https://boards.greenhouse.io/acme/jobs/9"))
    assert out == {"id": "greenhouse:acme:9", "state": "shortlisted", "created": False}
    assert state_of(env, "greenhouse:acme:9") == "shortlisted"


def test_applied_route_needs_the_token_and_a_valid_page(env: dict[str, Any]) -> None:
    c, token = client(env, hooks([]))
    body = {"url": "https://x.example/a", "title": "t", "company": "x.example"}
    assert c.post("/ext/applied", json=body).status_code == 401
    assert c.post("/ext/applied", json={"title": "no url"}, headers=auth(token)).status_code == 422
    ok = c.post("/ext/applied", json=body, headers=auth(token))
    assert ok.status_code == 200 and ok.json()["ok"] is True


# ---- job search list ---------------------------------------------------------------------------


def test_the_jobs_list_pages_without_a_hidden_cap_and_search_treats_wildcards_literally(
    env: dict[str, Any],
) -> None:
    from applypilot.web.jobs_query import PAGE

    with session_scope(env["factory"]) as s:
        for i in range(PAGE + 5):
            s.add(
                Job(id=f"x:b:{i}", source="x", company=f"Co{i}", title="Engineer", state="scored")
            )
        s.add(
            Job(
                id="x:b:pct",
                source="x",
                company="Acme",
                title="100% Remote Engineer",
                state="scored",
            )
        )
    c = make_client(env)
    login(c)
    first = c.get("/jobs").text
    assert "page 1 of 2" in first and "/jobs?view=matches" in first and "page=2" in first
    second = c.get("/jobs?page=2").text
    assert "page 2 of 2" in second and "page=1" in second
    assert "page 1 of" not in c.get("/jobs?q=Acme").text  # a short list is not paged
    # "%" is a plain character in the search, not "match anything"
    hit = c.get("/jobs?q=100%25").text
    assert "100% Remote Engineer" in hit and 'href="/jobs/x:b:1"' not in hit
    assert 'href="/jobs/x:b:1"' not in c.get("/jobs?q=_").text  # "_" does not match every character


def test_shots_refuses_a_dotted_job_id(env: dict[str, Any]) -> None:
    (env["root"] / "data" / "applications").mkdir(parents=True, exist_ok=True)
    (env["root"] / "data" / "leak.png").write_bytes(b"\x89PNG")
    c = make_client(env)
    login(c)
    assert c.get("/shots/../leak.png").status_code == 404
    assert c.get("/shots/%2e%2e/leak.png").status_code == 404


# ---- credentials that are not ASCII are refused, never a server error --------------------------


def test_non_ascii_cookie_csrf_and_bearer_are_refused_not_crashed(env: dict[str, Any]) -> None:
    c, token = client(env, hooks([]))
    assert c.get("/ext/ping", headers={"authorization": b"Bearer \xe9\xe9"}).status_code == 401  # type: ignore[arg-type]
    web = make_client(env)
    cookie_page = web.get("/jobs", headers={"cookie": b"ap_session=\xe9.\xe9"})  # type: ignore[arg-type]
    assert cookie_page.status_code == 303  # no session: sent to the login page
    csrf = login(web)
    assert csrf
    refused = web.post("/discover", content="csrf=%C3%A9")  # a non-ASCII token in the form
    assert refused.status_code == 403


# ---- a slow model call must not freeze the web app ----------------------------------------------


def test_a_slow_extension_call_does_not_block_other_requests(env: dict[str, Any]) -> None:
    import asyncio
    import time

    import httpx
    from test_extension_api import client as make_ext_client

    from applypilot.web.extension_api import ExtHooks

    def slow_ai(_req: Any) -> dict[str, Any]:
        time.sleep(0.6)  # a model call
        return {"text": "draft"}

    ext = ExtHooks(lambda r: [], slow_ai, lambda r: 0)
    web, token = make_ext_client(env, ext)
    transport = httpx.ASGITransport(app=web.app)

    async def go() -> tuple[float, float]:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            t0 = time.monotonic()
            ask = asyncio.create_task(
                c.post(
                    "/ext/ai",
                    json={"url": "https://x.example/a", "question": "Q"},
                    headers=auth(token),
                )
            )
            await asyncio.sleep(0.1)  # the call is now running
            health = await c.get("/healthz")
            health_took = time.monotonic() - t0
            assert health.status_code == 200
            assert (await ask).status_code == 200
            return health_took, time.monotonic() - t0

    health_took, total = asyncio.run(go())
    assert total >= 0.6 and health_took < 0.5  # /healthz answered while the model call ran
