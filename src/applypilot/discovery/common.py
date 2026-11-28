"""Shared base for the board adapters that only list jobs (no form reading, no per-job endpoint).

Greenhouse, Lever and Ashby have their own adapters. The platforms added later (Workable,
SmartRecruiters, Recruitee, Breezy, Pinpoint, BambooHR, Teamtailor, Freshteam, Manatal, Rippling,
Workday, Oracle, Zoho Recruit, Jobvite, Trakstar) all work the same way for us: read the company's
public job list, map each entry to a `JobPosting`. Their application forms cannot be read through an
API, so a job from one of them is opened on the company page (or filled with the browser extension)
instead of the Fill this form filler."""

from __future__ import annotations

from applypilot.discovery.base import (
    AdapterError,
    FormSchema,
    Http,
    JobPosting,
    JobRef,
    UnsupportedUrl,
    validate_board,
)


class ListAdapter:
    """Subclasses set `ats` and implement `matches`, `parse_url` and `list_jobs`."""

    ats = ""
    # Set by the company probe to read just a first sample of a huge board (Workday, Oracle): the
    # adapters that can stop early honour it. `last_total` is what the board said it has.
    max_jobs: int | None = None
    last_total: int | None = None

    def __init__(self, http: Http | None = None) -> None:
        self._http = http or Http()

    def matches(self, url: str) -> bool:  # pragma: no cover - overridden
        raise NotImplementedError

    def parse_url(self, url: str) -> JobRef:  # pragma: no cover - overridden
        raise UnsupportedUrl(f"not a {self.ats} job URL: {url}")

    def list_jobs(
        self, board: str, company: str | None = None
    ) -> list[JobPosting]:  # pragma: no cover
        raise NotImplementedError

    def get_job(self, ref: JobRef) -> JobPosting:
        """No per-job endpoint: find the job in the company's list."""
        validate_board(ref.board)
        for job in self.list_jobs(ref.board):
            if job.job_id == ref.job_id:
                return job
        raise AdapterError(f"{self.ats} job {ref.job_id} not found on {ref.board} (closed?)")

    def detail(self, posting: JobPosting) -> JobPosting:
        """The posting with its full description. One request for the adapters that override
        `get_job` (the default looks the job up in the whole list, so discovery never calls it)."""
        return self.get_job(JobRef(ats=posting.ats, board=posting.board, job_id=posting.job_id))

    @property
    def has_detail_call(self) -> bool:
        """True when `get_job` / `detail` is its own request, so asking for a few is cheap."""
        cls = type(self)
        return cls.get_job is not ListAdapter.get_job or cls.detail is not ListAdapter.detail

    def get_form_schema(self, ref: JobRef) -> FormSchema:
        return FormSchema(
            ats=self.ats,
            board=ref.board,
            job_id=ref.job_id,
            readable=False,
            note=f"{self.ats} has no public application questions; apply on the company page",
        )
