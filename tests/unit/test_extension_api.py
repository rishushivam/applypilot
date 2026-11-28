from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from test_apply_cli import env  # noqa: F401
from test_web_app import PASSWORD, SECRET, load  # type: ignore[attr-defined]

from applypilot.web.app import WebDeps, create_app
from applypilot.web.extension_api import ExtHooks, PlanRequest, load_token
from applypilot.web.security import hash_password

FORM = {
    "url": "https://careers.example.com/apply",
    "title": "Engineer",
    "fields": [{"id": "f0", "label": "Email", "type": "text", "required": True}],
}


def client(env: dict[str, Any], hooks: ExtHooks | None) -> tuple[TestClient, str]:
    loaded = load(Path(env["cfg"]))
    data = env["root"] / "data"
    deps = WebDeps(
        factory=env["factory"], data_dir=data, config=loaded.config,
        password_hash=hash_password(PASSWORD), session_secret=SECRET,
        allowed_hosts=["testserver", "127.0.0.1"], ext=hooks,
    )  # fmt: skip
    return TestClient(create_app(deps), follow_redirects=False), load_token(data)


def hooks(seen: list[Any]) -> ExtHooks:
    def plan(req: PlanRequest) -> list[dict[str, Any]]:
        seen.append(req)
        return [
            {"id": f.id, "value": "a@b.c", "flag": "green", "confidence": 95} for f in req.fields
        ]

    return ExtHooks(plan, lambda req: {"text": "draft"}, lambda req: 1)


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_token_is_required_and_cookie_login_is_not_enough(env: dict[str, Any]) -> None:
    c, token = client(env, hooks([]))
    assert c.get("/ext/ping").status_code == 401
    assert c.get("/ext/ping", headers=auth("wrong")).status_code == 401
    assert c.post("/ext/plan", json=FORM).status_code == 401
    assert c.get("/ext/ping", headers=auth(token)).json() == {"ok": True, "ready": True}


def test_plan_returns_answers_and_accepts_an_extension_origin(env: dict[str, Any]) -> None:
    seen: list[Any] = []
    c, token = client(env, hooks(seen))
    r = c.post("/ext/plan", json=FORM, headers={**auth(token), "Origin": "chrome-extension://abc"})
    assert r.status_code == 200 and r.json()["fields"][0]["value"] == "a@b.c"
    assert seen[0].fields[0].label == "Email"


def test_bad_form_and_missing_profile(env: dict[str, Any]) -> None:
    c, token = client(env, hooks([]))
    assert c.post("/ext/plan", json={"url": "x"}, headers=auth(token)).status_code == 422
    c2, token2 = client(env, None)
    assert c2.post("/ext/plan", json=FORM, headers=auth(token2)).status_code == 503


def test_ai_and_learn_routes(env: dict[str, Any]) -> None:
    c, token = client(env, hooks([]))
    ask = {"url": "https://x.example/a", "question": "Why us?"}
    assert c.post("/ext/ai", json=ask, headers=auth(token)).json()["text"] == "draft"
    learn = {"url": "https://x.example/a", "label": "Notice", "type": "text", "value": "30 days"}
    assert c.post("/ext/learn", json=learn, headers=auth(token)).json()["stored"] == 1


def test_token_file_is_private_and_stable(env: dict[str, Any]) -> None:
    data = env["root"] / "data"
    t = load_token(data)
    assert load_token(data) == t and len(t) >= 40
    assert (data / "extension_token").stat().st_mode & 0o077 == 0
