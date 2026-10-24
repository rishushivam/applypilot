import configparser
import plistlib
import xml.etree.ElementTree as ET  # noqa: S405
from pathlib import Path

import pytest
from typer.testing import CliRunner

from applypilot.cli import app
from applypilot.service import (
    HostCheck,
    host_checks,
    keep_awake_command,
    render_service,
    service_filename,
)

PY = "/opt/py/bin/python"
WD = Path("/srv/applypilot")


def test_launchd_plist_is_valid_and_runs_the_app() -> None:
    data = plistlib.loads(render_service("Darwin", PY, WD, WD / "data" / "logs").encode())
    assert data["Label"] == "com.applypilot.agent"
    assert data["ProgramArguments"] == [PY, "-m", "applypilot", "run"]
    assert data["RunAtLoad"] is True and data["KeepAlive"] is True
    assert data["WorkingDirectory"] == str(WD)
    assert data["StandardErrorPath"].endswith("applypilot.err.log")


def test_systemd_unit_is_valid() -> None:
    cp = configparser.ConfigParser(strict=False)
    cp.optionxform = str  # type: ignore[assignment,method-assign]
    cp.read_string(render_service("Linux", PY, WD, WD / "logs"))
    assert cp["Service"]["ExecStart"] == f"{PY} -m applypilot run"
    assert cp["Service"]["Restart"] == "on-failure"
    assert cp["Service"]["WorkingDirectory"] == str(WD)
    assert cp["Install"]["WantedBy"] == "default.target"


def test_windows_task_xml_is_valid() -> None:
    root = ET.fromstring(render_service("Windows", PY, WD, WD / "logs"))  # noqa: S314
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root.find(".//t:LogonTrigger", ns) is not None
    assert root.find(".//t:Exec/t:Command", ns).text == PY  # type: ignore[union-attr]
    assert root.find(".//t:Exec/t:Arguments", ns).text == "-m applypilot run"  # type: ignore[union-attr]


def test_unknown_os_rejected() -> None:
    with pytest.raises(ValueError, match="Unsupported"):
        render_service("Plan9", PY, WD, WD)


def test_filenames_per_os() -> None:
    assert service_filename("Darwin") == "com.applypilot.agent.plist"
    assert service_filename("Linux") == "applypilot.service"
    assert service_filename("Windows") == "ApplyPilot.xml"


def test_keep_awake_commands() -> None:
    mac, linux = keep_awake_command("Darwin"), keep_awake_command("Linux")
    assert mac is not None and mac[0] == "caffeinate"
    assert linux is not None and linux[0] == "systemd-inhibit"
    assert keep_awake_command("Windows") is None  # handled with SetThreadExecutionState


def test_install_service_writes_file_but_never_loads_it(tmp_path: Path) -> None:
    r = CliRunner().invoke(app, ["install-service", "--os", "Darwin", "--out-dir", str(tmp_path)])
    assert r.exit_code == 0, r.output
    f = tmp_path / "com.applypilot.agent.plist"
    assert f.exists()
    assert "launchctl" in r.output and "NOT loaded" in r.output


def _runner(outputs: dict[str, str]):  # type: ignore[no-untyped-def]
    def run(cmd: list[str]) -> str:
        return outputs.get(cmd[0], "")

    return run


def test_host_checks_macos_reports_filevault_and_sleep(tmp_path: Path) -> None:
    checks = host_checks(
        "Darwin",
        tmp_path,
        chrome=Path("/Applications/Chrome"),
        run=_runner({"fdesetup": "FileVault is On.", "pmset": " sleep\t\t0\n displaysleep 10"}),
        python_version=(3, 12),
    )
    by = {c.name: c for c in checks}
    assert by["disk encryption"].ok and by["sleep disabled"].ok and by["python"].ok
    assert by["chrome"].ok
    assert (tmp_path / "chrome-profile").is_dir()


def test_host_checks_flag_problems(tmp_path: Path) -> None:
    checks = host_checks(
        "Darwin",
        tmp_path,
        chrome=None,
        run=_runner({"fdesetup": "FileVault is Off.", "pmset": " sleep 10"}),
        python_version=(3, 11),
    )
    by = {c.name: c for c in checks}
    assert not by["disk encryption"].ok and not by["sleep disabled"].ok
    assert not by["chrome"].ok and not by["python"].ok


def test_host_checks_non_mac_marks_manual_items(tmp_path: Path) -> None:
    checks = host_checks("Linux", tmp_path, chrome=None, run=_runner({}), python_version=(3, 12))
    assert all(isinstance(c, HostCheck) for c in checks)
    assert any(c.name == "disk encryption" and not c.ok and "manual" in c.detail for c in checks)
