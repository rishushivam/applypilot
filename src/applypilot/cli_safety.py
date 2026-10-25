"""`pause`, `resume` and `confirm-live`: the pilot's safety switches (see apply/safety.py)."""

from __future__ import annotations

from pathlib import Path

import typer

from applypilot.apply import safety
from applypilot.cli_common import ConfigOpt, DataDirOpt, load


def pause(
    reason: str = typer.Option("", "--reason", help="Why (shown when something is refused)"),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Emergency stop: `apply` and `submit` refuse until `resume`."""
    loaded = load(config, data_dir)
    path = safety.pause(loaded.data_dir, reason)
    typer.echo(f"Paused ({path}). Nothing will be filled or submitted until `applypilot resume`.")


def resume(config: Path = ConfigOpt, data_dir: Path | None = DataDirOpt) -> None:
    """Lift the emergency stop."""
    loaded = load(config, data_dir)
    if safety.resume(loaded.data_dir):
        typer.echo("Resumed.")
    else:
        typer.echo("Was not paused.")


def confirm_live(config: Path = ConfigOpt, data_dir: Path | None = DataDirOpt) -> None:
    """One-time confirmation before applications can really be sent (dry_run off)."""
    loaded = load(config, data_dir)
    if safety.live_confirmed(loaded.data_dir):
        typer.echo("Live sending was already confirmed.")
        return
    typer.echo(
        "With dry_run: false, `submit --yes` really sends applications in your name.\n"
        "Each one still needs your approval of an exact package. The daily cap is "
        f"{loaded.config.daily_apply_cap}.\n"
        f"To allow it, type exactly: {safety.LIVE_PHRASE}"
    )
    typed = typer.prompt("", default="", show_default=False)
    if not safety.confirm_live(loaded.data_dir, typed):
        typer.echo("Not confirmed. Nothing changed.", err=True)
        raise typer.Exit(2)
    typer.echo("Confirmed. `submit --yes` can now send when dry_run is false.")
