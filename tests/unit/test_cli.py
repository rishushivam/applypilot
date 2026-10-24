import sys

from typer.testing import CliRunner

from applypilot.cli import app, commands_for

runner = CliRunner()


def test_help_lists_every_makefile_target() -> None:
    out = runner.invoke(app, ["--help"]).output
    for name in ("check", "lint", "typecheck", "test", "fmt"):
        assert name in out


def test_check_is_lint_then_typecheck_then_test() -> None:
    assert commands_for("check") == commands_for("lint") + commands_for("typecheck") + commands_for(
        "test"
    )


def test_commands_use_current_interpreter_not_shell() -> None:
    for name in ("lint", "typecheck", "test", "fmt"):
        for cmd in commands_for(name):
            assert cmd[0] == sys.executable
            assert cmd[1] == "-m"


def test_unknown_target_rejected() -> None:
    try:
        commands_for("nope")
    except KeyError:
        return
    raise AssertionError("expected KeyError")


def test_run_is_not_available_until_phase_4() -> None:
    result = runner.invoke(app, ["run"])
    assert result.exit_code == 2
