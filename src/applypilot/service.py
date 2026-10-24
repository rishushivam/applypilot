"""Boot-time service definitions, keep-awake helper and host readiness checks (per OS)."""

from __future__ import annotations

import os
import subprocess  # noqa: S404
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

LABEL = "com.applypilot.agent"
_FILENAMES = {
    "Darwin": f"{LABEL}.plist",
    "Linux": "applypilot.service",
    "Windows": "ApplyPilot.xml",
}


def service_filename(system: str) -> str:
    return _FILENAMES[system]


def render_service(system: str, python: str, workdir: Path, log_dir: Path) -> str:
    wd, py = str(workdir), python
    if system == "Darwin":
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key>
  <array><string>{escape(py)}</string><string>-m</string><string>applypilot</string><string>run</string></array>
  <key>WorkingDirectory</key><string>{escape(wd)}</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>{escape(str(log_dir / "applypilot.out.log"))}</string>
  <key>StandardErrorPath</key><string>{escape(str(log_dir / "applypilot.err.log"))}</string>
</dict>
</plist>
"""
    if system == "Linux":
        return f"""[Unit]
Description=ApplyPilot agent (api + worker)
After=network-online.target

[Service]
WorkingDirectory={wd}
ExecStart={py} -m applypilot run
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
"""
    if system == "Windows":
        return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers><LogonTrigger><Enabled>true</Enabled></LogonTrigger></Triggers>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(py)}</Command>
      <Arguments>-m applypilot run</Arguments>
      <WorkingDirectory>{escape(wd)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""
    raise ValueError(f"Unsupported OS {system!r}")


def install_hint(system: str, path: Path) -> str:
    if system == "Darwin":
        return (
            f"cp {path} ~/Library/LaunchAgents/ && "
            f"launchctl load ~/Library/LaunchAgents/{path.name}"
        )
    if system == "Linux":
        return (
            f"mkdir -p ~/.config/systemd/user && cp {path} ~/.config/systemd/user/ && "
            "systemctl --user enable --now applypilot.service"
        )
    return f'schtasks /Create /TN ApplyPilot /XML "{path}"'


def keep_awake_command(system: str) -> list[str] | None:
    """Command that blocks sleep while it runs. None = needs the in-process Windows API."""
    if system == "Darwin":
        return ["caffeinate", "-dimsu"]
    if system == "Linux":
        return [
            "systemd-inhibit", "--what=sleep:idle", "--who=applypilot",
            "--why=job agent", "sleep", "infinity",
        ]  # fmt: skip
    return None


def keep_awake_windows() -> None:  # pragma: no cover - Windows only
    import ctypes
    import time

    es_continuous, es_system, es_display = 0x80000000, 0x00000001, 0x00000002
    ctypes.windll.kernel32.SetThreadExecutionState(es_continuous | es_system | es_display)  # type: ignore[attr-defined]
    while True:
        time.sleep(3600)


@dataclass(frozen=True)
class HostCheck:
    name: str
    ok: bool
    detail: str


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(  # noqa: S603
            cmd, capture_output=True, text=True, timeout=10, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def host_checks(
    system: str,
    data_dir: Path,
    chrome: Path | None,
    run: Callable[[list[str]], str] = _run,
    python_version: tuple[int, int] | None = None,
) -> list[HostCheck]:
    """Read-only readiness report. Creates only data/chrome-profile (mode 0700)."""
    major_minor = python_version or (sys.version_info.major, sys.version_info.minor)
    checks = [
        HostCheck(
            "python", major_minor >= (3, 12), f"{major_minor[0]}.{major_minor[1]} (need >= 3.12)"
        )
    ]
    checks.append(
        HostCheck(
            "chrome",
            chrome is not None,
            str(chrome) if chrome else "not found; set paths.chrome_path",
        )
    )
    profile = data_dir / "chrome-profile"
    profile.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        profile.chmod(0o700)
    checks.append(HostCheck("dedicated chrome profile", True, str(profile)))
    if system == "Darwin":
        fv = run(["fdesetup", "status"])
        checks.append(HostCheck("disk encryption", "On" in fv, fv.strip() or "unknown (FileVault)"))
        sleep_ok = False
        for line in run(["pmset", "-g"]).splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "sleep":
                sleep_ok = parts[1] == "0"
        checks.append(
            HostCheck(
                "sleep disabled", sleep_ok,
                "ok" if sleep_ok else "run: sudo pmset -c sleep 0 (or `applypilot keep-awake`)",
            )
        )  # fmt: skip
    else:
        checks.append(HostCheck("disk encryption", False, "manual check: BitLocker / LUKS"))
        checks.append(HostCheck("sleep disabled", False, "manual check: power plan / suspend"))
    return checks
