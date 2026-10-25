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


def test_run_is_a_registered_command_and_help_does_not_start_anything() -> None:
    # never invoke `run` itself here: with real keys in .env it would start the whole app
    result = runner.invoke(app, ["run", "--help"])
    assert result.exit_code == 0 and "Start the web app" in result.output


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


def test_check_says_exactly_what_the_filler_does_with_unanswered_demographic_keys(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from applypilot.cli import fixed_answers_lines

    path = tmp_path / "fixed_answers.yaml"
    path.write_text(
        "work_authorization: Yes\nneeds_sponsorship: false\nnotice_period: 30 days\nsalary_expectation: 1 LPA\nrelocation: Yes\n"
    )
    text = "\n".join(fixed_answers_lines(path))
    assert "treated as 'decline'" not in text
    assert "blank and red" in text and "'decline'" in text and "authorized_countries" in text
    path.write_text(path.read_text() + "authorized_countries: [India]\n")
    assert "authorized_countries" not in "\n".join(fixed_answers_lines(path))
