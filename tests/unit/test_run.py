import asyncio
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from helpers_apply import make_factory
from typer.testing import CliRunner

from applypilot import runner_main
from applypilot.cli import app
from applypilot.cli_common import session_factory
from applypilot.core.config import load_config
from applypilot.core.db import session_scope
from applypilot.core.models import Job, Task
from applypilot.web import heartbeat
from applypilot.web.security import SecurityError, hash_password, verify_password
from applypilot.worker import tasks

ROOT = Path(__file__).resolve().parents[2]
runner = CliRunner()
SECRET = "z" * 40


def make_env(
    tmp_path: Path, web: dict[str, Any] | None = None, secrets: bool = True
) -> dict[str, Any]:
    cfg = yaml.safe_load((ROOT / "config.groq.example.yaml").read_text())
    cfg["web"] = {"port": free_port(), **(web or {})}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    (tmp_path / "data").mkdir(exist_ok=True)
    env = (
        {"WEB_PASSWORD_HASH": hash_password("a long enough password"), "SESSION_SECRET": SECRET}
        if secrets
        else {}
    )
    loaded = load_config(path, environ={"GROQ_API_KEY": "k", **env})
    loaded.data_dir_override = tmp_path / "data"
    factory = session_factory(loaded)
    return {"loaded": loaded, "factory": factory, "cfg": path, "dir": tmp_path / "data"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_only_one_instance_may_run_per_data_folder(tmp_path: Path) -> None:
    first = runner_main.acquire_lock(tmp_path)
    with pytest.raises(runner_main.AlreadyRunning):
        runner_main.acquire_lock(tmp_path)
    first.close()
    runner_main.acquire_lock(tmp_path).close()  # released with the process or the file


def test_the_tailscale_address_is_read_from_the_cli_or_is_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(runner_main, "TAILSCALE_PATHS", ())
    assert runner_main.tailscale_ip() is None
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/tailscale")

    def fake(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, "100.90.80.70\n100.1.1.1\n", "")

    monkeypatch.setattr(subprocess, "run", fake)
    assert runner_main.tailscale_ip() == "100.90.80.70"
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "not running"),
    )
    assert runner_main.tailscale_ip() is None

    def boom(cmd: list[str], **kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr(subprocess, "run", boom)
    assert runner_main.tailscale_ip() is None


def test_startup_parks_jobs_and_tasks_a_dead_process_left_running(tmp_path: Path) -> None:
    factory = make_factory(tmp_path)
    with session_scope(factory) as s:
        s.add(Job(id="a", source="x", state="submitting"))
        s.add(Job(id="b", source="x", state="filling"))
        s.add(Job(id="c", source="x", state="approved"))
        t = tasks.enqueue(s, "submit", job_id="a")
        s.commit()
        tasks.claim_next(s)
    jobs, task_ids = runner_main.startup_reconcile(factory)
    assert sorted(jobs) == ["a", "b"] and len(task_ids) == 1
    with session_scope(factory) as s:
        assert {j.id: j.state for j in s.query(Job)} == {
            "a": "needs_attention",
            "b": "needs_attention",
            "c": "approved",
        }
        assert s.get(Task, t.id).state == "failed"  # type: ignore[union-attr]
        assert tasks.claim_next(s) is None  # the interrupted submit is not run again


def test_the_server_binds_only_where_the_config_and_the_rule_allow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make_env(tmp_path)
    svc = runner_main.Services(e["loaded"], e["factory"], e["cfg"])
    deps = svc.web_deps()
    assert (
        svc.binds == ["127.0.0.1"]
        and "127.0.0.1" in deps.allowed_hosts
        and "0.0.0.0" not in deps.allowed_hosts
    )
    monkeypatch.setattr(runner_main, "tailscale_ip", lambda: "100.90.80.70")
    (tmp_path / "b").mkdir()
    e2 = make_env(
        tmp_path / "b",
        web={"bind": ["127.0.0.1", "tailscale"], "allowed_hosts": ["mac.tail.ts.net"]},
    )
    svc2 = runner_main.Services(e2["loaded"], e2["factory"], e2["cfg"])
    d2 = svc2.web_deps()
    assert svc2.binds == ["127.0.0.1", "100.90.80.70"] and {
        "100.90.80.70",
        "mac.tail.ts.net",
    } <= set(d2.allowed_hosts)


@pytest.mark.parametrize("bad", ["0.0.0.0", "::", "192.168.1.20", "10.1.1.1"])
def test_a_config_that_binds_to_everything_or_the_lan_cannot_start(
    tmp_path: Path, bad: str
) -> None:
    e = make_env(tmp_path, web={"bind": ["127.0.0.1", bad]})
    svc = runner_main.Services(e["loaded"], e["factory"], e["cfg"])
    with pytest.raises(SecurityError):
        svc.web_deps()
    r = runner.invoke(
        app,
        ["run", "--config", str(e["cfg"]), "--data-dir", str(e["dir"])],
        env={
            "GROQ_API_KEY": "k",
            "SESSION_SECRET": SECRET,
            "WEB_PASSWORD_HASH": hash_password("a long enough password"),
        },
    )
    assert r.exit_code == 2 and "Cannot start" in r.output and "refusing" in r.output


def test_run_refuses_without_the_web_secrets_and_with_a_second_instance(tmp_path: Path) -> None:
    e = make_env(tmp_path)
    r = runner.invoke(
        app,
        ["run", "--config", str(e["cfg"]), "--data-dir", str(e["dir"])],
        env={"GROQ_API_KEY": "k", "WEB_PASSWORD_HASH": "", "SESSION_SECRET": ""},
    )
    assert r.exit_code == 2 and "web-password" in r.output and "gen-secret" in r.output
    held = runner_main.acquire_lock(e["dir"])
    try:
        again = runner.invoke(app, ["run", "--config", str(e["cfg"]), "--data-dir", str(e["dir"])])
        assert again.exit_code == 2 and "already running" in again.output
    finally:
        held.close()


def test_web_password_and_gen_secret_make_lines_for_env_without_storing_anything(
    tmp_path: Path,
) -> None:
    r = runner.invoke(
        app, ["web-password"], input="a long enough password\na long enough password\n"
    )
    assert r.exit_code == 0 and "WEB_PASSWORD_HASH='scrypt$" in r.output
    stored = r.output.split("WEB_PASSWORD_HASH='")[1].split("'")[0]
    assert (
        verify_password("a long enough password", stored)
        and "long enough"
        not in r.output.replace("a long enough password", "", 0).split("WEB_PASSWORD_HASH")[1]
    )
    assert (
        runner.invoke(
            app, ["web-password"], input="a long enough password\nsomething else entirely\n"
        ).exit_code
        == 2
    )
    assert runner.invoke(app, ["web-password"], input="short\nshort\n").exit_code == 2
    g = runner.invoke(app, ["gen-secret"])
    assert (
        g.exit_code == 0
        and "SESSION_SECRET=" in g.output
        and len(g.output.split("SESSION_SECRET=")[1].strip()) >= 40
    )


def test_the_whole_service_starts_serves_health_and_stops(tmp_path: Path) -> None:
    e = make_env(tmp_path)
    svc = runner_main.Services(e["loaded"], e["factory"], e["cfg"])
    port = e["loaded"].config.web.port
    box: dict[str, Any] = {}

    def go() -> None:
        loop = asyncio.new_event_loop()
        box["loop"] = loop
        svc.stop = asyncio.Event()
        try:
            loop.run_until_complete(runner_main.serve(svc, None))
        finally:
            loop.close()

    th = threading.Thread(target=go, daemon=True)
    th.start()
    try:
        health: dict[str, Any] = {}
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                health = httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=2).json()
                if health.get("worker_alive"):
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.3)
        assert (
            health.get("ok") is True and health.get("worker_alive") is True
        )  # the worker wrote its heartbeat
        assert heartbeat.read(e["dir"]) is not None
        r = httpx.get(f"http://127.0.0.1:{port}/", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login")
        assert (
            httpx.get(
                f"http://127.0.0.1:{port}/healthz", headers={"host": "evil.example"}
            ).status_code
            == 400
        )
        lan = _lan_address()
        if lan:  # the app must not answer on the machine's LAN address
            with pytest.raises(httpx.ConnectError):
                httpx.get(f"http://{lan}:{port}/healthz", timeout=2)
    finally:
        box["loop"].call_soon_threadsafe(svc.stop.set)
        th.join(timeout=15)
    assert not th.is_alive()


def _lan_address() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # no packet is sent; this only picks the outgoing interface
            ip = str(s.getsockname()[0])
    except OSError:
        return None
    return None if ip.startswith("127.") else ip


# ---- step 4.5: local-only by default, cookies that work on http://localhost ------------------------------


def test_cookies_are_secure_only_in_the_optional_https_mode(tmp_path: Path) -> None:
    from applypilot.core.config import WebConfig

    assert WebConfig().bind == ["127.0.0.1"] and WebConfig().secure_cookies is None
    assert (
        WebConfig().effective_secure_cookies() is False
    )  # plain http://localhost must be able to log in
    assert WebConfig(bind=["127.0.0.1", "::1"]).effective_secure_cookies() is False
    assert WebConfig(bind=["127.0.0.1", "tailscale"]).effective_secure_cookies() is True
    assert WebConfig(allowed_hosts=["mac.tailnet.ts.net"]).effective_secure_cookies() is True
    assert WebConfig(secure_cookies=True).effective_secure_cookies() is True  # explicit wins
    assert WebConfig(bind=["tailscale"], secure_cookies=False).effective_secure_cookies() is False


def test_the_default_server_is_loopback_only_with_no_tailscale_involved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[int] = []

    def spy() -> None:
        called.append(1)

    monkeypatch.setattr(runner_main, "tailscale_ip", spy)
    e = make_env(tmp_path)
    svc = runner_main.Services(e["loaded"], e["factory"], e["cfg"])
    svc.web_deps()
    assert svc.binds == ["127.0.0.1"] and called == []  # Tailscale was never even looked up
