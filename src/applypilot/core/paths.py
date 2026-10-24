"""Cross-platform path helpers (pathlib + platformdirs only)."""

from __future__ import annotations

import os
import platform
from collections.abc import Mapping, Sequence
from pathlib import Path

import platformdirs

APP_NAME = "applypilot"


def user_config_dir() -> Path:
    return Path(platformdirs.user_config_dir(APP_NAME))


def resolve_under(base: Path, p: str | Path) -> Path:
    """Resolve ``p`` against ``base`` unless it is already absolute."""
    path = Path(p).expanduser()
    return path if path.is_absolute() else base / path


def default_chrome_candidates() -> dict[str, list[Path]]:
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    prog = [Path(os.environ.get(v, "")) for v in ("PROGRAMFILES", "PROGRAMFILES(X86)")]
    return {
        "Darwin": [Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")],
        "Linux": [
            Path("/usr/bin/google-chrome"),
            Path("/usr/bin/google-chrome-stable"),
            Path("/opt/google/chrome/chrome"),
        ],
        "Windows": [
            *(p / "Google" / "Chrome" / "Application" / "chrome.exe" for p in prog),
            local / "Google" / "Chrome" / "Application" / "chrome.exe",
        ],
    }


def detect_chrome(
    override: Path | None = None,
    system: str | None = None,
    candidates: Mapping[str, Sequence[Path]] | None = None,
) -> Path | None:
    """Find Chrome for the current OS. A config override must exist or we fail loudly."""
    if override is not None:
        if not override.exists():
            raise FileNotFoundError(f"Configured Chrome path does not exist: {override}")
        return override
    table = candidates if candidates is not None else default_chrome_candidates()
    for path in table.get(system or platform.system(), []):
        if path.exists():
            return path
    return None
