"""Helpers shared by the CLI modules."""

from __future__ import annotations

from pathlib import Path

import typer
from sqlalchemy.orm import Session, sessionmaker

from applypilot.core.config import LoadedConfig, load_config
from applypilot.core.db import make_engine, make_session_factory, sqlite_url, upgrade
from applypilot.core.logging import configure_logging

ConfigOpt = typer.Option(Path("config.yaml"), "--config", help="Path to config.yaml")


def load(config: Path) -> LoadedConfig:
    if not config.exists():
        typer.echo(f"{config} not found: copy config.example.yaml to config.yaml first.", err=True)
        raise typer.Exit(1)
    loaded = load_config(config, env_file=config.parent / ".env")
    configure_logging(loaded.secrets.values())
    loaded.data_dir.mkdir(parents=True, exist_ok=True)
    return loaded


def session_factory(loaded: LoadedConfig) -> sessionmaker[Session]:
    url = sqlite_url(loaded.data_dir / "db.sqlite")
    upgrade(url)
    return make_session_factory(make_engine(url))
