"""Cross-platform entry point: every Makefile target is also `uv run applypilot <name>`."""

from __future__ import annotations

import subprocess  # noqa: S404
import sys
from pathlib import Path

import typer

from applypilot.core.config import LoadedConfig, load_config
from applypilot.core.costs import CostGuard, DbCostRecorder
from applypilot.core.db import (
    make_engine,
    make_session_factory,
    session_scope,
    sqlite_url,
    upgrade,
)
from applypilot.core.logging import configure_logging
from applypilot.llm.client import CallRecorder, LLMClient
from applypilot.profile.parser import (
    extract_text,
    format_draft,
    load_draft,
    parse_resume,
    save_draft_file,
    save_profile,
)

app = typer.Typer(no_args_is_help=True, add_completion=False, help="ApplyPilot")


# Coverage gate (spec section 11): 95% on the safety-critical modules.
GATED_MODULES = ("applypilot.core.states",)
_COV = [*(f"--cov={m}" for m in GATED_MODULES), "--cov-report=term-missing", "--cov-fail-under=95"]


def _py(*args: str) -> list[str]:
    return [sys.executable, "-m", *args]


_STEPS: dict[str, list[list[str]]] = {
    "lint": [_py("ruff", "check", "."), _py("ruff", "format", "--check", ".")],
    "typecheck": [_py("mypy", "src", "tests")],
    "test": [_py("pytest", *_COV)],
    "fmt": [_py("ruff", "check", "--fix", "."), _py("ruff", "format", ".")],
}
_STEPS["check"] = _STEPS["lint"] + _STEPS["typecheck"] + _STEPS["test"]


def commands_for(name: str) -> list[list[str]]:
    return _STEPS[name]


def _run(name: str) -> None:
    for cmd in commands_for(name):
        code = subprocess.run(cmd, check=False).returncode  # noqa: S603
        if code != 0:
            raise typer.Exit(code)


@app.command()
def check() -> None:
    """ruff + mypy + pytest (excluding live tests)."""
    _run("check")


@app.command()
def lint() -> None:
    """ruff check and format --check."""
    _run("lint")


@app.command()
def typecheck() -> None:
    """mypy strict."""
    _run("typecheck")


@app.command()
def test() -> None:
    """pytest (excluding live tests)."""
    _run("test")


@app.command()
def fmt() -> None:
    """Auto-fix with ruff."""
    _run("fmt")


@app.command()
def run() -> None:
    """Start api + worker (arrives in Phase 4)."""
    typer.echo("`run` is not available yet: api and worker land in Phase 4.", err=True)
    raise typer.Exit(2)


profile_app = typer.Typer(no_args_is_help=True, help="Parse, review and save your profile.")
app.add_typer(profile_app, name="profile")

ConfigOpt = typer.Option(Path("config.yaml"), "--config", help="Path to config.yaml")


def _load(config: Path) -> LoadedConfig:
    if not config.exists():
        typer.echo(f"{config} not found: copy config.example.yaml to config.yaml first.", err=True)
        raise typer.Exit(1)
    loaded = load_config(config, env_file=config.parent / ".env")
    configure_logging(loaded.secrets.values())
    loaded.data_dir.mkdir(parents=True, exist_ok=True)
    return loaded


def _build_llm(loaded: LoadedConfig, recorder: CallRecorder | None) -> LLMClient:
    from applypilot.llm.providers.factory import build_llm_client

    return build_llm_client(loaded, recorder)


def _draft_path(loaded: LoadedConfig) -> Path:
    return loaded.data_dir / "inbox" / "profile_draft.json"


def _factory(loaded: LoadedConfig):  # type: ignore[no-untyped-def]
    url = sqlite_url(loaded.data_dir / "db.sqlite")
    upgrade(url)
    return make_session_factory(make_engine(url))


@profile_app.command("parse")
def profile_parse(resume: Path, config: Path = ConfigOpt) -> None:
    """Parse a resume into a DRAFT profile for review. Nothing is saved."""
    loaded = _load(config)
    cfg = loaded.config
    recorder = DbCostRecorder(
        _factory(loaded), CostGuard(cfg.daily_spend_cap_usd, cfg.per_job_token_budget)
    )
    draft = parse_resume(_build_llm(loaded, recorder), extract_text(resume))
    save_draft_file(_draft_path(loaded), draft)
    typer.echo(format_draft(draft))
    typer.echo(f"\nDraft written to {_draft_path(loaded)}. Profile NOT saved.")
    typer.echo("Review it, edit the draft JSON if needed, then run: applypilot profile save --yes")


@profile_app.command("show")
def profile_show(config: Path = ConfigOpt) -> None:
    """Print the current draft."""
    loaded = _load(config)
    typer.echo(format_draft(load_draft(_draft_path(loaded))))


@profile_app.command("save")
def profile_save(
    yes: bool = typer.Option(False, "--yes", help="I reviewed the draft and want to save it"),
    config: Path = ConfigOpt,
) -> None:
    """Save the reviewed draft as a new profile version."""
    loaded = _load(config)
    if not yes:
        typer.echo("Refusing to save without --yes. Review with `profile show` first.", err=True)
        raise typer.Exit(2)
    draft = load_draft(_draft_path(loaded))
    with session_scope(_factory(loaded)) as s:
        version = save_profile(s, draft.profile, confirmed=True)
    typer.echo(f"Saved profile version {version}.")
