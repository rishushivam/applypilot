import asyncio
from typing import Any

import structlog
from test_apply_cli import JID, env, package_hash_of, run  # noqa: F401

from applypilot.apply import safety, service
from applypilot.core.db import session_scope
from applypilot.core.models import Application, Job
from applypilot.telegram_bot import (
    HELP,
    build_application,
    build_review_message,
    buttons,
    chat_allowed,
    handle_callback,
    handle_command,
)

ALLOWED = "424242"


def prepared(env: dict[str, Any]) -> None:
    run(env, "apply", "https://boards.greenhouse.io/acme/jobs/555", "--no-essays")


def msg(env: dict[str, Any]) -> Any:
    with session_scope(env["factory"]) as s:
        return build_review_message(s, JID, env["root"] / "data")


def test_only_the_configured_chat_id_is_allowed() -> None:
    assert chat_allowed(424242, ALLOWED) and chat_allowed("424242", " 424242 ")
    for bad in (424243, "42424", "424242 ", "", None, -424242, "4242420"):
        assert not chat_allowed(bad, ALLOWED if bad != "424242 " else "x"), bad
    assert not chat_allowed(1, "") and not chat_allowed("", "")  # nothing configured: nobody


def test_the_review_message_lists_red_and_yellow_fields_the_hash_and_a_photo(
    env: dict[str, Any],
) -> None:
    prepared(env)
    m = msg(env)
    assert (
        m.hash12 == package_hash_of(env)[:12]
        and "NEEDS YOUR INPUT" in m.text
        and "Country of residence" in m.text
    )
    assert m.photo is not None and m.photo.name == "filled.png" and not m.approvable
    assert buttons(m) == [
        ("Skip", f"s:{m.application_id}")
    ]  # no Approve while a required field is red
    assert len(m.text) <= 3800 and "boards.greenhouse.io" in m.text


def test_approve_is_offered_when_nothing_is_red_and_it_approves_the_exact_hash(
    env: dict[str, Any],
) -> None:
    prepared(env)
    run(env, "review", JID, "--set", "q_country=India")
    m = msg(env)
    assert m.approvable and buttons(m)[0] == ("Approve", f"a:{m.application_id}:{m.hash12}")
    reply = handle_callback(env["factory"], env["root"] / "data", buttons(m)[0][1])
    assert reply.startswith("Approved") and m.hash12 in reply
    with session_scope(env["factory"]) as s:
        assert s.get(Job, JID).state == "approved"  # type: ignore[union-attr]
    assert (env["root"] / "data" / "labels" / "decisions.csv").exists()


def test_an_old_message_cannot_approve_a_changed_package(env: dict[str, Any]) -> None:
    prepared(env)
    run(env, "review", JID, "--set", "q_country=India")
    old = msg(env)
    run(env, "review", JID, "--set", "q_country=Germany")  # the package changed after the message
    reply = handle_callback(
        env["factory"], env["root"] / "data", f"a:{old.application_id}:{old.hash12}"
    )
    assert reply.startswith("Not done") and "hash" in reply
    with session_scope(env["factory"]) as s:
        assert s.get(Job, JID).state == "awaiting_review"  # type: ignore[union-attr]


def test_a_refused_approval_explains_and_never_raises(env: dict[str, Any]) -> None:
    prepared(env)
    m = msg(env)
    r = handle_callback(env["factory"], env["root"] / "data", f"a:{m.application_id}:{m.hash12}")
    assert r.startswith("Not done") and "required fields" in r
    for junk in ("", "a", "a:x:y", "z:1:2", "a:99999:abcdef123456", "s:abc", "a:1", "a:1:2:3"):
        assert isinstance(handle_callback(env["factory"], env["root"] / "data", junk), str)


def test_skip_works_once_and_a_second_press_is_explained(env: dict[str, Any]) -> None:
    prepared(env)
    m = msg(env)
    data = f"s:{m.application_id}"
    assert handle_callback(env["factory"], env["root"] / "data", data) == "Skipped."
    assert handle_callback(env["factory"], env["root"] / "data", data).startswith("Not done")
    with session_scope(env["factory"]) as s:
        assert s.get(Job, JID).state == "skipped"  # type: ignore[union-attr]


def test_a_button_from_an_older_package_is_reported_as_out_of_date(env: dict[str, Any]) -> None:
    prepared(env)
    m = msg(env)
    with session_scope(env["factory"]) as s:  # a newer package exists for the same job
        prev = service.latest_application(s, JID)
        assert prev is not None
        s.add(Application(job_id=JID, answers_json=prev.answers_json, package_hash="x"))
    r = handle_callback(env["factory"], env["root"] / "data", f"s:{m.application_id}")
    assert "out of date" in r
    with session_scope(env["factory"]) as s:
        assert s.get(Job, JID).state == "awaiting_review"  # type: ignore[union-attr]


def test_commands(env: dict[str, Any]) -> None:
    prepared(env)
    d = env["root"] / "data"
    assert handle_command(env["factory"], d, "/start") == (HELP, [])
    reply, ids = handle_command(env["factory"], d, "/pending")
    assert "1 waiting" in reply and ids == [JID]
    assert "1 waiting for review" in handle_command(env["factory"], d, "/status@my_bot")[0]
    assert "Paused" in handle_command(env["factory"], d, "/pause")[0] and safety.pause_reason(d)
    assert "PAUSED" in handle_command(env["factory"], d, "/status")[0]
    assert handle_command(env["factory"], d, "/resume")[
        0
    ] == "Resumed." and not safety.pause_reason(d)
    assert handle_command(env["factory"], d, "/resume")[0] == "It was not paused."
    assert "do not know" in handle_command(env["factory"], d, "/format")[0]
    assert "do not know" in handle_command(env["factory"], d, "")[0]


def test_the_bot_application_is_built_with_handlers_and_answers_only_the_allowed_chat(
    env: dict[str, Any],
) -> None:
    sent: list[Any] = []

    class Chat:
        def __init__(self, i: int) -> None:
            self.id = i

    class Msg:
        text = "/status"

    class Update:
        def __init__(self, chat_id: int) -> None:
            self.effective_chat = Chat(chat_id)
            self.message = Msg()
            self.callback_query = None

    class Bot:
        async def send_message(self, chat: int, text: str) -> None:
            sent.append((chat, text))

    class Ctx:
        bot = Bot()

    async def send_package(bot: Any, job_id: str) -> None:
        sent.append(("pkg", job_id))

    app = build_application(
        "123456:fake-token-for-tests", ALLOWED, env["factory"], env["root"] / "data", send_package
    )
    handlers = app.handlers[0]
    assert len(handlers) == 2
    on_message = handlers[0].callback
    with structlog.testing.capture_logs() as logs:
        asyncio.run(on_message(Update(999), Ctx()))  # a stranger
        asyncio.run(on_message(Update(int(ALLOWED)), Ctx()))  # you
    assert [c for c, _ in sent] == [int(ALLOWED)]  # one reply, to you only
    rejects = [e for e in logs if e["event"] == "telegram.reject"]
    assert len(rejects) == 1 and "999" not in str(rejects[0]) and len(rejects[0]["chat"]) == 8


# ---- the runtime: what is sent to your chat ---------------------------------------------------------


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []

    async def send_message(self, chat: int, text: str, reply_markup: Any = None) -> None:
        self.sent.append(("text", (chat, text, reply_markup)))

    async def send_photo(self, chat: int, photo: Any, caption: str = "") -> None:
        self.sent.append(("photo", (chat, photo.read(4), caption)))


def runtime(env: dict[str, Any]) -> Any:
    from types import SimpleNamespace

    from applypilot.telegram_bot import TelegramRuntime

    rt = TelegramRuntime("123:fake", ALLOWED, env["factory"], env["root"] / "data")
    rt._app = SimpleNamespace(bot=FakeBot())
    return rt


def test_a_package_goes_to_your_chat_as_a_photo_and_a_message_with_buttons(
    env: dict[str, Any],
) -> None:
    prepared(env)
    run(env, "review", JID, "--set", "q_country=India")
    rt = runtime(env)
    asyncio.run(rt.send_review(JID))
    kinds = [k for k, _ in rt._app.bot.sent]
    assert kinds == ["photo", "text"]
    chat, photo_head, caption = rt._app.bot.sent[0][1]
    assert chat == int(ALLOWED) and photo_head == b"png" and "Acme" in caption
    markup = rt._app.bot.sent[1][1][2]
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert labels == ["Approve", "Skip"]
    data = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert data[0].startswith("a:") and len(data[0].encode()) <= 64 and len(data[1].encode()) <= 64


def test_nothing_is_sent_for_an_unknown_job_or_before_the_bot_is_running(
    env: dict[str, Any],
) -> None:
    from applypilot.telegram_bot import TelegramRuntime

    rt = runtime(env)
    asyncio.run(rt.send_review("no-such-job"))
    assert rt._app.bot.sent == []
    idle = TelegramRuntime("123:fake", ALLOWED, env["factory"], env["root"] / "data")
    asyncio.run(idle.send_text("hello"))  # not started: a no-op, not a crash
    asyncio.run(idle.send_review(JID))
    asyncio.run(rt.send_text("ALERT: something"))
    assert rt._app.bot.sent[-1][1][:2] == (int(ALLOWED), "ALERT: something")


def test_a_button_press_from_a_stranger_is_ignored_and_from_you_is_answered(
    env: dict[str, Any],
) -> None:
    prepared(env)
    m = msg(env)
    answered: list[str] = []

    class Q:
        def __init__(self, data: str) -> None:
            self.data = data

        async def answer(self, text: str) -> None:
            answered.append(text)

    class Chat:
        def __init__(self, i: int) -> None:
            self.id = i

    class Update:
        def __init__(self, chat: int, data: str) -> None:
            self.effective_chat = Chat(chat)
            self.callback_query = Q(data)
            self.message = None

    sent: list[Any] = []

    class Bot:
        async def send_message(self, chat: int, text: str) -> None:
            sent.append((chat, text))

    class Ctx:
        bot = Bot()

    async def pkg(bot: Any, job_id: str) -> None: ...

    app = build_application(
        "123456:fake-token-for-tests", ALLOWED, env["factory"], env["root"] / "data", pkg
    )
    on_button = app.handlers[0][1].callback
    asyncio.run(on_button(Update(999, f"s:{m.application_id}"), Ctx()))  # a stranger presses Skip
    with session_scope(env["factory"]) as s:
        assert s.get(Job, JID).state == "awaiting_review"  # type: ignore[union-attr]
    assert answered == [] and sent == []
    asyncio.run(on_button(Update(int(ALLOWED), f"s:{m.application_id}"), Ctx()))
    with session_scope(env["factory"]) as s:
        assert s.get(Job, JID).state == "skipped"  # type: ignore[union-attr]
    assert answered == ["Skipped."] and sent == [(int(ALLOWED), "Skipped.")]


def test_the_message_points_to_localhost_on_the_mac_not_to_an_address_a_phone_cannot_reach(
    env: dict[str, Any],
) -> None:
    prepared(env)
    with session_scope(env["factory"]) as s:
        m = build_review_message(s, JID, env["root"] / "data", web_port=9191)
    assert m is not None
    assert f"To edit: open http://localhost:9191/review/{JID} on the Mac." in m.text
    assert "Open the web app" not in m.text
    urls = [w for w in m.text.split() if w.startswith("http")]
    assert all(
        u.startswith(("http://localhost:9191/", "https://boards.greenhouse.io/")) for u in urls
    )
    assert "100." not in m.text and "ts.net" not in m.text  # no Tailscale address anywhere


def test_telegram_approve_never_submits_and_a_stale_message_cannot_approve(
    env: dict[str, Any],
) -> None:
    from sqlalchemy import select

    from applypilot.core.models import Event, Task

    prepared(env)
    run(env, "review", JID, "--set", "q_country=India")
    m = msg(env)
    run(
        env, "review", JID, "--set", "q_country=Germany"
    )  # the package changes after the message was sent
    stale = handle_callback(
        env["factory"], env["root"] / "data", f"a:{m.application_id}:{m.hash12}"
    )
    assert stale.startswith("Not done")
    fresh = msg(env)
    ok = handle_callback(
        env["factory"], env["root"] / "data", f"a:{fresh.application_id}:{fresh.hash12}"
    )
    assert ok.startswith("Approved") and "web app" in ok
    with session_scope(env["factory"]) as s:
        assert s.get(Job, JID).state == "approved"  # type: ignore[union-attr]
        assert s.scalars(select(Task)).first() is None  # no task was queued
        assert not [
            e
            for e in s.scalars(select(Event))
            if e.to_state in ("submitting", "submitted", "submitted_unconfirmed")
        ]
    assert env["driver"].events.count("click") == 0
