import sys
from pathlib import Path

import pytest

from applypilot.core.paths import detect_chrome, resolve_under, user_config_dir


def test_resolve_under_relative_and_absolute(tmp_path: Path) -> None:
    assert resolve_under(tmp_path, "data") == tmp_path / "data"
    abs_p = tmp_path / "elsewhere"
    assert resolve_under(tmp_path / "x", abs_p) == abs_p


def test_user_config_dir_is_absolute() -> None:
    assert user_config_dir().is_absolute()


def test_chrome_override_wins(tmp_path: Path) -> None:
    exe = tmp_path / "chrome"
    exe.write_text("")
    assert detect_chrome(override=exe, system="Linux") == exe


def test_chrome_override_missing_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        detect_chrome(override=tmp_path / "nope", system="Linux")


@pytest.mark.parametrize("system", ["Darwin", "Linux", "Windows"])
def test_chrome_detection_per_os_uses_candidates(system: str, tmp_path: Path) -> None:
    found = tmp_path / "chrome-bin"
    found.write_text("")
    got = detect_chrome(system=system, candidates={system: [found]})
    assert got == found


def test_chrome_not_found_returns_none() -> None:
    assert (
        detect_chrome(system="Linux", candidates={"Linux": [Path("/definitely/not/here")]}) is None
    )


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_default_mac_candidates_mention_google_chrome() -> None:
    from applypilot.core.paths import default_chrome_candidates

    assert any("Google Chrome" in str(p) for p in default_chrome_candidates()["Darwin"])


def test_no_hardcoded_home_paths_or_shell_calls_in_src() -> None:
    root = Path(__file__).resolve().parents[2] / "src"
    for py in root.rglob("*.py"):
        text = py.read_text()
        assert "/Users/" not in text, py
        assert "os.system" not in text, py
        assert "shell=True" not in text, py
