"""Common types and HTTP helper for ATS adapters."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import socket
import time
from collections.abc import Callable, Iterable
from typing import Any, Literal, Protocol
from urllib.parse import urljoin, urlsplit

import httpx
import structlog
from pydantic import BaseModel, ConfigDict, Field, field_validator

from applypilot.discovery.htmltext import clean_text

MAX_BYTES = 25_000_000
USER_AGENT = "applypilot/0.1 (personal job search; public job-board APIs)"


_BOARD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


class AdapterError(RuntimeError):
    pass


def validate_board(board: str) -> str:
    """Board names are config input that ends up in a URL path: allow only plain names."""
    if not _BOARD.match(board):
        raise AdapterError(f"invalid board name {board!r}")
    return board


def parse_items[T](items: Iterable[Any], build: Callable[[Any], T | None], where: str) -> list[T]:
    """Build postings one by one; a malformed item is skipped (and logged), never fatal."""
    out: list[T] = []
    skipped = 0
    for item in items:
        try:
            built = build(item)
        except (KeyError, TypeError, AttributeError, ValueError):
            skipped += 1
            continue
        if built is not None:
            out.append(built)
    if skipped:
        structlog.get_logger().warning("adapter.items_skipped", where=where, skipped=skipped)
    return out


class BoardNotFound(AdapterError):
    pass


class UnsupportedUrl(AdapterError):
    pass


class JobRef(BaseModel):
    model_config = ConfigDict(frozen=True)
    ats: str
    board: str
    job_id: str
    region: Literal["global", "eu"] = "global"


class JobPosting(BaseModel):
    id: str  # ats:board:job_id, stable across fetches
    ats: str
    board: str
    job_id: str
    company: str
    title: str
    location: str = ""
    remote: bool | None = None
    url: str = ""
    apply_url: str = ""
    description: str = ""
    posted_at: str | None = None
    departments: list[str] = []
    salary_min: int | None = None  # annual, in salary_currency; only when listed as yearly pay
    salary_max: int | None = None
    salary_currency: str | None = None

    @field_validator("title", "company", "location", mode="after")
    @classmethod
    def _no_hidden_characters(cls, v: str) -> str:
        """Short fields come from outside too: drop zero-width, bidi and TAG characters."""
        return clean_text(v).replace("\n", " ")

    @property
    def content_hash(self) -> str:
        norm = "\n".join(
            re.sub(r"\s+", " ", x).strip().lower()
            for x in (self.company, self.title, self.location, self.description)
        )
        return hashlib.sha256(norm.encode()).hexdigest()


FieldType = Literal[
    "text", "textarea", "file", "single_select", "multi_select", "hidden", "boolean", "unknown"
]


class FormOption(BaseModel):
    label: str
    value: str


class FormField(BaseModel):
    name: str
    label: str
    type: FieldType
    required: bool = False
    options: list[FormOption] = []
    section: Literal["application", "location", "compliance"] = "application"
    sensitive: bool = False  # demographic / legal self-identification: only FixedAnswers may fill


class FormSchema(BaseModel):
    ats: str
    board: str
    job_id: str
    readable: bool  # False when the ATS does not expose its questions publicly
    fields: list[FormField] = Field(default_factory=list)
    note: str = ""
    source: Literal["api", "browser"] = "api"  # browser: read from the live page (Lever, Ashby)


class AtsAdapter(Protocol):
    ats: str

    def matches(self, url: str) -> bool: ...
    def parse_url(self, url: str) -> JobRef: ...
    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]: ...
    def get_job(self, ref: JobRef) -> JobPosting: ...
    def get_form_schema(self, ref: JobRef) -> FormSchema: ...


ATS_API_HOSTS = frozenset(
    {
        "boards-api.greenhouse.io",
        "api.lever.co",
        "api.eu.lever.co",
        "api.ashbyhq.com",
        "api.smartrecruiters.com",
        "apply.workable.com",
        "www.careers-page.com",
        "api.rippling.com",
        "jobs.jobvite.com",
    }
)
# platforms that give each company its own subdomain: `{company}.recruitee.com`. A host matches only
# when it ENDS with one of these (they start with a dot), so `evilrecruitee.com` and
# `x.recruitee.com.evil.net` never do. The company part is a validated board name, never free text.
ATS_HOST_SUFFIXES = (
    ".recruitee.com",
    ".breezy.hr",
    ".pinpointhq.com",
    ".bamboohr.com",
    ".teamtailor.com",
    ".freshteam.com",
    ".myworkdayjobs.com",
    ".oraclecloud.com",
    ".zohorecruit.com",
    ".zohorecruit.in",
    ".zohorecruit.eu",
    ".hire.trakstar.com",
)
MAX_REDIRECTS = 3
Resolver = Callable[[str], list[str]]


def _system_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


def is_public_address(ip: str) -> bool:
    """False for private, loopback, link-local, CGNAT, reserved and multicast addresses."""
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


PAGE_MAX_BYTES = 3_000_000
PAGE_TIMEOUT_S = 20.0  # per network operation
PAGE_TOTAL_S = 40.0  # for the whole fetch, redirects included: a slow trickle cannot hold it open
JSON_TOTAL_S = 120.0


class FetchedPage(BaseModel):
    """A fetched web page: the URL after redirects, the status and the decoded body."""

    url: str
    status: int
    content_type: str = ""
    text: str


class PinnedTransport(httpx.BaseTransport):
    """Resolve the host, require every answer to be public, and connect to THAT address.

    The request goes to the IP we just verified (with the original Host header and TLS server name),
    so a DNS answer that changes between "check" and "connect" cannot send it to a private address.
    Used for link intake, where the host is arbitrary."""

    def __init__(
        self, inner: httpx.BaseTransport | None = None, resolver: Resolver = _system_resolver
    ) -> None:
        self._inner = inner or httpx.HTTPTransport()
        self._resolver = resolver

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        try:
            ipaddress.ip_address(host)
            addrs = [host]
        except ValueError:
            try:
                addrs = self._resolver(host)
            except OSError as exc:
                raise httpx.ConnectError(f"cannot resolve {host}: {exc}") from exc
        if not addrs or not all(is_public_address(a) for a in addrs):
            raise httpx.ConnectError(f"blocked: {host} resolves to a non-public address")
        port = f":{request.url.port}" if request.url.port else ""
        request.headers["Host"] = f"{host}{port}"
        request.extensions = {**request.extensions, "sni_hostname": host}
        request.url = request.url.copy_with(host=addrs[0])
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()


class Http:
    """GET-only client: https only, pinned hosts, no private IPs, byte cap, bounded retries.

    allowed_hosts: hosts this client may contact, including after redirects. The ATS adapters use
    the fixed ATS API hosts; None (link intake) allows any host that resolves to a public address.
    Redirects are followed by hand, at most MAX_REDIRECTS, and every hop is re-checked.
    allow_http: also accept plain http (link intake only; every address check still applies).
    """

    def __init__(
        self,
        client: httpx.Client | None = None,
        retries: int = 2,
        sleep: Callable[[float], None] = time.sleep,
        allowed_hosts: frozenset[str] | None = ATS_API_HOSTS,
        resolver: Resolver = _system_resolver,
        allowed_suffixes: tuple[str, ...] = ATS_HOST_SUFFIXES,
        allow_http: bool = False,
        trust_env: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(30.0),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=False,
            trust_env=trust_env,  # False for link intake: a proxy would resolve names unchecked
            # any-host mode (link intake): connect to the address that was checked, not a new lookup
            transport=PinnedTransport(resolver=resolver) if allowed_hosts is None else None,
        )
        self._clock = clock
        self._retries = retries
        self._sleep = sleep
        self._allowed = allowed_hosts
        self._suffixes = allowed_suffixes
        self._resolver = resolver
        self._allow_http = allow_http

    def check_url(self, url: str) -> None:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        schemes = ("https", "http") if self._allow_http else ("https",)
        if parts.scheme not in schemes or not host:
            raise AdapterError(f"blocked: only {'/'.join(schemes)} URLs are allowed ({url})")
        if (
            self._allowed is not None
            and host not in self._allowed
            and not host.endswith(self._suffixes)
        ):
            raise AdapterError(f"blocked: host {host} is not an allowed host")
        try:
            ipaddress.ip_address(host)
            addresses = [host]  # an IP literal is checked as is
        except ValueError:
            try:
                addresses = self._resolver(host)
            except OSError as exc:
                raise AdapterError(f"cannot resolve {host}: {exc}") from exc
        if not addresses or not all(is_public_address(a) for a in addresses):
            raise AdapterError(f"blocked: {host} resolves to a non-public address")

    def _retrying(self, url: str, call: Callable[[], Any]) -> Any:
        last = ""
        for attempt in range(self._retries + 1):
            wait = 1.0 * (attempt + 1)
            try:
                return call()
            except _Retry as r:
                last, wait = r.reason, r.wait
            except httpx.HTTPError as exc:
                last = f"{type(exc).__name__}: {exc}"
            if attempt < self._retries:
                self._sleep(wait)
        raise AdapterError(f"giving up on {url}: {last}")

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        return self._retrying(url, lambda: self._fetch(url, params))

    def post_json(
        self, url: str, body: dict[str, Any], params: dict[str, Any] | None = None
    ) -> Any:
        """POST a JSON body and read JSON back. For the few job boards whose public job list is a
        search endpoint (Workday, Workable). Same host, address, size and retry rules as get_json;
        a redirect is an error here, because a POST is never silently replayed elsewhere."""
        return self._retrying(url, lambda: self._fetch(url, params, method="POST", body=body))

    def get_text(self, url: str, accept: str = "application/xml,text/xml,*/*;q=0.5") -> str:
        """GET a feed or page as text (RSS, XML, HTML). Errors raise, like get_json."""

        def call() -> str:
            _f, _s, _c, body = self._get_body(url, None, MAX_BYTES, accept=accept)
            return body.decode("utf-8", errors="replace")

        return str(self._retrying(url, call))

    def get_page(self, url: str, max_bytes: int = PAGE_MAX_BYTES) -> FetchedPage:
        """GET a web page for link intake. Same address checks, redirect cap and retries as the
        JSON calls, a smaller byte cap and a shorter timeout. 4xx/5xx statuses other than rate
        limits are returned, not raised, so the caller can report a block or a closed posting."""
        last = ""
        limited: FetchedPage | None = None  # the last rate-limit or server-error page
        for attempt in range(self._retries + 1):
            wait = 1.0 * (attempt + 1)
            try:
                final, status, ctype, body = self._get_body(
                    url,
                    None,
                    max_bytes,
                    raise_for_status=False,
                    timeout=PAGE_TIMEOUT_S,
                    accept="text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
                    total_s=PAGE_TOTAL_S,
                )
                got = FetchedPage(
                    url=final,
                    status=status,
                    content_type=ctype,
                    text=body.decode("utf-8", errors="replace"),
                )
                if status == 429 or status >= 500:
                    limited = got
                    raise _Retry(f"HTTP {status}", 2.0)
                return got
            except _Retry as r:
                last, wait = r.reason, r.wait
            except httpx.HTTPError as exc:
                last = f"{type(exc).__name__}: {exc}"
            if attempt < self._retries:
                self._sleep(wait)
        if limited is not None:  # still limited after the retries: the caller reports it as a block
            return limited
        raise AdapterError(f"giving up on {url}: {last}")

    def _fetch(
        self,
        url: str,
        params: dict[str, Any] | None,
        method: str = "GET",
        body: dict[str, Any] | None = None,
    ) -> Any:
        _final, _status, _ctype, raw = self._get_body(
            url, params, MAX_BYTES, method=method, json_body=body
        )
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise AdapterError(f"invalid JSON from {url}") from exc

    def _get_body(
        self,
        url: str,
        params: dict[str, Any] | None,
        max_bytes: int,
        raise_for_status: bool = True,
        timeout: float | None = None,
        accept: str | None = None,
        total_s: float = JSON_TOTAL_S,
        method: str = "GET",
        json_body: dict[str, Any] | None = None,
    ) -> tuple[str, int, str, bytes]:
        current, query = url, params
        deadline = self._clock() + total_s
        for _hop in range(MAX_REDIRECTS + 1):
            self.check_url(current)
            extra: dict[str, Any] = {"timeout": timeout} if timeout is not None else {}
            if accept:
                extra["headers"] = {"Accept": accept}
            with self._client.stream(
                method, current, params=query, json=json_body, **extra
            ) as resp:
                status = resp.status_code
                if status in (301, 302, 303, 307, 308):
                    if method != "GET":
                        raise AdapterError(f"redirect on a {method} to {current}: not followed")
                    location = resp.headers.get("location")
                    if not location:
                        raise AdapterError(f"redirect without Location from {current}")
                    current, query = urljoin(current, location), None
                    continue
                if raise_for_status:
                    if status == 404:
                        raise BoardNotFound(f"404 for {url}")
                    if status == 429 or status >= 500:
                        raise _Retry(f"HTTP {status}", min(_retry_after(resp), 30.0))
                    if status >= 400:
                        raise AdapterError(f"HTTP {status} for {url}")
                body = bytearray()
                for chunk in resp.iter_bytes():
                    body += chunk
                    if len(body) > max_bytes:  # stop reading, do not buffer the rest
                        raise AdapterError(f"response from {url} exceeds {max_bytes} bytes")
                    if self._clock() > deadline:
                        raise AdapterError(f"response from {url} took longer than {total_s:.0f}s")
                return current, status, resp.headers.get("content-type", ""), bytes(body)
        raise AdapterError(f"too many redirects from {url}")


class _Retry(Exception):
    def __init__(self, reason: str, wait: float) -> None:
        super().__init__(reason)
        self.reason = reason
        self.wait = wait


def _retry_after(resp: httpx.Response) -> float:
    try:
        return float(resp.headers.get("retry-after", "1"))
    except ValueError:
        return 1.0


def make_job_id(ats: str, board: str, job_id: str) -> str:
    return f"{ats}:{board.lower()}:{job_id}"
