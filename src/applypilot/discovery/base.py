"""Common types and HTTP helper for ATS adapters."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable, Iterable
from typing import Any, Literal, Protocol

import httpx
import structlog
from pydantic import BaseModel, ConfigDict, Field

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


class Http:
    """GET-only JSON client: timeout, size cap, bounded retries on 429 and 5xx."""

    def __init__(
        self,
        client: httpx.Client | None = None,
        retries: int = 2,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(30.0),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=True,
            max_redirects=3,
        )
        self._retries = retries
        self._sleep = sleep

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        last = ""
        for attempt in range(self._retries + 1):
            try:
                with self._client.stream("GET", url, params=params) as resp:
                    status = resp.status_code
                    if status == 404:
                        raise BoardNotFound(f"404 for {url}")
                    if status == 429 or status >= 500:
                        last = f"HTTP {status}"
                        wait = min(_retry_after(resp), 30.0)
                    elif status >= 400:
                        raise AdapterError(f"HTTP {status} for {url}")
                    else:
                        body = bytearray()
                        for chunk in resp.iter_bytes():
                            body += chunk
                            if len(body) > MAX_BYTES:  # stop reading, do not buffer the rest
                                raise AdapterError(f"response from {url} exceeds {MAX_BYTES} bytes")
                        try:
                            return json.loads(bytes(body))
                        except ValueError as exc:
                            raise AdapterError(f"invalid JSON from {url}") from exc
            except httpx.HTTPError as exc:
                last = f"{type(exc).__name__}: {exc}"
                wait = 1.0 * (attempt + 1)
            if attempt < self._retries:
                self._sleep(wait)
        raise AdapterError(f"giving up on {url}: {last}")


def _retry_after(resp: httpx.Response) -> float:
    try:
        return float(resp.headers.get("retry-after", "1"))
    except ValueError:
        return 1.0


def make_job_id(ats: str, board: str, job_id: str) -> str:
    return f"{ats}:{board.lower()}:{job_id}"
