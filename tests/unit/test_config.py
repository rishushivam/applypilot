from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from applypilot.core.config import ConfigError, load_config

ROOT = Path(__file__).resolve().parents[2]


def _tier(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "provider": "anthropic",
        "model": "m",
        "api_key_env": "ANTHROPIC_API_KEY",
        "input_price_per_mtok": 1.0,
        "output_price_per_mtok": 5.0,
    }
    base.update(over)
    return base


def _write(tmp_path: Path, **over: object) -> Path:
    cfg: dict[str, object] = {
        "tiers": {k: _tier() for k in ("score", "map", "tailor", "agent", "parse")},
    }
    cfg.update(over)
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(cfg))
    return p


def test_example_config_loads() -> None:
    cfg = load_config(ROOT / "config.example.yaml", environ={}).config
    assert cfg.score_threshold == 70
    assert cfg.daily_apply_cap == 15
    assert cfg.daily_spend_cap_usd == 2.0
    assert cfg.dry_run is True
    assert cfg.decision.backend == "auto"
    assert cfg.decision.jev_tasks == []


def test_all_five_tiers_required(tmp_path: Path) -> None:
    p = _write(tmp_path)
    data = yaml.safe_load(p.read_text())
    del data["tiers"]["agent"]
    p.write_text(yaml.safe_dump(data))
    with pytest.raises(ValidationError):
        load_config(p, environ={})


def test_blank_model_rejected(tmp_path: Path) -> None:
    p = _write(
        tmp_path, tiers={k: _tier(model="") for k in ("score", "map", "tailor", "agent", "parse")}
    )
    with pytest.raises(ValidationError):
        load_config(p, environ={})


def test_unknown_key_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        load_config(_write(tmp_path, bogus=1), environ={})


def test_data_dir_resolved_relative_to_config(tmp_path: Path) -> None:
    loaded = load_config(_write(tmp_path), environ={})
    assert loaded.data_dir == tmp_path / "data"


def test_require_missing_secret_fails(tmp_path: Path) -> None:
    loaded = load_config(_write(tmp_path), environ={})
    with pytest.raises(ConfigError):
        loaded.api_key_for("score")


def test_secret_from_env_and_dotenv(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("ANTHROPIC_API_KEY=from-file\nTELEGRAM_BOT_TOKEN=tg-file\n")
    loaded = load_config(_write(tmp_path), env_file=env_file, environ={})
    assert loaded.api_key_for("score").get_secret_value() == "from-file"
    loaded2 = load_config(
        _write(tmp_path), env_file=env_file, environ={"ANTHROPIC_API_KEY": "from-env"}
    )
    assert loaded2.api_key_for("score").get_secret_value() == "from-env"


def test_secrets_never_in_repr(tmp_path: Path) -> None:
    loaded = load_config(_write(tmp_path), environ={"ANTHROPIC_API_KEY": "sk-ant-SUPERSECRET"})
    for text in (repr(loaded), str(loaded), repr(loaded.secrets), repr(loaded.config)):
        assert "SUPERSECRET" not in text


def test_secrets_only_collects_known_names(tmp_path: Path) -> None:
    loaded = load_config(
        _write(tmp_path), environ={"ANTHROPIC_API_KEY": "a", "UNRELATED_THING": "x"}
    )
    assert loaded.secrets.get("UNRELATED_THING") is None
    assert loaded.secrets.get("ANTHROPIC_API_KEY") is not None


def test_local_openai_compat_tier_needs_no_key(tmp_path: Path) -> None:
    tiers = {k: _tier() for k in ("score", "map", "tailor", "agent", "parse")}
    tiers["map"] = _tier(
        provider="openai_compat", base_url="http://localhost:11434/v1", api_key_env=None
    )
    loaded = load_config(_write(tmp_path, tiers=tiers), environ={})
    assert loaded.config.tiers.map.api_key_env is None


def test_openai_compat_requires_base_url(tmp_path: Path) -> None:
    tiers = {k: _tier() for k in ("score", "map", "tailor", "agent", "parse")}
    tiers["map"] = _tier(provider="openai_compat", api_key_env=None)
    with pytest.raises(ValidationError):
        load_config(_write(tmp_path, tiers=tiers), environ={})


def test_negative_prices_and_caps_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        load_config(_write(tmp_path, daily_spend_cap_usd=-1), environ={})
    tiers = {
        k: _tier(input_price_per_mtok=-1) for k in ("score", "map", "tailor", "agent", "parse")
    }
    with pytest.raises(ValidationError):
        load_config(_write(tmp_path, tiers=tiers), environ={})


def test_fallback_thresholds_must_be_at_least_as_strict_as_jev(tmp_path: Path) -> None:
    bad = {
        "thresholds": {
            "jev": {"green": 0.9, "yellow": 0.6},
            "fallback": {"green": 0.8, "yellow": 0.5},
        }
    }
    with pytest.raises(ValidationError):
        load_config(_write(tmp_path, decision=bad), environ={})


def test_thresholds_green_not_below_yellow(tmp_path: Path) -> None:
    bad = {"thresholds": {"fallback": {"green": 0.5, "yellow": 0.9}}}
    with pytest.raises(ValidationError):
        load_config(_write(tmp_path, decision=bad), environ={})


def test_jev_tasks_must_be_known(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        load_config(_write(tmp_path, decision={"jev_tasks": ["make_coffee"]}), environ={})


def test_jev_key_is_optional(tmp_path: Path) -> None:
    loaded = load_config(_write(tmp_path), environ={})
    assert loaded.jev_key() is None
    loaded2 = load_config(_write(tmp_path), environ={"JEV_API_KEY": "k"})
    assert loaded2.jev_key() is not None
