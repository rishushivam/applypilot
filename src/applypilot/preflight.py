"""`applypilot preflight`: PASS, WARN or FAIL for everything the pilot depends on, before you start it.

It reads key NAMES only (never a value), does no network call unless `--telegram` is given (one
`getMe`), and does not change anything: it does not even upgrade the database. Exit code 1 on any FAIL.
Tailscale is not checked: it is on hold.
"""

from __future__ import annotations

import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from applypilot.apply import safety
from applypilot.core.config import LoadedConfig
from applypilot.core.db import MIGRATIONS_DIR, make_engine, make_session_factory, sqlite_url
from applypilot.core.models import Job, ProfileVersion, Task
from applypilot.core.paths import detect_chrome
from applypilot.discovery.targets import load_targets
from applypilot.profile.fixed_answers import load_fixed_answers
from applypilot.web.security import SecurityError, check_bind, looks_like_hash

Status = Literal["PASS", "WARN", "FAIL"]
MIN_FREE_BYTES = 1 << 30
HARD_MIN_FREE_BYTES = 200 << 20


@dataclass(frozen=True)
class Check:
    status: Status
    name: str
    detail: str


def _ok(name: str, detail: str = "") -> Check:
    return Check("PASS", name, detail)


def _warn(name: str, detail: str) -> Check:
    return Check("WARN", name, detail)


def _fail(name: str, detail: str) -> Check:
    return Check("FAIL", name, detail)


def check_env_keys(loaded: LoadedConfig) -> Check:
    tiers = loaded.config.tiers
    needed = sorted(
        {
            t.api_key_env
            for t in (tiers.score, tiers.map, tiers.tailor, tiers.agent, tiers.parse)
            if t.api_key_env and t.provider != "fake"
        }
    )
    missing = [n for n in needed if loaded.secrets.get(n) is None]
    if missing:
        return _fail("model API keys", "missing in .env: " + ", ".join(missing))
    return _ok("model API keys", "present: " + (", ".join(needed) or "none needed"))


def check_web_secrets(loaded: LoadedConfig) -> list[Check]:
    out: list[Check] = []
    pw, secret = loaded.secrets.get("WEB_PASSWORD_HASH"), loaded.secrets.get("SESSION_SECRET")
    if pw is None:
        out.append(_fail("WEB_PASSWORD_HASH", "not set: run `applypilot web-password`"))
    elif not looks_like_hash(pw.get_secret_value()):
        out.append(
            _fail("WEB_PASSWORD_HASH", "set, but not a hash made by `applypilot web-password`")
        )
    else:
        out.append(_ok("WEB_PASSWORD_HASH", "set"))
    if secret is None:
        out.append(_fail("SESSION_SECRET", "not set: run `applypilot gen-secret`"))
    elif len(secret.get_secret_value()) < 32:
        out.append(_fail("SESSION_SECRET", "set, but shorter than 32 characters"))
    else:
        out.append(_ok("SESSION_SECRET", "set"))
    return out


def check_telegram(loaded: LoadedConfig, live: bool, get: Callable[..., Any]) -> Check:
    tok, chat = (
        loaded.secrets.get("TELEGRAM_BOT_TOKEN"),
        loaded.secrets.get("TELEGRAM_ALLOWED_CHAT_ID"),
    )
    if not loaded.config.telegram.enabled:
        return _ok("telegram", "turned off in config")
    if tok is None and chat is None:
        return _warn(
            "telegram", "bot is off: TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_CHAT_ID not set"
        )
    if tok is None or chat is None:
        return _fail(
            "telegram", "only one of TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_CHAT_ID is set"
        )
    if not chat.get_secret_value().strip().lstrip("-").isdigit():
        return _fail("telegram", "TELEGRAM_ALLOWED_CHAT_ID is not a number")
    if not live:
        return _ok("telegram", "pair set (add --telegram to test the token with getMe)")
    try:
        r = get(f"https://api.telegram.org/bot{tok.get_secret_value()}/getMe", timeout=10)
        ok = r.status_code == 200 and bool(r.json().get("ok"))
    except Exception as exc:  # noqa: BLE001 - never echo the URL: it holds the token
        return _fail("telegram getMe", f"call failed ({type(exc).__name__})")
    return (
        _ok("telegram getMe", "the token works")
        if ok
        else _fail("telegram getMe", f"refused (HTTP {r.status_code})")
    )


def check_chrome(loaded: LoadedConfig, data_dir: Path) -> list[Check]:
    out: list[Check] = []
    configured = loaded.config.paths.chrome_path
    try:
        chrome = detect_chrome(Path(configured) if configured else None)
    except FileNotFoundError as exc:
        return [_fail("chrome", str(exc))]
    out.append(
        _ok("chrome", str(chrome))
        if chrome
        else _fail("chrome", "not found: set paths.chrome_path")
    )
    custom = loaded.config.paths.chrome_profile_dir
    profile = Path(custom).expanduser() if custom else data_dir / "chrome-profile"
    lock = profile / "SingletonLock"
    if not profile.exists():
        out.append(_warn("chrome profile", f"{profile} does not exist yet (made on first use)"))
    elif lock.is_symlink() or lock.exists():
        pid = _lock_pid(lock)
        if pid is not None and _alive(pid):
            out.append(_fail("chrome profile", f"in use by a running Chrome (pid {pid}): close it"))
        else:
            out.append(
                _warn("chrome profile", "a stale lock file from a crashed Chrome (harmless)")
            )
    else:
        out.append(_ok("chrome profile", f"{profile} found, not locked"))
    return out


def _lock_pid(lock: Path) -> int | None:
    try:
        target = os.readlink(lock)
    except OSError:
        return None
    tail = target.rsplit("-", 1)[-1]
    return int(tail) if tail.isdigit() else None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def check_migrations(data_dir: Path) -> Check:
    db = data_dir / "db.sqlite"
    if not db.exists():
        return _warn("database", "no database yet (made by the first command)")
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    head = ScriptDirectory.from_config(cfg).get_current_head()
    engine = make_engine(sqlite_url(db))
    try:
        if "alembic_version" not in inspect(engine).get_table_names():
            return _fail("migrations", f"database has no version; expected {head}")
        with engine.connect() as conn:
            current = conn.execute(text("select version_num from alembic_version")).scalar()
    finally:
        engine.dispose()
    if current == head:
        return _ok("migrations", f"at head ({head})")
    return _fail(
        "migrations",
        f"database is at {current}, head is {head}: run any applypilot command to upgrade",
    )


def check_profile(session: Session | None) -> Check:
    if session is None:
        return _fail("saved profile", "no database")
    n = session.scalar(select(ProfileVersion.id).order_by(ProfileVersion.id.desc()).limit(1))
    return (
        _ok("saved profile", f"version {n}")
        if n
        else _fail("saved profile", "none: `applypilot profile parse` then `profile save --yes`")
    )


def check_fixed_answers(data_dir: Path) -> Check:
    path = data_dir / "fixed_answers.yaml"
    if not path.exists():
        return _fail("fixed answers", f"{path.name} not found")
    try:
        fa = load_fixed_answers(path)
    except Exception as exc:  # noqa: BLE001
        return _fail("fixed answers", f"could not be read ({type(exc).__name__})")
    core, _optional = fa.unanswered()
    if core:
        return _warn(
            "fixed answers", "unanswered core keys (fields stay blank and red): " + ", ".join(core)
        )
    return _ok("fixed answers", f"{len(fa.keys())} answered, all core keys set")


def check_targets(loaded: LoadedConfig, data_dir: Path) -> Check:
    path = data_dir / loaded.config.paths.targets_file
    try:
        t = load_targets(path)
    except FileNotFoundError:
        return _fail("targets", f"{path.name} not found")
    except Exception as exc:  # noqa: BLE001
        return _fail("targets", f"{path.name} is invalid ({type(exc).__name__})")
    return _ok("targets", f"{len(t.companies)} companies")


def check_limits(loaded: LoadedConfig, data_dir: Path) -> list[Check]:
    cfg = loaded.config
    out = [
        _ok(
            "daily cap",
            f"{cfg.daily_apply_cap} real attempts a day; spend cap ${cfg.daily_spend_cap_usd:.2f}",
        )
    ]
    if cfg.dry_run:
        out.append(_ok("dry_run", "on: nothing can be sent"))
    elif safety.live_confirmed(data_dir):
        out.append(
            _warn("dry_run", "OFF and live sending is confirmed: applications can really be sent")
        )
    else:
        out.append(
            _warn(
                "dry_run",
                "OFF but not confirmed: `submit` will refuse until `applypilot confirm-live`",
            )
        )
    reason = safety.pause_reason(data_dir)
    out.append(_warn("emergency stop", reason) if reason else _ok("emergency stop", "not paused"))
    return out


def check_binds(loaded: LoadedConfig) -> Check:
    binds = loaded.config.web.bind
    tailscale = [b for b in binds if b.strip().lower() == "tailscale"]
    try:
        for b in binds:
            if b.strip().lower() != "tailscale":
                check_bind(b)
    except SecurityError as exc:
        return _fail("web binds", str(exc))
    if any(b.strip().lower() != "tailscale" and not _loopback(b) for b in binds):
        return _warn("web binds", "a Tailscale-range address is bound (Tailscale is on hold)")
    if tailscale:
        return _warn("web binds", "'tailscale' is in web.bind (Tailscale is on hold: remove it)")
    return _ok("web binds", "loopback only: " + ", ".join(binds))


def _loopback(addr: str) -> bool:
    import ipaddress

    return ipaddress.ip_address(addr.strip()).is_loopback


def check_disk(data_dir: Path) -> Check:
    free = shutil.disk_usage(data_dir if data_dir.exists() else data_dir.parent).free
    gb = free / (1 << 30)
    if free < HARD_MIN_FREE_BYTES:
        return _fail("disk space", f"{gb:.2f} GB free")
    if free < MIN_FREE_BYTES:
        return _warn("disk space", f"{gb:.2f} GB free")
    return _ok("disk space", f"{gb:.1f} GB free")


def check_discovery(loaded: LoadedConfig, session: Session | None, now: float) -> Check:
    if session is None:
        return _warn("last discovery", "no database")
    last = session.scalar(
        select(Task.finished_at)
        .where(Task.kind == "discover", Task.state == "done")
        .order_by(Task.id.desc())
        .limit(1)
    )
    source = "queued run"
    if last is None:
        last = session.scalar(select(Job.fetched_at).order_by(Job.fetched_at.desc()).limit(1))
        source = "newest job fetched"
    if last is None:
        return _warn("last discovery", "never")
    from datetime import datetime

    age_h = (now - datetime.fromisoformat(last).timestamp()) / 3600
    limit = loaded.config.alerts.discovery_max_age_hours
    detail = f"{last[:16]} UTC ({age_h:.0f} h ago, {source})"
    return (
        _ok("last discovery", detail)
        if age_h <= limit
        else _warn("last discovery", detail + f"; older than {limit} h")
    )


def run_preflight(
    loaded: LoadedConfig,
    telegram_live: bool = False,
    http_get: Callable[..., Any] | None = None,
    now: Callable[[], float] = time.time,
) -> list[Check]:
    import httpx

    data_dir = loaded.data_dir
    out: list[Check] = [check_env_keys(loaded), *check_web_secrets(loaded)]
    out.append(check_telegram(loaded, telegram_live, http_get or httpx.get))
    out += check_chrome(loaded, data_dir)
    out.append(
        _ok("poppler", "pdftotext found")
        if shutil.which("pdftotext")
        else _warn("poppler", "pdftotext missing: resume parsing degrades (brew install poppler)")
    )
    out.append(check_migrations(data_dir))
    session: Session | None = None
    db = data_dir / "db.sqlite"
    if db.exists():
        session = make_session_factory(make_engine(sqlite_url(db)))()
    try:
        out.append(check_profile(session))
        out.append(check_fixed_answers(data_dir))
        out.append(check_targets(loaded, data_dir))
        out += check_limits(loaded, data_dir)
        out.append(check_binds(loaded))
        out.append(check_disk(data_dir))
        out.append(check_discovery(loaded, session, now()))
    finally:
        if session is not None:
            session.close()
    return out


def format_preflight(checks: list[Check]) -> str:
    width = max(len(c.name) for c in checks)
    lines = [f"{c.status:4}  {c.name:{width}}  {c.detail}".rstrip() for c in checks]
    n = {s: sum(1 for c in checks if c.status == s) for s in ("PASS", "WARN", "FAIL")}
    lines.append(f"\n{n['PASS']} pass, {n['WARN']} warn, {n['FAIL']} fail")
    return "\n".join(lines)
