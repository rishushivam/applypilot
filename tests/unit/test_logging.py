import io
import json

import structlog

from applypilot.core.logging import configure_logging, make_redactor


def _lines(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(x) for x in stream.getvalue().splitlines() if x]


def test_json_lines_with_level_and_timestamp() -> None:
    s = io.StringIO()
    configure_logging(stream=s)
    structlog.get_logger().info("hello", job_id="j1")
    (rec,) = _lines(s)
    assert rec["event"] == "hello" and rec["level"] == "info" and "timestamp" in rec


def test_known_secret_values_redacted_everywhere() -> None:
    s = io.StringIO()
    configure_logging(secret_values=["hunter2-secret-value"], stream=s)
    structlog.get_logger().info(
        "x", detail="token=hunter2-secret-value!", nested={"a": ["hunter2-secret-value"]}
    )
    assert "hunter2-secret-value" not in s.getvalue()


def test_key_shaped_strings_redacted() -> None:
    s = io.StringIO()
    configure_logging(stream=s)
    structlog.get_logger().info(
        "x",
        a="sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789",
        b="123456789:AAH_abcdefghijklmnopqrstuvwxyz0123456",
        c="Authorization: Bearer abcdefghijklmnop1234567890",
    )
    out = s.getvalue()
    for frag in ("sk-ant-api03", "AAH_abc", "abcdefghijklmnop1234567890"):
        assert frag not in out


def test_profile_text_fields_dropped() -> None:
    s = io.StringIO()
    configure_logging(stream=s)
    structlog.get_logger().info("x", profile={"name": "Jane"}, resume_text="my whole resume", ok=1)
    (rec,) = _lines(s)
    assert rec["profile"] == "[REDACTED]" and rec["resume_text"] == "[REDACTED]" and rec["ok"] == 1


def test_long_strings_truncated() -> None:
    redact = make_redactor([])
    out = redact(None, "info", {"event": "e", "blob": "x" * 5000})
    assert len(str(out["blob"])) < 2100
    assert "truncated" in str(out["blob"])


def test_empty_secret_values_ignored() -> None:
    redact = make_redactor(["", "abc"])
    assert redact(None, "info", {"event": "plain text"})["event"] == "plain text"
