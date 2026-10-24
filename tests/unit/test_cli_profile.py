import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from applypilot import cli
from applypilot.core.config import Capabilities, TierConfig
from applypilot.core.db import make_engine, make_session_factory, session_scope, sqlite_url
from applypilot.llm.client import LLMClient
from applypilot.llm.fake import FakeLLM
from applypilot.profile.parser import load_latest_profile

ROOT = Path(__file__).resolve().parents[2]
runner = CliRunner()
RESUME = "Jane Doe\njane@example.com\nAcme - Engineer 2021\nBuilt things in Python.\n"
OUT: dict[str, Any] = {
    "contact": {"name": "Jane Doe", "email": "jane@example.com"},
    "experiences": [
        {
            "company": "Acme",
            "role": "Engineer",
            "start": "2021",
            "bullets": ["Built things in Python."],
        }
    ],
    "skills": [{"name": "Python", "used_in": ["Acme"]}],
}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    cfg = tmp_path / "config.yaml"
    cfg.write_text((ROOT / "config.example.yaml").read_text())
    resume = tmp_path / "data" / "inbox" / "resume.txt"
    resume.parent.mkdir(parents=True)
    resume.write_text(RESUME)
    tier = TierConfig(
        provider="fake", model="m", input_price_per_mtok=0, output_price_per_mtok=0,
        capabilities=Capabilities(structured_output=True),
    )  # fmt: skip
    llm = LLMClient(tiers={"parse": tier}, adapters={"parse": FakeLLM([json.dumps(OUT)])})
    monkeypatch.setattr(cli, "_build_llm", lambda loaded, recorder: llm)
    return {
        "cfg": cfg,
        "resume": resume,
        "draft": tmp_path / "data" / "inbox" / "profile_draft.json",
    }


def _db(cfg: Path):  # type: ignore[no-untyped-def]
    return make_session_factory(make_engine(sqlite_url(cfg.parent / "data" / "db.sqlite")))


def test_parse_writes_draft_and_prints_review_without_saving(env: dict[str, Path]) -> None:
    r = runner.invoke(
        cli.app, ["profile", "parse", str(env["resume"]), "--config", str(env["cfg"])]
    )
    assert r.exit_code == 0, r.output
    assert "Jane Doe" in r.output and "Built things in Python." in r.output
    assert "NOT saved" in r.output
    assert env["draft"].exists()
    with session_scope(_db(env["cfg"])) as s:
        assert load_latest_profile(s) is None


def test_save_without_yes_refuses(env: dict[str, Path]) -> None:
    runner.invoke(cli.app, ["profile", "parse", str(env["resume"]), "--config", str(env["cfg"])])
    r = runner.invoke(cli.app, ["profile", "save", "--config", str(env["cfg"])])
    assert r.exit_code == 2
    with session_scope(_db(env["cfg"])) as s:
        assert load_latest_profile(s) is None


def test_save_with_yes_stores_reviewed_draft(env: dict[str, Path]) -> None:
    runner.invoke(cli.app, ["profile", "parse", str(env["resume"]), "--config", str(env["cfg"])])
    r = runner.invoke(cli.app, ["profile", "save", "--yes", "--config", str(env["cfg"])])
    assert r.exit_code == 0, r.output
    with session_scope(_db(env["cfg"])) as s:
        p = load_latest_profile(s)
        assert p is not None and p.contact.name == "Jane Doe"


def test_show_prints_the_draft(env: dict[str, Path]) -> None:
    runner.invoke(cli.app, ["profile", "parse", str(env["resume"]), "--config", str(env["cfg"])])
    r = runner.invoke(cli.app, ["profile", "show", "--config", str(env["cfg"])])
    assert r.exit_code == 0 and "Acme" in r.output


def test_save_without_a_draft_fails_clearly(env: dict[str, Path]) -> None:
    r = runner.invoke(cli.app, ["profile", "save", "--yes", "--config", str(env["cfg"])])
    assert r.exit_code != 0
