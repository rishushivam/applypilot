import re
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from test_apply_cli import JID, env, package_hash_of, run  # noqa: F401

from applypilot.apply.safety import pause_path
from applypilot.cli_common import load
from applypilot.core.db import session_scope
from applypilot.core.models import Job, Task
from applypilot.web.app import WebDeps, create_app
from applypilot.web.security import hash_password

PASSWORD = "a long enough password"  # noqa: S105
SECRET = "k" * 40


def make_client(
    env: dict[str, Any], live_ok: bool = False, secure: bool = False, **cfg_changes: Any
) -> TestClient:
    loaded = load(Path(env["cfg"]))
    config = loaded.config
    web = config.web.model_copy(update={"secure_cookies": secure})
    config = config.model_copy(update={"web": web, **cfg_changes})
    deps = WebDeps(
        factory=env["factory"],
        data_dir=env["root"] / "data",
        config=config,
        password_hash=hash_password(PASSWORD),
        session_secret=SECRET,
        allowed_hosts=["testserver", "127.0.0.1", "localhost"],
        resolver=lambda host: ["93.184.216.34"],
        live_confirmed=lambda: live_ok,
    )
    return TestClient(
        create_app(deps),
        base_url="https://testserver" if secure else "http://testserver",
        follow_redirects=False,
    )


def login(c: TestClient) -> str:
    r = c.post("/login", content=f"password={PASSWORD.replace(' ', '+')}")
    assert r.status_code == 303, r.text
    return re.search(r'name="csrf" value="([^"]+)"', c.get("/settings").text).group(1)  # type: ignore[union-attr]


def post(c: TestClient, path: str, csrf: str, **fields: str) -> Any:
    body = "&".join([f"csrf={csrf}", *[f"{k}={v}" for k, v in fields.items()]])
    return c.post(path, content=body)


def prepared(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")


# ---- access control ------------------------------------------------------------------------------


def test_everything_but_login_health_and_static_needs_a_session(env: dict[str, Any]) -> None:
    c = make_client(env)
    for path in (
        "/",
        "/links",
        "/jobs",
        f"/jobs/{JID}",
        f"/review/{JID}",
        "/manual",
        "/settings",
        "/costs",
        f"/shots/{JID}/filled.png",
    ):
        r = c.get(path)
        assert r.status_code == 303 and r.headers["location"].startswith("/login"), path
    for path in ("/links", "/logout", f"/review/{JID}/approve", "/settings/pause"):
        assert c.post(path, content="x=1").status_code == 401, path
    assert c.get("/healthz").status_code == 200 and c.get("/login").status_code == 200
    assert c.get("/manifest.webmanifest").status_code == 200 and c.get("/sw.js").status_code == 200
    assert c.get("/docs").status_code in (303, 404) and c.get("/openapi.json").status_code in (
        303,
        404,
    )


def test_wrong_password_and_the_rate_limit(env: dict[str, Any]) -> None:
    c = make_client(env)
    for _ in range(5):
        assert c.post("/login", content="password=wrong+wrong+wrong").status_code == 401
    r = c.post("/login", content=f"password={PASSWORD.replace(' ', '+')}")
    assert r.status_code == 429  # blocked even with the right password until the window passes
    assert "Set-Cookie" not in r.headers and "set-cookie" not in r.headers


def test_login_sets_a_hardened_cookie_and_logout_clears_it(env: dict[str, Any]) -> None:
    c = make_client(env, secure=True)
    r = c.post("/login", content=f"password={PASSWORD.replace(' ', '+')}")
    cookie = r.headers["set-cookie"].lower()
    for flag in ("httponly", "samesite=strict", "secure", "path=/"):
        assert flag in cookie
    assert c.get("/").status_code == 200
    csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/settings").text).group(1)  # type: ignore[union-attr]
    out = post(c, "/logout", csrf)
    assert out.status_code == 303 and c.get("/").status_code == 303


def test_the_default_cookie_works_on_plain_http_and_the_https_mode_marks_it_secure(
    env: dict[str, Any],
) -> None:
    loaded = load(Path(env["cfg"]))
    for web, expect_secure in (
        (loaded.config.web, False),
        (loaded.config.web.model_copy(update={"allowed_hosts": ["mac.ts.net"]}), True),
    ):
        deps = WebDeps(
            factory=env["factory"],
            data_dir=env["root"] / "data",
            config=loaded.config.model_copy(update={"web": web}),
            password_hash=hash_password(PASSWORD),
            session_secret=SECRET,
            allowed_hosts=["testserver"],
            resolver=lambda host: ["93.184.216.34"],
        )
        c = TestClient(create_app(deps), base_url="http://testserver", follow_redirects=False)
        r = c.post("/login", content=f"password={PASSWORD.replace(' ', '+')}")
        assert ("secure" in r.headers["set-cookie"].lower()) is expect_secure
        assert c.get("/").status_code == (
            303 if expect_secure else 200
        )  # plain http only keeps the non-secure cookie


def test_open_redirects_after_login_are_not_followed(env: dict[str, Any]) -> None:
    c = make_client(env)
    r = c.post("/login", content=f"password={PASSWORD.replace(' ', '+')}&next=//evil.example/x")
    assert r.headers["location"] == "/"


def test_a_forged_or_missing_csrf_token_is_refused_and_changes_nothing(env: dict[str, Any]) -> None:
    prepared(env)
    c = make_client(env)
    csrf = login(c)
    assert c.post(f"/review/{JID}/skip", content="x=1").status_code == 403
    assert c.post(f"/review/{JID}/skip", content="csrf=forged").status_code == 403
    assert c.post(f"/review/{JID}/skip", content=f"csrf={csrf}x").status_code == 403
    with session_scope(env["factory"]) as s:
        assert s.get(Job, JID).state == "awaiting_review"  # type: ignore[union-attr]
    assert (
        c.post(
            f"/review/{JID}/skip", content=f"csrf={csrf}", headers={"X-CSRF-Token": "bad"}
        ).status_code
        == 303
    )  # form field wins
    with session_scope(env["factory"]) as s:
        assert s.get(Job, JID).state == "skipped"  # type: ignore[union-attr]


def test_a_foreign_host_or_origin_is_refused(env: dict[str, Any]) -> None:
    c = make_client(env)
    assert c.get("/healthz", headers={"host": "evil.example"}).status_code == 400
    csrf = login(c)
    r = c.post(
        "/settings/pause",
        content=f"csrf={csrf}&action=resume",
        headers={"origin": "https://evil.example"},
    )
    assert r.status_code == 403
    assert c.post(
        "/links", content="x" * 300_000, headers={"content-length": "300000"}
    ).status_code in (401, 413)


def test_security_headers_and_no_store(env: dict[str, Any]) -> None:
    c = make_client(env)
    login(c)
    r = c.get("/")
    assert (
        "frame-ancestors 'none'" in r.headers["content-security-policy"]
        and "script-src 'self'" in r.headers["content-security-policy"]
    )
    assert r.headers["cache-control"] == "no-store" and r.headers["x-frame-options"] == "DENY"
    assert (
        r.headers["x-content-type-options"] == "nosniff"
        and r.headers["referrer-policy"] == "same-origin"
    )
    assert "no-store" not in c.get("/static/app.css").headers.get("cache-control", "")


# ---- pages ---------------------------------------------------------------------------------------


def test_the_review_page_shows_fields_flags_hash_and_screenshots(env: dict[str, Any]) -> None:
    prepared(env)
    c = make_client(env)
    login(c)
    page = c.get(f"/review/{JID}").text
    h = package_hash_of(env)
    assert h[:12] in page and "Country of residence" in page and "need you" in page
    assert re.search(r'<img class="shot"[^>]+src="/shots/[^"]+filled.png"', page)
    assert "disabled" in page  # approve is disabled while a required field is red
    shot = c.get(f"/shots/{JID}/filled.png")
    assert shot.status_code == 200 and shot.content.startswith(b"png")


def test_screenshots_cannot_be_used_to_read_other_files(env: dict[str, Any]) -> None:
    prepared(env)
    c = make_client(env)
    login(c)
    (env["root"] / "data" / "secret.png").write_bytes(b"secret")
    for url in (
        f"/shots/{JID}/..%2F..%2Fsecret.png",
        f"/shots/{JID}/../../secret.png",
        f"/shots/{JID}/filled.txt",
        "/shots/..%2F..%2F/x.png",
        f"/shots/{JID}/%2e%2e%2fsecret.png",
    ):
        assert c.get(url).status_code in (404, 307, 308), url
    assert b"secret" not in c.get(f"/shots/{JID}/..%2Fsecret.png").content


def test_answer_approve_and_unapprove_from_the_web_follow_the_same_rules_as_the_cli(
    env: dict[str, Any],
) -> None:
    prepared(env)
    c = make_client(env)
    csrf = login(c)
    h = package_hash_of(env)
    r = post(c, f"/review/{JID}/approve", csrf, hash=h)
    assert (
        r.status_code == 303 and "err=" in r.headers["location"]
    )  # a red required field blocks it
    assert (
        post(c, f"/review/{JID}/answer", csrf, field="q_country", value="Atlantis")
        .headers["location"]
        .count("err=")
        == 1
    )
    assert (
        "ok="
        in post(c, f"/review/{JID}/answer", csrf, field="q_country", value="India").headers[
            "location"
        ]
    )
    stale = post(c, f"/review/{JID}/approve", csrf, hash=h)
    assert "err=" in stale.headers["location"]  # the hash changed with the answer
    ok = post(c, f"/review/{JID}/approve", csrf, hash=package_hash_of(env))
    assert "ok=" in ok.headers["location"]
    with session_scope(env["factory"]) as s:
        assert s.get(Job, JID).state == "approved"  # type: ignore[union-attr]
    assert (
        env["root"] / "data" / "labels" / "decisions.csv"
    ).exists()  # the approval became a label
    assert "ok=" in post(c, f"/review/{JID}/unapprove", csrf).headers["location"]
    with session_scope(env["factory"]) as s:
        assert s.get(Job, JID).state == "awaiting_review"  # type: ignore[union-attr]


def test_html_in_job_and_field_text_is_escaped(env: dict[str, Any]) -> None:
    prepared(env)
    with session_scope(env["factory"]) as s:
        s.get(Job, JID).title = "<script>alert(1)</script>"  # type: ignore[union-attr]
    c = make_client(env)
    login(c)
    for path in ("/", f"/review/{JID}", f"/jobs/{JID}", "/jobs"):
        body = c.get(path).text
        assert "<script>alert(1)</script>" not in body, path


def test_submit_from_the_web_queues_a_dry_run_and_live_needs_every_confirmation(
    env: dict[str, Any],
) -> None:
    prepared(env)
    run(env, "review", JID, "--set", "q_country=India")
    run(env, "review", JID, "--approve", package_hash_of(env)[:12])
    c = make_client(env)  # dry_run is on in the example config
    csrf = login(c)
    assert "ok=" in post(c, f"/review/{JID}/submit", csrf).headers["location"]
    with session_scope(env["factory"]) as s:
        t = s.query(Task).filter_by(kind="submit").one()
        assert t.job_id == JID and t.payload == "dry"
    # live: refused without the box, refused unconfirmed, queued only with both
    live = make_client(env, dry_run=False)
    csrf = login(live)
    assert "err=" in post(live, f"/review/{JID}/submit", csrf).headers["location"]
    live2 = make_client(env, live_ok=False, dry_run=False)
    csrf = login(live2)
    assert "err=" in post(live2, f"/review/{JID}/submit", csrf, confirm="yes").headers["location"]
    live3 = make_client(env, live_ok=True, dry_run=False)
    csrf = login(live3)
    assert "ok=" in post(live3, f"/review/{JID}/submit", csrf, confirm="yes").headers["location"]
    with session_scope(env["factory"]) as s:
        assert s.query(Task).filter_by(kind="submit", payload="live").count() == 1


def test_pause_blocks_new_links_and_submits_and_resume_lifts_it(env: dict[str, Any]) -> None:
    c = make_client(env)
    csrf = login(c)
    assert "ok=" in post(c, "/settings/pause", csrf, action="pause").headers["location"]
    assert pause_path(env["root"] / "data").exists() and "Paused" in c.get("/").text
    assert (
        "err="
        in post(c, "/links", csrf, url="https://boards.greenhouse.io/acme/jobs/1").headers[
            "location"
        ]
    )
    post(c, "/settings/pause", csrf, action="resume")
    assert not pause_path(env["root"] / "data").exists()


def test_links_are_validated_and_queued_once(env: dict[str, Any]) -> None:
    c = make_client(env)
    csrf = login(c)
    for bad in (
        "ftp://x/y",
        "http://127.0.0.1/x",
        "http://localhost/x",
        "javascript:alert(1)",
        "https://u:p@acme.com/x",
        "",
    ):
        assert "err=" in post(c, "/links", csrf, url=bad).headers["location"], bad
    good = "https%3A%2F%2Fboards.greenhouse.io%2Facme%2Fjobs%2F9"
    post(c, "/links", csrf, url=good)
    post(c, "/links", csrf, url=good)  # a double click
    with session_scope(env["factory"]) as s:
        assert s.query(Task).filter_by(kind="apply").count() == 1


def test_manual_list_retry_and_skip(env: dict[str, Any]) -> None:
    from applypilot.apply.browser import Blocked

    env["driver"].block = Blocked("captcha", "challenge showing")
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")
    c = make_client(env)
    csrf = login(c)
    page = c.get("/manual").text
    assert "challenge showing" in page and "Retry" in page
    assert "ok=" in post(c, f"/manual/{JID}/retry", csrf).headers["location"]
    with session_scope(env["factory"]) as s:
        t = s.query(Task).filter_by(kind="apply", job_id=JID).one()
        assert t.payload == "retry"
    assert "ok=" in post(c, f"/manual/{JID}/skip", csrf).headers["location"]
    with session_scope(env["factory"]) as s:
        assert s.get(Job, JID).state == "skipped"  # type: ignore[union-attr]


def test_dashboard_costs_settings_jobs_and_health(env: dict[str, Any]) -> None:
    prepared(env)
    c = make_client(env)
    login(c)
    dash = c.get("/").text
    assert "Needs your review" in dash and "dry run" in dash and JID in dash
    assert "Spend today" in dash
    assert "dry run only" in c.get("/settings").text and "Emergency stop" in c.get("/settings").text
    assert c.get("/costs").status_code == 200 and c.get(f"/jobs/{JID}").status_code == 200
    assert (
        JID in c.get("/jobs?state=awaiting_review").text and c.get("/jobs/nope").status_code == 404
    )
    health = c.get("/healthz").json()
    assert (
        health["ok"] is True and health["worker_alive"] is False and health["worker_age_s"] is None
    )


def test_the_pwa_pieces_exist(env: dict[str, Any]) -> None:
    c = make_client(env)
    m = c.get("/manifest.webmanifest").json()
    assert (
        m["display"] == "standalone"
        and m["start_url"] == "/"
        and {i["sizes"] for i in m["icons"]} == {"192x192", "512x512"}
    )
    sw = c.get("/sw.js").text
    assert "/static/" in sw and "caches" in sw and "/review" not in sw  # only the shell is cached
    for icon in ("icon-192.png", "icon-512.png"):
        r = c.get(f"/static/{icon}")
        assert r.status_code == 200 and r.content.startswith(b"\x89PNG")
    assert c.get("/static/..%2Fapp.py").status_code == 404
    assert 'name="viewport"' in c.get("/login").text and 'rel="manifest"' in c.get("/login").text


def test_a_skipped_job_can_be_unskipped_from_the_web(env: dict[str, Any]) -> None:
    prepared(env)
    c = make_client(env)
    csrf = login(c)
    post(c, f"/review/{JID}/skip", csrf)
    assert "Unskip" in c.get("/manual").text and "Unskip" in c.get(f"/jobs/{JID}").text
    assert post(c, f"/jobs/{JID}/unskip", "forged").status_code == 403  # CSRF applies here too
    assert "ok=" in post(c, f"/jobs/{JID}/unskip", csrf).headers["location"]
    with session_scope(env["factory"]) as s:
        assert s.get(Job, JID).state == "shortlisted"  # type: ignore[union-attr]
    assert (
        "err=" in post(c, f"/jobs/{JID}/unskip", csrf).headers["location"]
    )  # not skipped any more
    assert "Unskip" not in c.get("/manual").text


def test_ask_ai_shows_a_draft_that_is_saved_only_when_you_use_it(env: dict[str, Any]) -> None:
    from applypilot.apply.essays import EssayResult

    prepared(env)
    calls: list[tuple[str, str, str]] = []

    def fake_draft(_s: Any, job: str, field: str, instruction: str) -> EssayResult:
        calls.append((job, field, instruction))
        return EssayResult(text="Drafted by the model.")

    from applypilot.web import app as web_app

    loaded = load(Path(env["cfg"]))
    deps = WebDeps(
        factory=env["factory"], data_dir=env["root"] / "data", config=loaded.config,
        password_hash=hash_password(PASSWORD), session_secret=SECRET,
        allowed_hosts=["testserver"], resolver=lambda host: ["93.184.216.34"], ai_draft=fake_draft,
    )  # fmt: skip
    c = TestClient(web_app.create_app(deps), base_url="http://testserver", follow_redirects=False)
    csrf = login(c)
    assert "Ask AI" in c.get(f"/review/{JID}").text
    r = post(c, f"/review/{JID}/ai", csrf, field="first_name", instruction="short+please")
    assert (
        r.status_code == 200 and "Drafted by the model." in r.text and "Use this answer" in r.text
    )
    assert calls == [(JID, "first_name", "short please")]
    page = c.get(f"/review/{JID}").text
    assert "Drafted by the model." not in page  # nothing was saved by asking


def test_the_ui_can_start_discovery_fill_a_job_and_open_the_company_page(
    env: dict[str, Any],
) -> None:
    from applypilot.core.models import Score

    prepared(env)
    with session_scope(env["factory"]) as s:
        s.add(
            Job(
                id="greenhouse:acme:7", source="x", company="Zeta", title="Platform Engineer",
                location="Pune", state="shortlisted",
            )
        )  # fmt: skip
        s.add(Score(job_id="greenhouse:acme:7", score=91, bucket="shortlist"))
    live = make_client(env, live_ok=True)
    csrf = login(live)
    page = live.get("/").text
    assert "Find and score jobs now" in page and "Running now" in page
    assert post(live, "/discover", csrf).status_code == 303
    with session_scope(env["factory"]) as s:
        assert [t.kind for t in s.query(Task).all()] == ["discover"]
    listing = live.get("/jobs").text
    assert "Platform Engineer" in listing and ">91<" in listing and "Fill this" in listing
    # the job title only appears in the table (the company also fills a filter drop-down)
    assert "Platform Engineer" not in live.get("/jobs?q=nomatch").text
    assert "Platform Engineer" in live.get("/jobs?min=90").text
    assert "Platform Engineer" not in live.get("/jobs?min=95").text
    assert post(live, "/jobs/greenhouse:acme:7/apply", csrf).status_code == 303
    with session_scope(env["factory"]) as s:
        kinds = sorted((t.kind, t.job_id) for t in s.query(Task).all())
    assert ("apply", "greenhouse:acme:7") in kinds
    assert "Open on company page" not in live.get(f"/review/{JID}").text  # not approved yet
    # a job that is not approved cannot be opened on the company page
    r = post(live, f"/review/{JID}/handoff", csrf)
    assert r.status_code == 303 and "err=" in r.headers["location"]
    with session_scope(env["factory"]) as s:
        s.get(Job, JID).state = "approved"  # type: ignore[union-attr]
    assert "Open on company page" in live.get(f"/review/{JID}").text
    ok = post(live, f"/review/{JID}/handoff", csrf)
    assert "ok=" in ok.headers["location"]
    with session_scope(env["factory"]) as s:
        assert any(t.kind == "handoff" and t.job_id == JID for t in s.query(Task).all())
    # a job that is already filled cannot be queued again from the jobs list
    bad = post(live, f"/jobs/{JID}/apply", csrf)
    assert "err=" in bad.headers["location"]


def test_chrome_sends_origin_null_on_a_same_origin_post_and_it_must_work(
    env: dict[str, Any],
) -> None:
    c = make_client(env)
    body = f"password={PASSWORD.replace(' ', '+')}"
    ok = c.post("/login", content=body, headers={"origin": "null", "sec-fetch-site": "same-origin"})
    assert ok.status_code == 303  # this was "bad origin" before: every form in the app failed
    # a null origin that the browser says is NOT same-origin (or says nothing about) is still refused
    c2 = make_client(env)
    bad = c2.post(
        "/login", content=body, headers={"origin": "null", "sec-fetch-site": "cross-site"}
    )
    assert bad.status_code == 403
    assert c2.post("/login", content=body, headers={"origin": "null"}).status_code == 403
    # and a foreign origin stays refused
    assert (
        c2.post("/login", content=body, headers={"origin": "https://evil.example"}).status_code
        == 403
    )


def test_the_review_page_groups_fields_and_offers_the_right_control_for_each(
    env: dict[str, Any],
) -> None:
    prepared(env)
    c = make_client(env)
    csrf = login(c)
    page = c.get(f"/review/{JID}").text
    assert "Needs you" in page and "Ready: filled for you" in page
    assert 'type="radio" name="value"' in page  # a short choice list is shown as radio buttons
    assert "<progress" in page and 'class="sticky"' in page
    # the title block no longer swallows page content (the manual page once did)
    assert "<title>Needs me</title>" in c.get("/manual").text
    # several ticked boxes arrive as repeated `value` and are saved as "a; b"
    from applypilot.apply import service as svc

    with session_scope(env["factory"]) as s:
        pkg = svc.load_package(svc.latest_application(s, JID))  # type: ignore[arg-type]
    multi = next((f for f in pkg.fields if f.type == "multi_select"), None)
    if multi is not None:  # the fake Greenhouse form may not carry one
        two = [o.label for o in multi.options[:2]]
        r = c.post(
            f"/review/{JID}/answer",
            content=f"csrf={csrf}&field={multi.name}&" + "&".join(f"value={x}" for x in two),
        )
        assert r.status_code == 303


def test_a_handoff_over_the_daily_cap_is_refused_with_the_reason_and_failures_are_shown(
    env: dict[str, Any],
) -> None:
    from applypilot.core.models import Event

    prepared(env)
    live = make_client(env, live_ok=True)
    csrf = login(live)
    with session_scope(env["factory"]) as s:
        s.get(Job, JID).state = "approved"  # type: ignore[union-attr]
        for i in range(3):  # three attempts already today (the default cap)
            s.add(Event(job_id=f"other:{i}", from_state="approved", to_state="submitting"))
    r = post(live, f"/review/{JID}/handoff", csrf)
    assert "err=daily%20cap%20reached" in r.headers["location"]
    with session_scope(env["factory"]) as s:
        assert not any(t.kind == "handoff" for t in s.query(Task).all())
        s.add(Task(kind="handoff", job_id=JID, state="failed", error="exit 1: posting not found"))
    assert "posting not found" in live.get("/").text  # the dashboard shows why it failed
    assert "last handoff attempt failed" in live.get(f"/review/{JID}").text


def test_a_file_can_be_attached_from_the_review_page(env: dict[str, Any], tmp_path: Path) -> None:
    from applypilot.apply import service as svc

    prepared(env)
    c = make_client(env)
    csrf = login(c)
    with session_scope(env["factory"]) as s:
        app_row = svc.latest_application(s, JID)
        pkg = svc.load_package(app_row)  # type: ignore[arg-type]
        from applypilot.apply.models import PlannedField

        pkg.fields.append(
            PlannedField(name="cover", label="Cover letter", type="file", required=False)
        )
        svc._store(app_row, pkg)  # type: ignore[arg-type]
    page = c.get(f"/review/{JID}").text
    assert 'enctype="multipart/form-data"' in page and "Attach file" in page
    boundary = "xBOUNDARYx"
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="csrf"\r\n\r\n{csrf}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="field"\r\n\r\ncover\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="letter.pdf"\r\n'
        f"Content-Type: application/pdf\r\n\r\n%PDF-1.4 hello\r\n--{boundary}--\r\n"
    ).encode()
    ct = {"content-type": f"multipart/form-data; boundary={boundary}"}
    bad = c.post(f"/review/{JID}/upload", content=body.replace(csrf.encode(), b"wrong"), headers=ct)
    assert bad.status_code == 403
    r = c.post(f"/review/{JID}/upload", content=body, headers=ct)
    assert r.status_code == 303 and "ok=File%20attached" in r.headers["location"]
    with session_scope(env["factory"]) as s:
        pkg = svc.load_package(svc.latest_application(s, JID))  # type: ignore[arg-type]
    cover = next(f for f in pkg.fields if f.name == "cover")
    assert (
        cover.value == "letter.pdf"
        and cover.upload
        and Path(cover.upload).read_bytes().startswith(b"%PDF")
    )
    exe = body.replace(b"letter.pdf", b"run.exe")
    r2 = c.post(f"/review/{JID}/upload", content=exe, headers=ct)
    assert "err=allowed%20files" in r2.headers["location"]
