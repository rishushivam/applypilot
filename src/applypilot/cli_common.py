"""Helpers shared by the CLI modules."""

from __future__ import annotations

from pathlib import Path

import typer
from sqlalchemy.orm import Session, sessionmaker

from applypilot.core.config import LoadedConfig, load_config
from applypilot.core.db import make_engine, make_session_factory, sqlite_url, upgrade
from applypilot.core.logging import configure_logging

ConfigOpt = typer.Option(Path("config.yaml"), "--config", help="Path to config.yaml")
DataDirOpt = typer.Option(
    None,
    "--data-dir",
    help="Folder with your data (targets, labels, database). Default: data/ next to config",
)


def where(loaded: LoadedConfig) -> str:
    """Tell the user where data is being looked for and how to point elsewhere."""
    how = "set with --data-dir" if loaded.data_dir_override else "data/ next to the config file"
    return f"looked in {loaded.data_dir} ({how}; config: {loaded.config_path}). Use --data-dir"


def load(config: Path, data_dir: Path | None = None) -> LoadedConfig:
    if not config.exists():
        typer.echo(
            f"{config} not found (current folder: {Path.cwd()}). Copy config.example.yaml to "
            "config.yaml, or pass --config with the right path.",
            err=True,
        )
        raise typer.Exit(1)
    loaded = load_config(config, env_file=config.parent / ".env")
    loaded.data_dir_override = data_dir
    loaded.data_dir.mkdir(parents=True, exist_ok=True)
    # JSON logs go to a file so command output stays readable; secrets are redacted either way.
    log_dir = loaded.data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    stream = (log_dir / "applypilot.jsonl").open("a", encoding="utf-8", buffering=1)
    configure_logging(loaded.secrets.values(), stream=stream)
    return loaded


def session_factory(loaded: LoadedConfig) -> sessionmaker[Session]:
    url = sqlite_url(loaded.data_dir / "db.sqlite")
    upgrade(url)
    return make_session_factory(make_engine(url))
