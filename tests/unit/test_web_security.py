import ipaddress

import pytest

from applypilot.web.security import (
    LoginLimiter,
    SecurityError,
    Sessions,
    check_bind,
    csrf_ok,
    hash_password,
    host_allowed,
    new_secret,
    resolve_binds,
    verify_password,
)

SECRET = "s" * 40


def test_password_hash_verifies_and_never_contains_the_password() -> None:
    h = hash_password("correct horse battery")
    assert h.startswith("scrypt$") and "correct" not in h
    assert verify_password("correct horse battery", h)
    assert not verify_password("correct horse batterY", h)
    assert hash_password("correct horse battery") != h  # a fresh salt each time


@pytest.mark.parametrize(
    "bad",
    ["", "x", "scrypt$1$2", "md5$a$b$c$d$e", "scrypt$x$y$z$!!$??", "scrypt$16384$8$1$AAAA$AAAA"],
)
def test_a_malformed_or_foreign_hash_is_a_failed_login_not_an_error(bad: str) -> None:
    assert verify_password("anything at all", bad) is False


def test_a_short_password_is_refused() -> None:
    with pytest.raises(SecurityError, match="12"):
        hash_password("short")


def test_sessions_are_signed_expire_and_reject_tampering() -> None:
    now = [1000.0]
    s = Sessions(SECRET, hours=1, clock=lambda: now[0])
    cookie, sess = s.create()
    assert s.read(cookie) == sess and csrf_ok(sess, sess.csrf)
    assert not csrf_ok(sess, None) and not csrf_ok(sess, "") and not csrf_ok(sess, "nope")
    payload, sig = cookie.split(".")
    assert s.read(f"{payload}x.{sig}") is None and s.read(f"{payload}.{sig}x") is None
    assert (
        s.read(None) is None
        and s.read("") is None
        and s.read("a.b.c") is None
        and s.read("junk") is None
    )
    assert Sessions("t" * 40, 1).read(cookie) is None  # another secret cannot read it
    now[0] += 3601
    assert s.read(cookie) is None  # expired


def test_a_weak_session_secret_is_refused() -> None:
    with pytest.raises(SecurityError, match="32"):
        Sessions("short")
    assert len(new_secret()) >= 40


def test_the_login_limiter_blocks_after_the_limit_and_recovers_after_the_window() -> None:
    now = [0.0]
    lim = LoginLimiter(max_failures=3, window_s=100, clock=lambda: now[0])
    for _ in range(3):
        assert not lim.blocked("a")
        lim.fail("a")
    assert lim.blocked("a") and not lim.blocked("b")
    now[0] = 101
    assert not lim.blocked("a")
    lim.fail("a")
    lim.success("a")
    assert not lim.blocked("a")


def test_many_clients_together_trip_the_global_limit() -> None:
    lim = LoginLimiter(max_failures=2, window_s=100, clock=lambda: 0.0)
    for i in range(8):
        lim.fail(f"client{i}")
    assert lim.blocked("a-new-client")


@pytest.mark.parametrize(
    ("host", "ok"),
    [
        ("127.0.0.1:8787", True),
        ("localhost", True),
        ("LOCALHOST:1", True),
        ("[::1]:8787", True),
        ("mac.tail1234.ts.net", True),
        ("evil.example", False),
        ("127.0.0.1.evil.example", False),
        ("", False),
        (None, False),
        ("10.0.0.5:8787", False),
    ],
)
def test_only_expected_host_names_are_accepted(host: str | None, ok: bool) -> None:
    assert host_allowed(host, ["127.0.0.1", "localhost", "::1", "mac.tail1234.ts.net"]) is ok


@pytest.mark.parametrize(
    "addr", ["127.0.0.1", "::1", "100.64.0.1", "100.101.102.103", "100.127.255.254"]
)
def test_loopback_and_tailscale_addresses_are_allowed(addr: str) -> None:
    assert check_bind(addr) == str(ipaddress.ip_address(addr))


@pytest.mark.parametrize(
    "addr",
    [
        "0.0.0.0",
        "::",
        "192.168.1.5",
        "10.0.0.2",
        "172.16.0.9",
        "8.8.8.8",
        "100.128.0.1",
        "169.254.1.1",
        "example.com",
        "",
    ],
)
def test_every_other_bind_address_is_refused(addr: str) -> None:
    with pytest.raises(SecurityError):
        check_bind(addr)


def test_resolve_binds_expands_tailscale_and_refuses_a_bad_list() -> None:
    assert resolve_binds(["127.0.0.1", "tailscale"], lambda: "100.90.80.70") == [
        "127.0.0.1",
        "100.90.80.70",
    ]
    assert resolve_binds(["127.0.0.1", "tailscale"], lambda: None) == [
        "127.0.0.1"
    ]  # not running: loopback only
    assert resolve_binds([], lambda: None) == ["127.0.0.1"]
    assert resolve_binds(["127.0.0.1", "127.0.0.1"], lambda: None) == ["127.0.0.1"]
    with pytest.raises(SecurityError):
        resolve_binds(["127.0.0.1", "0.0.0.0"], lambda: None)
    with pytest.raises(SecurityError):
        resolve_binds(
            ["tailscale"], lambda: "192.168.0.7"
        )  # whatever the helper says, it is checked
