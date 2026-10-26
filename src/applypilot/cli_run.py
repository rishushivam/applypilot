"""`applypilot run`, `web-password` and `gen-secret`."""

from __future__ import annotations

import asyncio
from pathlib import Path

import typer

from applypilot.cli_common import ConfigOpt, DataDirOpt, chrome_profile, load, session_factory
from applypilot.core.config import ConfigError
from applypilot.runner_main import (
    AlreadyRunning,
    Services,
    acquire_lock,
    serve,
    startup_reconcile,
)
from applypilot.telegram_bot import TelegramRuntime
from applypilot.web.security import SecurityError, hash_password, new_secret


def run(
    no_telegram: bool = typer.Option(False, "--no-telegram", help="Do not start the Telegram bot"),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Start the web app, worker, daily scheduler, Telegram bot and alerts (one instance)."""
    loaded = load(config, data_dir)
    try:
        lock = acquire_lock(loaded.data_dir)
    except AlreadyRunning as exc:
        typer.echo(f"Refused: {exc}", err=True)
        raise typer.Exit(2) from exc
    factory = session_factory(loaded)
    try:
        services = Services(loaded, factory, config.resolve())
        services.web_deps()  # fail loudly now: missing secrets, a bind address that is not allowed
    except (ConfigError, SecurityError) as exc:
        lock.close()
        typer.echo(f"Cannot start: {exc}", err=True)
        typer.echo(
            "Set WEB_PASSWORD_HASH (`applypilot web-password`) and SESSION_SECRET (`applypilot gen-secret`) in .env.",
            err=True,
        )
        raise typer.Exit(2) from exc
    jobs, task_ids = startup_reconcile(factory)
    for jid in jobs:
        typer.echo(
            f"NOTE: {jid} was in flight when the last run stopped; it is now needs_attention.",
            err=True,
        )
    telegram = None
    token = loaded.secrets.get("TELEGRAM_BOT_TOKEN")
    chat = loaded.secrets.get("TELEGRAM_ALLOWED_CHAT_ID")
    if loaded.config.telegram.enabled and not no_telegram:
        if token and chat:
            telegram = TelegramRuntime(
                token.get_secret_value(),
                chat.get_secret_value(),
                factory,
                loaded.data_dir,
                loaded.config.web.port,
            )
        else:
            typer.echo(
                "Telegram is off: set TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_CHAT_ID in .env.",
                err=True,
            )
    typer.echo(
        f"ApplyPilot is running: http://{services.binds[0]}:{loaded.config.web.port}  "
        f"(binds: {', '.join(services.binds)}; dry_run={loaded.config.dry_run}; "
        f"telegram={'on' if telegram else 'off'}). Ctrl-C to stop."
    )
    try:
        asyncio.run(serve(services, telegram))
    finally:
        lock.close()
    _ = task_ids


def web_password() -> None:
    """Make the hash for WEB_PASSWORD_HASH. The password is typed here, never stored; paste the line into .env."""
    pw = typer.prompt("New web password (12+ characters)", hide_input=True)
    if pw != typer.prompt("Again", hide_input=True):
        typer.echo("They differ. Nothing made.", err=True)
        raise typer.Exit(2)
    try:
        typer.echo(
            "Add this line to .env (keep the quotes):\n\nWEB_PASSWORD_HASH='"
            + hash_password(pw)
            + "'"
        )
    except SecurityError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc


def gen_secret() -> None:
    """Make a random SESSION_SECRET. Paste the line into .env."""
    typer.echo("Add this line to .env:\n\nSESSION_SECRET=" + new_secret())


def preflight(
    telegram: bool = typer.Option(
        False, "--telegram", help="Also call Telegram getMe (one request)"
    ),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """PASS / WARN / FAIL for everything the pilot needs. Names only, never values. Exit 1 on FAIL."""
    from applypilot.preflight import format_preflight, run_preflight

    loaded = load(config, data_dir)
    checks = run_preflight(loaded, telegram_live=telegram)
    typer.echo(format_preflight(checks))
    if any(c.status == "FAIL" for c in checks):
        raise typer.Exit(1)


def backup(
    keep: int = typer.Option(14, "--keep", help="How many of each kind to keep"),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Back up the database, resumes and your data files now (the app also does it nightly)."""
    from applypilot.backup import run_backup

    loaded = load(config, data_dir)
    r = run_backup(loaded.data_dir, keep)
    for name in r.made:
        typer.echo(f"wrote data/backups/{name}")
    for note in r.skipped:
        typer.echo(f"skipped: {note}")
    if r.removed:
        typer.echo(f"removed {len(r.removed)} old backup(s)")


def snapshot_form(
    url: str = typer.Argument(..., help="An application page to record (read-only)"),
    ats: str = typer.Option(..., "--ats", help="lever or ashby"),
    name: str = typer.Option(..., "--name", help="A short name, e.g. paytm-backend"),
    out: Path = typer.Option(Path("tests/fixtures/forms"), "--out", help="Where to save it"),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Record a real application form as a sanitized snapshot plus its expected schema (live, read-only)."""
    from applypilot.apply.snapshot import snapshot_live
    from applypilot.intake.link import IntakeError, check_link

    loaded = load(config, data_dir)
    try:
        check_link(url)
    except IntakeError as exc:
        typer.echo(f"Refused: {exc}", err=True)
        raise typer.Exit(2) from exc
    html, js = snapshot_live(url, ats, name, out, chrome_profile(loaded))
    typer.echo(f"saved {html} and {js}; review them for anything private before committing")


def snapshot_check(
    root: Path = typer.Option(Path("tests/fixtures/forms"), "--root"),
) -> None:
    """Re-read every saved snapshot with the current reader and compare with its expected schema."""
    from applypilot.apply.snapshot import check_snapshots

    results = check_snapshots(root)
    if not results:
        typer.echo(f"no snapshots in {root}")
        return
    for r in results:
        typer.echo(f"{'OK  ' if r.ok else 'FAIL'}  {r.name}  {r.detail}".rstrip())
    if not all(r.ok for r in results):
        raise typer.Exit(1)


def chrome(
    url: str = typer.Argument("https://www.linkedin.com/login", help="Page to open first"),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Open Chrome in the tool's own profile so YOU can sign in to the sites you use.

    Type your passwords there yourself; the profile keeps the sessions, and later fills and handoffs
    reuse them. Close this Chrome window before running apply or handoff (a profile has one owner)."""
    import subprocess

    from applypilot.core.paths import detect_chrome

    loaded = load(config, data_dir)
    exe = loaded.config.paths.chrome_path
    binary = detect_chrome(Path(exe) if exe else None)
    profile = chrome_profile(loaded)
    profile.mkdir(parents=True, exist_ok=True)
    profile.chmod(0o700)
    typer.echo(
        f"Opening Chrome with the profile at {profile}\nSign in there, then close the window."
    )
    subprocess.Popen([str(binary), f"--user-data-dir={profile}", "--no-first-run", url])  # noqa: S603
