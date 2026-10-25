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


def test_check_warns_when_poppler_is_missing_but_still_runs(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import shutil

    from applypilot import cli

    ran: list[str] = []
    monkeypatch.setattr(cli, "_run", lambda name: ran.append(name))
    monkeypatch.setattr(shutil, "which", lambda _n: None)
    r = runner.invoke(app, ["check"])
    assert r.exit_code == 0 and ran == ["check"]  # a warning, never a failure
    assert "pdftotext" in r.output and "Install it with" in r.output
    monkeypatch.setattr(shutil, "which", lambda _n: "/usr/bin/pdftotext")
    assert "WARNING" not in runner.invoke(app, ["check"]).output


def test_poppler_hint_per_os(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import platform
    import shutil

    from applypilot.cli import poppler_warning

    monkeypatch.setattr(shutil, "which", lambda _n: None)
    for system, expect in (
        ("Darwin", "brew install poppler"),
        ("Linux", "poppler-utils"),
        ("Windows", "choco install poppler"),
    ):
        monkeypatch.setattr(platform, "system", lambda s=system: s)
        assert expect in (poppler_warning() or "")
