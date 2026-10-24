from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from applypilot.discovery.targets import Targets, load_targets
from applypilot.profile.fixed_answers import FixedAnswers, load_fixed_answers

ROOT = Path(__file__).resolve().parents[2]


def test_targets_template_loads_and_is_valid() -> None:
    t = load_targets(ROOT / "data" / "targets.example.yaml")
    assert {c.ats for c in t.companies} == {"greenhouse", "lever", "ashby"}
    assert t.search.roles == [] and t.search.max_posting_age_days is None


def test_missing_targets_file_explains_how_to_create_it(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="targets.example.yaml"):
        load_targets(tmp_path / "targets.yaml")


def test_targets_validation() -> None:
    with pytest.raises(ValidationError):
        Targets.model_validate({"companies": [{"name": "X", "ats": "workday", "board": "x"}]})
    with pytest.raises(ValidationError):
        Targets.model_validate({"search": {"seniority": ["wizard"]}})
    with pytest.raises(ValidationError, match="duplicate"):
        Targets.model_validate(
            {
                "companies": [
                    {"name": "A", "ats": "lever", "board": "x"},
                    {"name": "B", "ats": "lever", "board": "X"},
                ]
            }
        )
    ok = Targets.model_validate({"search": {"seniority": ["Senior", "MID"]}})
    assert ok.search.seniority == ["senior", "mid"]


def test_fixed_answers_template_has_every_key_and_no_values() -> None:
    raw = yaml.safe_load((ROOT / "data" / "fixed_answers.example.yaml").read_text())
    top = set(FixedAnswers.model_fields)
    assert top <= set(raw)
    assert all(raw[k] is None for k in top - {"demographics", "extra"})
    assert raw["demographics"] and all(v is None for v in raw["demographics"].values())
    fa = load_fixed_answers(ROOT / "data" / "fixed_answers.example.yaml")
    assert fa.keys() == []  # an unfilled copy answers nothing


def test_filled_template_keys_are_picked_up(tmp_path: Path) -> None:
    raw = yaml.safe_load((ROOT / "data" / "fixed_answers.example.yaml").read_text())
    raw["work_authorization"] = "Citizen"
    raw["demographics"]["gender"] = "Prefer not to say"
    p = tmp_path / "f.yaml"
    p.write_text(yaml.safe_dump(raw))
    assert set(load_fixed_answers(p).keys()) == {"work_authorization", "demographics.gender"}


@pytest.mark.parametrize("board", ["../x", "a/b", "a?b", "a b", ""])
def test_targets_reject_unsafe_board_names(board: str) -> None:
    with pytest.raises(ValidationError):
        Targets.model_validate({"companies": [{"name": "X", "ats": "lever", "board": board}]})
