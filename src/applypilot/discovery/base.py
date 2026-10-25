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


class AtsAdapter(Protocol):
    ats: str

    def matches(self, url: str) -> bool: ...
    def parse_url(self, url: str) -> JobRef: ...
    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]: ...
    def get_job(self, ref: JobRef) -> JobPosting: ...
    def get_form_schema(self, ref: JobRef) -> FormSchema: ...


ATS_API_HOSTS = frozenset(
    {"boards-api.greenhouse.io", "api.lever.co", "api.eu.lever.co", "api.ashbyhq.com"}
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


class Http:
    """GET-only JSON client: https only, pinned hosts, no private IPs, byte cap, bounded retries.

    allowed_hosts: hosts this client may contact, including after redirects. The ATS adapters use
    the fixed ATS API hosts; None (link intake, Phase 3) allows any host that resolves to a public
    address. Redirects are followed by hand, at most MAX_REDIRECTS, and every hop is re-checked.
    """

    def __init__(
        self,
        client: httpx.Client | None = None,
        retries: int = 2,
        sleep: Callable[[float], None] = time.sleep,
        allowed_hosts: frozenset[str] | None = ATS_API_HOSTS,
        resolver: Resolver = _system_resolver,
    ) -> None:
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(30.0),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=False,
        )
        self._retries = retries
        self._sleep = sleep
        self._allowed = allowed_hosts
        self._resolver = resolver

    def check_url(self, url: str) -> None:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or not host:
            raise AdapterError(f"blocked: only https URLs are allowed ({url})")
        if self._allowed is not None and host not in self._allowed:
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

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        last = ""
        for attempt in range(self._retries + 1):
            wait = 1.0 * (attempt + 1)
            try:
                return self._fetch(url, params)
            except _Retry as r:
                last, wait = r.reason, r.wait
            except httpx.HTTPError as exc:
                last = f"{type(exc).__name__}: {exc}"
            if attempt < self._retries:
                self._sleep(wait)
        raise AdapterError(f"giving up on {url}: {last}")

    def _fetch(self, url: str, params: dict[str, Any] | None) -> Any:
        current, query = url, params
        for _hop in range(MAX_REDIRECTS + 1):
            self.check_url(current)
            with self._client.stream("GET", current, params=query) as resp:
                status = resp.status_code
                if status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        raise AdapterError(f"redirect without Location from {current}")
                    current, query = urljoin(current, location), None
                    continue
                if status == 404:
                    raise BoardNotFound(f"404 for {url}")
                if status == 429 or status >= 500:
                    raise _Retry(f"HTTP {status}", min(_retry_after(resp), 30.0))
                if status >= 400:
                    raise AdapterError(f"HTTP {status} for {url}")
                body = bytearray()
                for chunk in resp.iter_bytes():
                    body += chunk
                    if len(body) > MAX_BYTES:  # stop reading, do not buffer the rest
                        raise AdapterError(f"response from {url} exceeds {MAX_BYTES} bytes")
                try:
                    return json.loads(bytes(body))
                except ValueError as exc:
                    raise AdapterError(f"invalid JSON from {url}") from exc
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
