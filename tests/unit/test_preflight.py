import os
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_run import SECRET, make_env
from typer.testing import CliRunner

from applypilot.apply import safety
from applypilot.cli import app
from applypilot.core.config import load_config
from applypilot.core.db import session_scope, sqlite_url, upgrade
from applypilot.preflight import (
    check_binds,
    check_chrome,
    check_discovery,
    check_disk,
    check_env_keys,
    check_fixed_answers,
    check_limits,
    check_migrations,
    check_targets,
    check_telegram,
    check_web_secrets,
    format_preflight,
    run_preflight,
)
from applypilot.web.security import hash_password

ROOT = Path(__file__).resolve().parents[2]
runner = CliRunner()
HASH = hash_password("a long enough password")


def loaded_with(tmp_path: Path, env: dict[str, str], web: dict[str, Any] | None = None) -> Any:
    e = make_env(tmp_path, web=web)
    return load_config(e["cfg"], environ=env) if env is not None else e["loaded"], e


def make(
    tmp_path: Path, env: dict[str, str] | None = None, web: dict[str, Any] | None = None
) -> Any:
    e = make_env(tmp_path, web=web)
    loaded = load_config(
        e["cfg"],
        environ=env
        if env is not None
        else {"GROQ_API_KEY": "k", "WEB_PASSWORD_HASH": HASH, "SESSION_SECRET": SECRET},
    )
    loaded.data_dir_override = e["dir"]
    return loaded


def sub(base: Path, name: str) -> Path:
    (base / name).mkdir()
    return base / name


def by(checks: list[Any]) -> dict[str, Any]:
    return {c.name: c for c in checks}


def test_missing_keys_are_named_and_no_value_is_ever_printed(tmp_path: Path) -> None:
    loaded = make(
        tmp_path,
        {"WEB_PASSWORD_HASH": "scrypt$not$a$real$hash$x", "SESSION_SECRET": "short-secret-value"},
    )
    assert (
        check_env_keys(loaded).status == "FAIL" and "GROQ_API_KEY" in check_env_keys(loaded).detail
    )
    text = format_preflight(check_web_secrets(loaded) + [check_env_keys(loaded)])
    assert "short-secret-value" not in text and "not$a$real" not in text
    web = {c.name: c for c in check_web_secrets(loaded)}
    assert web["WEB_PASSWORD_HASH"].status == "FAIL" and web["SESSION_SECRET"].status == "FAIL"
    ok = make(sub(tmp_path, "b"))
    assert check_env_keys(ok).status == "PASS" and {c.status for c in check_web_secrets(ok)} == {
        "PASS"
    }
    none = make(sub(tmp_path, "c"), env={"GROQ_API_KEY": "k"})
    assert {c.status for c in check_web_secrets(none)} == {"FAIL"}


class Resp:
    def __init__(self, code: int, ok: bool = True) -> None:
        self.status_code, self._ok = code, ok

    def json(self) -> dict[str, bool]:
        return {"ok": self._ok}


def test_telegram_states_and_the_getme_call_never_echoes_the_token(tmp_path: Path) -> None:
    token = "123456:SECRET-TOKEN-VALUE"  # noqa: S105
    base = {"GROQ_API_KEY": "k", "WEB_PASSWORD_HASH": HASH, "SESSION_SECRET": SECRET}
    off = make(tmp_path, base)
    assert check_telegram(off, False, lambda *a, **k: Resp(200)).status == "WARN"
    half = make(
        sub(tmp_path, "h"),
        {**base, "TELEGRAM_BOT_TOKEN": token},
    )
    assert check_telegram(half, False, lambda *a, **k: Resp(200)).status == "FAIL"
    bad = make(
        sub(tmp_path, "n"),
        {**base, "TELEGRAM_BOT_TOKEN": token, "TELEGRAM_ALLOWED_CHAT_ID": "abc"},
    )
    assert check_telegram(bad, False, lambda *a, **k: Resp(200)).status == "FAIL"
    pair = make(
        sub(tmp_path, "p"),
        {**base, "TELEGRAM_BOT_TOKEN": token, "TELEGRAM_ALLOWED_CHAT_ID": "42"},
    )
    calls: list[str] = []

    def get(url: str, **kw: Any) -> Resp:
        calls.append(url)
        return Resp(200)

    assert (
        check_telegram(pair, False, get).status == "PASS" and calls == []
    )  # no call without --telegram
    assert check_telegram(pair, True, get).status == "PASS" and len(calls) == 1
    assert check_telegram(pair, True, lambda *a, **k: Resp(401, ok=False)).status == "FAIL"

    def boom(url: str, **kw: Any) -> Resp:
        raise ConnectionError(f"cannot reach {url}")

    r = check_telegram(pair, True, boom)
    assert r.status == "FAIL" and token not in r.detail and "ConnectionError" in r.detail


def test_chrome_profile_lock_states(tmp_path: Path) -> None:
    loaded = make(tmp_path)
    data = loaded.data_dir
    assert by(check_chrome(loaded, data))["chrome profile"].status == "WARN"  # not made yet
    (data / "chrome-profile").mkdir()
    assert by(check_chrome(loaded, data))["chrome profile"].status == "PASS"
    lock = data / "chrome-profile" / "SingletonLock"
    os.symlink(f"host-{os.getpid()}", lock)  # a live process holds it
    assert by(check_chrome(loaded, data))["chrome profile"].status == "FAIL"
    lock.unlink()
    os.symlink("host-999999", lock)  # a crashed Chrome left it
    assert by(check_chrome(loaded, data))["chrome profile"].status == "WARN"
    cfg = yaml.safe_load(Path(loaded.config_path).read_text())
    cfg["paths"] = {"chrome_path": str(tmp_path / "nope")}
    Path(loaded.config_path).write_text(yaml.safe_dump(cfg))
    bad = load_config(Path(loaded.config_path), environ={"GROQ_API_KEY": "k"})
    assert check_chrome(bad, data)[0].status == "FAIL"


def test_migrations_must_be_at_head_and_the_check_does_not_upgrade(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    assert check_migrations(tmp_path / "data").status == "WARN"
    upgrade(sqlite_url(tmp_path / "data" / "db.sqlite"), "0003")
    r = check_migrations(tmp_path / "data")
    assert r.status == "FAIL" and "0003" in r.detail
    assert check_migrations(tmp_path / "data").status == "FAIL"  # still behind: it did not upgrade
    upgrade(sqlite_url(tmp_path / "data" / "db.sqlite"))
    assert check_migrations(tmp_path / "data").status == "PASS"


def test_fixed_answers_targets_limits_binds_disk_and_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded = make(tmp_path)
    d = loaded.data_dir
    assert check_fixed_answers(d).status == "FAIL"
    (d / "fixed_answers.yaml").write_text("work_authorization: Authorized\n")
    r = check_fixed_answers(d)
    assert r.status == "WARN" and "needs_sponsorship" in r.detail and "Authorized" not in r.detail
    (d / "fixed_answers.yaml").write_text(
        "work_authorization: a\nneeds_sponsorship: false\nnotice_period: b\nsalary_expectation: c\nrelocation: d\n"
    )
    assert check_fixed_answers(d).status == "PASS"
    (d / "fixed_answers.yaml").write_text("bogus_key: 1\n")
    assert check_fixed_answers(d).status == "FAIL"

    assert check_targets(loaded, d).status == "FAIL"
    shutil.copy(ROOT / "data" / "targets.example.yaml", d / "targets.yaml")
    assert check_targets(loaded, d).status == "PASS"
    (d / "targets.yaml").write_text("companies: [not, a, mapping")
    assert check_targets(loaded, d).status == "FAIL"

    lim = {c.name: c for c in check_limits(loaded, d)}
    assert (
        lim["dry_run"].status == "PASS"
        and lim["emergency stop"].status == "PASS"
        and "3 real" in lim["daily cap"].detail
    )
    safety.pause(d, "testing")
    assert {c.name: c for c in check_limits(loaded, d)}["emergency stop"].status == "WARN"
    live = loaded.with_config(loaded.config.model_copy(update={"dry_run": False}))
    assert {c.name: c for c in check_limits(live, d)}["dry_run"].detail.startswith(
        "OFF but not confirmed"
    )
    safety.confirm_live(d, safety.LIVE_PHRASE)
    assert "can really be sent" in {c.name: c for c in check_limits(live, d)}["dry_run"].detail

    class U:
        def __init__(self, free: int) -> None:
            self.free = free

    for free, want in ((5 << 30, "PASS"), (500 << 20, "WARN"), (10 << 20, "FAIL")):
        monkeypatch.setattr(shutil, "disk_usage", lambda p, f=free: U(f))
        assert check_disk(d).status == want


@pytest.mark.parametrize(
    ("bind", "status"),
    [
        (["127.0.0.1"], "PASS"),
        (["127.0.0.1", "::1"], "PASS"),
        (["tailscale"], "WARN"),
        (["127.0.0.1", "100.90.1.1"], "WARN"),
        (["0.0.0.0"], "FAIL"),
        (["::"], "FAIL"),
        (["192.168.1.5"], "FAIL"),
        (["10.0.0.1"], "FAIL"),
    ],
)
def test_binds_must_be_loopback_and_tailscale_is_only_a_warning(
    tmp_path: Path, bind: list[str], status: str
) -> None:
    c = check_binds(make(tmp_path, web={"bind": bind}))
    assert c.status == status
    if status == "PASS":
        assert "loopback only" in c.detail


def test_last_discovery_age(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from helpers_apply import make_factory

    from applypilot.core.models import Job

    loaded = make(tmp_path)
    factory = make_factory(sub(tmp_path, "x"))
    now = datetime(2026, 10, 25, 12, tzinfo=UTC).timestamp()
    with session_scope(factory) as s:
        assert check_discovery(loaded, s, now).detail == "never"
        s.add(Job(id="j", source="discovery", fetched_at="2026-10-25T06:00:00+00:00"))
        s.flush()
        assert check_discovery(loaded, s, now).status == "PASS"
        assert check_discovery(loaded, s, now + 40 * 3600).status == "WARN"
    assert check_discovery(loaded, None, now).status == "WARN"


def test_the_whole_preflight_and_the_cli_exit_code(tmp_path: Path) -> None:
    loaded = make(tmp_path)
    checks = run_preflight(loaded, now=lambda: 0.0)
    names = [c.name for c in checks]
    for expected in (
        "model API keys",
        "WEB_PASSWORD_HASH",
        "SESSION_SECRET",
        "telegram",
        "chrome",
        "chrome profile",
        "poppler",
        "database",
        "saved profile",
        "fixed answers",
        "targets",
        "daily cap",
        "dry_run",
        "emergency stop",
        "web binds",
        "disk space",
        "last discovery",
    ):
        assert expected in names or expected == "database" and "migrations" in names, expected
    assert not any(
        "tailscale" in (c.name + c.detail).lower() for c in checks if c.name != "web binds"
    )
    env = {"GROQ_API_KEY": "k", "WEB_PASSWORD_HASH": HASH, "SESSION_SECRET": SECRET}
    r = runner.invoke(
        app,
        ["preflight", "--config", str(loaded.config_path), "--data-dir", str(loaded.data_dir)],
        env=env,
    )
    assert (
        r.exit_code == 1 and "FAIL" in r.output and "saved profile" in r.output
    )  # no profile, no fixed answers
    assert SECRET not in r.output and HASH not in r.output and "pass," in r.output
    bare = runner.invoke(
        app,
        ["preflight", "--config", str(loaded.config_path), "--data-dir", str(loaded.data_dir)],
        env={"GROQ_API_KEY": "", "WEB_PASSWORD_HASH": "", "SESSION_SECRET": ""},
    )
    assert bare.exit_code == 1 and "web-password" in bare.output
