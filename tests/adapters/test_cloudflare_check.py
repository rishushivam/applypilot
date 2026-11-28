"""`cloudflare-check` runs the app's real code paths against (here mocked) Cloudflare endpoints."""

from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
import yaml
from typer.testing import CliRunner

from applypilot.cli import app
from applypilot.cloudflare_check import format_checks, run_checks
from applypilot.core.config import load_config
from applypilot.llm.client import CompletionResult
from applypilot.llm.types import Usage

ROOT = Path(__file__).resolve().parents[2]
ACC = "/client/v4/accounts/ACC123"
CLEF = f"https://api.cloudflare.com{ACC}/ai/run/@cf/cloudflare/clef-flash"
CLAIRIC = f"https://api.cloudflare.com{ACC}/ai/run/@cf/cloudflare/clairic"
TOKEN = "cf-secret-token"  # noqa: S105


class StubLLM:
    """Stands in for the text model so these tests never reach the network."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    def complete_structured(
        self, tier: str, system: str, messages: Any, schema: Any, max_tokens: int, **_: Any
    ) -> Any:
        if self.error:
            raise self.error
        usage = Usage(input_tokens=30, output_tokens=6)
        return CompletionResult(
            parsed=schema(answer="pong"), usage=usage, cost_usd=0.0, model="stub"
        )


def stub(error: Exception | None = None) -> Any:
    return lambda _loaded: StubLLM(error)


def make_config(tmp_path: Path, account: str = "ACC123", extraction: bool = True) -> Path:
    raw = (ROOT / "config.cloudflare.example.yaml").read_text().replace("YOUR_ACCOUNT_ID", account)
    cfg = yaml.safe_load(raw)
    cfg["extraction"]["enabled"] = extraction
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return path


def loaded(tmp_path: Path, **kw: Any) -> Any:
    return load_config(make_config(tmp_path, **kw), environ={"CLOUDFLARE_API_TOKEN": TOKEN})


def envelope(result: Any) -> httpx.Response:
    return httpx.Response(200, json={"result": result, "success": True, "errors": []})


def mock_all(router: respx.MockRouter) -> None:
    router.post(CLEF).mock(
        return_value=envelope(
            {"model": "clef-flash", "usage": {"input_tokens": 80}, "answers": {
                "animal": {"type": "noul", "noul": 0.97, "confidence": 0.99},
                "topic": {"type": "choice", "choice": "pets", "confidence": 0.9, "probabilities": {"pets": 0.9, "finance": 0.1}},
                "money": {"type": "score", "score": 0.5, "confidence": 0.8, "probabilities": {"0": 0.1, "1": 0.8, "2": 0.1}},
            }}
        )
    )  # fmt: skip
    router.post(CLAIRIC).mock(
        return_value=envelope(
            {"model": "clairic", "usage": {"input_tokens": 120}, "answers": {
                "invoice_number": {"type": "text", "value": "INV-2291", "span": [8, 16], "confidence": 1.0, "p_null": 0.0},
                "total": {"type": "number", "value": 1000, "confidence": 0.9},
            }}
        )
    )  # fmt: skip


@respx.mock
def test_every_configured_piece_passes_and_the_token_never_appears(tmp_path: Path) -> None:
    mock_all(respx.mock)
    checks = run_checks(loaded(tmp_path), llm_factory=stub())
    text = format_checks(checks)
    assert [c.status for c in checks] == ["PASS"] * len(checks) and len(checks) == 5
    assert "decision model (clef-flash)" in text and "text model" in text and "extraction" in text
    assert (
        "plain JSON" in text and "answer='pong'" in text
    )  # the safe default mode, proven by the call
    assert TOKEN not in text


@respx.mock
def test_a_placeholder_account_id_fails_before_any_request(tmp_path: Path) -> None:
    router = respx.mock
    mock_all(router)
    checks = run_checks(loaded(tmp_path, account="YOUR_ACCOUNT_ID"), llm_factory=stub())
    assert any(c.status == "FAIL" and c.name == "account id" for c in checks)
    assert all(not r.called for r in router.routes)


def test_a_missing_token_is_named(tmp_path: Path) -> None:
    lc = load_config(make_config(tmp_path), environ={})
    checks = run_checks(lc, llm_factory=stub())
    assert checks[0].status == "FAIL" and "CLOUDFLARE_API_TOKEN" in checks[0].detail


@respx.mock
def test_server_errors_fail_cleanly_and_a_token_echoed_back_is_redacted(tmp_path: Path) -> None:
    err = {
        "result": None,
        "success": False,
        "errors": [{"code": 10000, "message": f"bad token {TOKEN}"}],
    }
    respx.post(CLEF).mock(return_value=httpx.Response(200, json=err))
    respx.post(CLAIRIC).mock(return_value=httpx.Response(500))
    boom = RuntimeError(f"401 bad token {TOKEN}")
    checks = run_checks(loaded(tmp_path), llm_factory=stub(boom))
    text = format_checks(checks)
    stages = [c.status for c in checks if c.name.startswith(("decision", "text", "extraction"))]
    assert stages == ["FAIL"] * 3
    assert "10000" in text and TOKEN not in text and "***" in text


def test_a_config_without_cloudflare_only_warns() -> None:
    lc = load_config(ROOT / "config.groq.example.yaml", environ={"GROQ_API_KEY": "g"})
    checks = run_checks(lc)
    assert len(checks) == 1 and checks[0].status == "WARN"


@respx.mock
def test_the_command_exits_nonzero_on_failure_and_zero_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import applypilot.cloudflare_check as cc

    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", TOKEN)
    cfg = str(make_config(tmp_path))
    args = ["cloudflare-check", "--config", cfg, "--data-dir", str(tmp_path)]
    monkeypatch.setattr(
        cc, "check_text", lambda loaded, factory: cc.Check("PASS", "text model", "stubbed")
    )
    mock_all(respx.mock)
    ok = CliRunner().invoke(app, args)
    assert ok.exit_code == 0 and "0 fail" in ok.output and "jev_tasks" in ok.output
    assert TOKEN not in ok.output
    respx.reset()
    respx.post(CLEF).mock(return_value=httpx.Response(403))
    respx.post(CLAIRIC).mock(return_value=httpx.Response(403))
    bad = CliRunner().invoke(app, args)
    assert bad.exit_code == 1 and "fail" in bad.output and TOKEN not in bad.output


def test_the_preset_ships_safe_defaults() -> None:
    lc = load_config(ROOT / "config.cloudflare.example.yaml", environ={"CLOUDFLARE_API_TOKEN": "t"})
    c = lc.config
    assert c.decision.jev_tasks == []  # nothing is approved before the check and the eval
    assert c.decision.jev.label == "Cloudflare Clef" and c.decision.jev.max_questions == 64
    assert c.extraction.enabled is False
    assert c.tiers.tailor.capabilities.structured_output is False
    assert "YOUR_ACCOUNT_ID" in c.decision.jev.path and "YOUR_ACCOUNT_ID" in (
        c.tiers.tailor.base_url or ""
    )
