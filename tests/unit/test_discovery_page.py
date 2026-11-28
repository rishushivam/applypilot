"""The Discovery page: preferences, companies, add-by-name, runs, and what happens when things
are wrong. Nothing here touches the network (the probe is a fake)."""

import json
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from test_apply_cli import env  # noqa: F401
from test_web_app import PASSWORD, SECRET, login

from applypilot.core.config import load_config
from applypilot.core.db import session_scope
from applypilot.core.models import BoardStatus, Job, Score, Task
from applypilot.discovery.probe import BoardProbe
from applypilot.discovery.targets import Company, SearchCriteria, Targets, load_targets
from applypilot.web.app import WebDeps, create_app
from applypilot.web.security import hash_password

STRIPE = BoardProbe(
    name="Stripe",
    ats="greenhouse",
    board="stripe",
    open_jobs=40,
    matching=7,
    titles=["Backend Engineer"],
)


def make(
    env: dict[str, Any], probe: Any = None, targets: Targets | None = None, raw: str | None = None
) -> tuple[TestClient, Path]:
    data = env["root"] / "data"
    cfg = load_config(Path(env["cfg"]))
    path = data / cfg.config.paths.targets_file
    if raw is not None:
        path.write_text(raw)
    elif targets is not None:
        from applypilot.discovery.store import save_targets

        save_targets(path, targets)
    deps = WebDeps(
        factory=env["factory"], data_dir=data, config=cfg.config, password_hash=hash_password(PASSWORD),
        session_secret=SECRET, allowed_hosts=["testserver"], probe=probe or (lambda q, s: []),
    )  # fmt: skip
    return TestClient(create_app(deps), follow_redirects=False), path


def flash(r: Any) -> tuple[str, str]:
    loc = r.headers["location"]
    kind = "ok" if "?ok=" in loc else "err"
    return kind, unquote(loc.split("=", 1)[1].split("#")[0])


def send(c: TestClient, path: str, csrf: str, body: str = "") -> Any:
    return c.post(path, content=f"csrf={csrf}&{body}" if body else f"csrf={csrf}")


def co(name: str, board: str, **kw: Any) -> Company:
    return Company(name=name, ats="greenhouse", board=board, **kw)


def test_a_first_visit_explains_how_to_start_and_cannot_run_with_no_companies(
    env: dict[str, Any],
) -> None:
    c, _ = make(env)
    login(c)
    page = c.get("/discovery").text
    assert "Add companies" in page and "Find jobs now" in page and "No companies yet" in page
    assert "disabled" in page.split("Find jobs now")[0].rsplit("<button", 1)[1]
    assert "Suggested companies" in page and "Stripe" in page  # the starter list is there
    assert c.get("/").text.count("/discovery") >= 1  # reachable from every page's nav


def posting_json(jid: str, title: str, location: str = "Pune") -> str:
    ats, board, num = jid.split(":")
    return json.dumps(
        {
            "id": jid,
            "ats": ats,
            "board": board,
            "job_id": num,
            "company": "Stripe",
            "title": title,
            "location": location,
        }
    )


def test_saving_preferences_writes_the_file_keeps_a_backup_and_rechecks_waiting_jobs(
    env: dict[str, Any],
) -> None:
    c, path = make(
        env,
        targets=Targets(
            companies=[co("Stripe", "stripe")], search=SearchCriteria(roles=["old role"])
        ),
    )
    with session_scope(env["factory"]) as s:
        for jid, title, where, meta in (
            (
                "greenhouse:stripe:1",
                "Account Executive",
                "Gurugram",
                None,
            ),  # right place, wrong role
            ("greenhouse:stripe:2", "Backend Engineer", "Gurugram", None),  # fits
            (
                "greenhouse:stripe:3",
                "Account Executive",
                "Gurugram",
                "{}",
            ),  # an old row, no details
        ):
            s.add(
                Job(
                    id=jid,
                    source="d",
                    company="Stripe",
                    title=title,
                    location=where,
                    state="new",
                    meta_json=meta or posting_json(jid, title, where),
                )
            )
    csrf = login(c)
    body = (
        "roles=backend+engineer%0Aplatform+engineer&locations=Gurugram%2C+remote&tech_stack=Python%0ARedis"
        "&seniority=mid&seniority=senior&work_modes=remote&work_modes=hybrid&min_salary=2%2C000%2C000"
        "&salary_currency=inr&max_posting_age_days=45&excluded_title_keywords=intern&recheck=1"
    )
    r = send(c, "/discovery/preferences", csrf, body)
    kind, msg = flash(r)
    assert kind == "ok" and r.headers["location"].endswith("#preferences")
    saved = load_targets(path)
    assert saved.search.roles == [
        "backend engineer",
        "platform engineer",
    ] and saved.search.locations == ["Gurugram", "remote"]
    assert saved.search.seniority == ["mid", "senior"] and saved.search.work_modes == [
        "remote",
        "hybrid",
    ]
    assert (
        saved.search.min_salary,
        saved.search.salary_currency,
        saved.search.max_posting_age_days,
    ) == (2_000_000, "INR", 45)
    assert [x.name for x in saved.companies] == [
        "Stripe"
    ]  # saving preferences never touches companies
    assert list(path.parent.glob("targets.backup-*.yaml"))  # the previous file was kept
    assert "1 job(s) waiting" in msg  # only the readable one that no longer fits
    with session_scope(env["factory"]) as s:
        states = {j.id: j.state for j in s.query(Job).all()}
    assert states == {
        "greenhouse:stripe:1": "skipped",
        "greenhouse:stripe:2": "new",
        "greenhouse:stripe:3": "new",
    }
    page = c.get("/discovery").text
    assert "backend engineer" in page and "Redis" in page and 'value="INR"' in page


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ("min_salary=abc&salary_currency=INR", "whole number"),
        ("min_salary=100", "currency"),
        ("salary_currency=rupees", "3-letter"),
        ("max_posting_age_days=-4", "whole number"),
        ("max_posting_age_days=0", "max_posting_age_days"),
    ],
)
def test_bad_preferences_are_refused_with_a_reason_and_save_nothing(
    env: dict[str, Any], body: str, fragment: str
) -> None:
    c, path = make(env, targets=Targets(companies=[co("Stripe", "stripe")]))
    before = path.read_text()
    kind, msg = flash(send(c, "/discovery/preferences", login(c), body))
    assert kind == "err" and fragment in msg
    assert path.read_text() == before and not list(path.parent.glob("targets.backup-*"))


def test_a_name_is_checked_before_it_is_added_and_the_add_is_remembered(
    env: dict[str, Any],
) -> None:
    asked: list[tuple[str, SearchCriteria]] = []

    def fake(q: str, s: SearchCriteria) -> list[BoardProbe]:
        asked.append((q, s))
        return [STRIPE]

    c, path = make(
        env, probe=fake, targets=Targets(search=SearchCriteria(roles=["backend engineer"]))
    )
    csrf = login(c)
    r = send(c, "/discovery/company/probe", csrf, "query=Stripe")
    assert (
        r.status_code == 200
        and asked[0][0] == "Stripe"
        and asked[0][1].roles == ["backend engineer"]
    )
    assert "7</b> match your preferences" in r.text and "Backend Engineer" in r.text
    add = send(
        c, "/discovery/company/add", csrf, "name=Stripe&ats=greenhouse&board=stripe&region=global"
    )
    assert flash(add)[0] == "ok" and [(x.name, x.board) for x in load_targets(path).companies] == [
        ("Stripe", "stripe")
    ]
    again = send(c, "/discovery/company/probe", csrf, "query=Stripe")
    assert "Already added" in again.text
    dup = send(
        c, "/discovery/company/add", csrf, "name=Stripe&ats=greenhouse&board=STRIPE&region=global"
    )
    assert flash(dup)[0] == "err" and "already" in flash(dup)[1]
    assert len(load_targets(path).companies) == 1


def test_nothing_found_says_what_the_tool_can_read(env: dict[str, Any]) -> None:
    c, _ = make(env, probe=lambda q, s: [])
    page = send(c, "/discovery/company/probe", login(c), "query=Razorpay").text
    assert 'Nothing found for "Razorpay"' in page and "18 job-board systems" in page


def test_a_failing_probe_is_a_message_not_a_stack_trace(env: dict[str, Any]) -> None:
    def boom(q: str, s: SearchCriteria) -> list[BoardProbe]:
        raise RuntimeError("network down: secret detail")

    c, _ = make(env, probe=boom)
    r = send(c, "/discovery/company/probe", login(c), "query=Stripe")
    kind, msg = flash(r)
    assert kind == "err" and "Could not reach" in msg and "secret detail" not in msg
    assert flash(send(c, "/discovery/company/probe", login(c), "query=+++"))[0] == "err"


@pytest.mark.parametrize(
    "body",
    [
        "name=&ats=greenhouse&board=x",
        "name=X&ats=taleo&board=x",
        "name=X&ats=workday&board=x",  # a Workday board is tenant.wdN.site
        "name=X&ats=oracle&board=just-a-name",
        "name=X&ats=greenhouse&board=..%2F..%2Fetc",
        "name=X&ats=greenhouse&board=x&region=mars",
    ],
)
def test_adding_garbage_is_refused_and_nothing_is_written(env: dict[str, Any], body: str) -> None:
    c, path = make(env, targets=Targets())
    before = path.read_text()
    assert flash(send(c, "/discovery/company/add", login(c), body))[0] == "err"
    assert path.read_text() == before


def test_a_valid_workday_or_oracle_board_is_added(env: dict[str, Any]) -> None:
    c, path = make(env, targets=Targets())
    csrf = login(c)
    for body in (
        "name=NVIDIA&ats=workday&board=nvidia.wd5.NVIDIAExternalCareerSite",
        "name=Kotak&ats=oracle&board=hcbt.em2.CX",
    ):
        assert flash(send(c, "/discovery/company/add", csrf, body))[0] == "ok", body
    assert [x.ats for x in load_targets(path).companies] == ["workday", "oracle"]


def test_a_company_can_be_paused_resumed_and_removed(env: dict[str, Any]) -> None:
    c, path = make(env, targets=Targets(companies=[co("Stripe", "stripe"), co("Okta", "okta")]))
    csrf = login(c)
    key = "greenhouse:stripe:global"
    assert "paused" in flash(send(c, "/discovery/company/toggle", csrf, f"key={key}"))[1]
    assert [x.enabled for x in load_targets(path).companies] == [False, True]
    assert "Paused" in c.get("/discovery").text
    assert "on" in flash(send(c, "/discovery/company/toggle", csrf, f"key={key}"))[1]
    assert (
        "Removed Okta"
        in flash(send(c, "/discovery/company/remove", csrf, "key=greenhouse:okta:global"))[1]
    )
    assert [x.name for x in load_targets(path).companies] == ["Stripe"]
    assert (
        flash(send(c, "/discovery/company/remove", csrf, "key=greenhouse:ghost:global"))[0] == "err"
    )


def test_running_queues_one_discovery_all_or_scoped_and_refuses_bad_requests(
    env: dict[str, Any],
) -> None:
    c, _ = make(
        env, targets=Targets(companies=[co("Stripe", "stripe"), co("Okta", "okta", enabled=False)])
    )
    csrf = login(c)
    assert (
        flash(send(c, "/discovery/run", csrf, "only=greenhouse:okta:global"))[0] == "err"
    )  # paused
    assert flash(send(c, "/discovery/run", csrf, "only=greenhouse:ghost:global"))[0] == "err"
    r = send(c, "/discovery/run", csrf, "only=greenhouse:stripe:global")
    assert flash(r)[0] == "ok" and "Stripe" in flash(r)[1]
    with session_scope(env["factory"]) as s:
        queued = s.query(Task).filter_by(kind="discover").all()
        assert [t.payload for t in queued] == ["only:greenhouse:stripe:global"]
    twice = send(c, "/discovery/run", csrf)  # a double click never queues two
    assert "already queued" in flash(twice)[1]
    with session_scope(env["factory"]) as s:
        assert s.query(Task).filter_by(kind="discover").count() == 1
    assert "Queued." in c.get("/discovery").text


def test_with_no_enabled_company_there_is_nothing_to_run(env: dict[str, Any]) -> None:
    c, _ = make(env, targets=Targets(companies=[co("Stripe", "stripe", enabled=False)]))
    assert "at least one company" in flash(send(c, "/discovery/run", login(c)))[1]


def test_an_unusable_targets_file_is_explained_and_never_silently_replaced(
    env: dict[str, Any],
) -> None:
    broken = "companies:\n  - {name: A, ats: taleo, board: a}\n"
    c, path = make(env, raw=broken)
    csrf = login(c)
    page = c.get("/discovery").text
    assert "cannot be used" in page and "companies.0.ats" in page
    for url, body in (
        ("/discovery/preferences", "roles=x"),
        ("/discovery/company/add", "name=X&ats=lever&board=x"),
        ("/discovery/run", ""),
    ):
        assert flash(send(c, url, csrf, body))[0] == "err", url
    assert path.read_text() == broken and not list(path.parent.glob("targets.backup-*"))


def test_the_page_shows_each_boards_health_and_run_progress(env: dict[str, Any]) -> None:
    c, _ = make(
        env,
        targets=Targets(companies=[co("Stripe", "stripe"), co("Okta", "okta"), co("Meta", "meta")]),
    )
    with session_scope(env["factory"]) as s:
        s.add(BoardStatus(key="greenhouse:stripe:global", company="Stripe", ats="greenhouse", board="stripe", region="global",
                          last_run_at="2026-10-29T08:00:00+00:00", last_ok_at="2026-10-29T08:00:00+00:00", fetched=40, new_jobs=3, filtered_out=30, duplicates=2, closed=0, failures=0, duration_ms=900))  # fmt: skip
        s.add(BoardStatus(key="greenhouse:okta:global", company="Okta", ats="greenhouse", board="okta", region="global",
                          last_run_at="2026-10-29T08:00:00+00:00", last_error="HTTP 404", fetched=0, new_jobs=0, filtered_out=0, duplicates=0, closed=0, failures=3, duration_ms=100))  # fmt: skip
        s.add(
            Job(
                id="greenhouse:stripe:9",
                source="d",
                company="Stripe",
                title="E",
                state="scored",
                meta_json="{}",
            )
        )
        s.add(
            Task(
                kind="discover", state="running", started_at="2026-10-29T07:59:00+00:00", payload=""
            )
        )
    login(c)
    page = c.get("/discovery").text
    assert "Working" in page and "Failing" in page and "Not run yet" in page
    assert "3 failed runs in a row: HTTP 404" in page
    assert (
        "40 listed" in page
        and "3 new" in page
        and "2 repeats" in page
        and "<b>1</b> in play" in page
    )
    assert "2 of 3 companies done" in page  # the two that reported since the run started


def test_suggestions_skip_what_you_have_and_say_why(env: dict[str, Any]) -> None:
    prefs = SearchCriteria(roles=["payments engineer"], locations=["Gurugram"])
    c, _ = make(
        env,
        targets=Targets(
            companies=[Company(name="Paytm", ats="lever", board="paytm")], search=prefs
        ),
    )
    login(c)
    page = c.get("/discovery").text
    sugg = page.split('id="suggestions"')[1].split('id="runs"')[0]
    assert "hires in India" in sugg and "Fintech fits &#39;payments&#39;" in sugg
    assert "<b>Paytm</b>" not in sugg  # already added


def test_every_discovery_post_needs_the_csrf_token_and_a_login(env: dict[str, Any]) -> None:
    c, _ = make(env, targets=Targets(companies=[co("Stripe", "stripe")]))
    for url in (
        "/discovery/preferences",
        "/discovery/company/add",
        "/discovery/company/toggle",
        "/discovery/company/remove",
        "/discovery/company/probe",
        "/discovery/run",
    ):
        assert c.post(url, content="roles=x").status_code == 401, url  # not logged in
    login(c)
    for url in ("/discovery/preferences", "/discovery/company/toggle", "/discovery/run"):
        assert c.post(url, content="csrf=wrong&key=x").status_code == 403, url
    assert c.get("/discovery", follow_redirects=False).status_code == 200


def test_the_job_page_explains_the_match_from_the_stored_score(env: dict[str, Any]) -> None:
    prefs = SearchCriteria(
        roles=["backend engineer"], locations=["Pune"], tech_stack=["Python", "Go"]
    )
    c, _ = make(env, targets=Targets(search=prefs))
    posting = json.dumps(
        {
            "id": "greenhouse:acme:5",
            "ats": "greenhouse",
            "board": "acme",
            "job_id": "5",
            "company": "Acme",
            "title": "Backend Engineer",
            "location": "Pune",
        }
    )
    detail = json.dumps(
        {
            "dimensions": [{"name": "skills", "position": 0.1, "label": "Weak: skills missing"}],
            "dealbreaker_details": [],
        }
    )
    with session_scope(env["factory"]) as s:
        s.add(
            Job(
                id="greenhouse:acme:5",
                source="d",
                company="Acme",
                title="Backend Engineer",
                location="Pune",
                description="Python only.",
                meta_json=posting,
                ats="greenhouse",
                state="scored",
                apply_url="https://x.example/apply",
            )
        )
        s.add(
            Score(
                job_id="greenhouse:acme:5",
                score=64,
                bucket="uncertain",
                reasons="[]",
                dealbreakers="[]",
                model="m",
                cost_usd=0.0,
                detail_json=detail,
            )
        )
    login(c)
    page = c.get("/jobs/greenhouse:acme:5").text
    assert (
        "Why it matches" in page
        and "Skills: Weak" in page
        and "Title fits your target role" in page
    )
    assert (
        "Location fits: Pune" in page
        and "Your preferred stack appears: Python" in page
        and "Preferred but not mentioned: Go" in page
    )
    assert "Fill this" in page and ">64<" in page
    listing = c.get("/jobs").text
    assert (
        "Title fits your target role" in listing or "Skills: Weak" in listing
    )  # a reason on the list too


@pytest.mark.parametrize(
    ("ats", "fillable"),
    [
        ("greenhouse", True),
        ("lever", True),
        ("ashby", True),
        ("workable", False),
        ("workday", False),
    ],
)
def test_fill_this_only_where_a_form_filler_exists_otherwise_open_and_apply(
    env: dict[str, Any], ats: str, fillable: bool
) -> None:
    c, _ = make(env, targets=Targets())
    jid = f"{ats}:acme:7"
    with session_scope(env["factory"]) as s:
        s.add(
            Job(
                id=jid, source="d", company="Acme", title="Backend Engineer", location="Pune",
                description="Python.", meta_json="{}", state="scored", ats=ats,
                apply_url="https://x.example/apply",
            )
        )  # fmt: skip
    login(c)
    for page in (c.get("/jobs?view=all").text, c.get(f"/jobs/{jid}").text):
        assert ("Fill this</button>" in page) is fillable
        assert ("Open and apply" in page) is (not fillable)
    if not fillable:
        assert "no automatic form filler" in c.get(f"/jobs/{jid}").text.lower()
