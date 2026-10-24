"""Cross-platform entry point: every Makefile target is also `uv run applypilot <name>`."""

from __future__ import annotations

import subprocess  # noqa: S404
import sys

import typer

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
