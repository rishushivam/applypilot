"""Common types and HTTP helper for ATS adapters."""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field

MAX_BYTES = 25_000_000
USER_AGENT = "applypilot/0.1 (personal job search; public job-board APIs)"


class AdapterError(RuntimeError):
    pass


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
                resp = self._client.get(url, params=params)
            except httpx.HTTPError as exc:
                last = f"{type(exc).__name__}: {exc}"
            else:
                if resp.status_code == 404:
                    raise BoardNotFound(f"404 for {url}")
                if resp.status_code == 429 or resp.status_code >= 500:
                    last = f"HTTP {resp.status_code}"
                    if attempt < self._retries:
                        self._sleep(min(_retry_after(resp), 30.0))
                        continue
                elif resp.status_code >= 400:
                    raise AdapterError(f"HTTP {resp.status_code} for {url}")
                else:
                    if len(resp.content) > MAX_BYTES:
                        raise AdapterError(f"response from {url} exceeds {MAX_BYTES} bytes")
                    try:
                        return resp.json()
                    except ValueError as exc:
                        raise AdapterError(f"invalid JSON from {url}") from exc
            if attempt < self._retries:
                self._sleep(1.0 * (attempt + 1))
        raise AdapterError(f"giving up on {url}: {last}")


def _retry_after(resp: httpx.Response) -> float:
    try:
        return float(resp.headers.get("retry-after", "1"))
    except ValueError:
        return 1.0


def make_job_id(ats: str, board: str, job_id: str) -> str:
    return f"{ats}:{board.lower()}:{job_id}"
