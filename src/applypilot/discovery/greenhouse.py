"""Greenhouse Job Board API (public GET, no auth). Submitting needs the employer's API key, so
applications go through the browser (Phase 3), never through this adapter."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, urlparse

from applypilot.discovery.base import (
    AdapterError,
    FormField,
    FormOption,
    FormSchema,
    Http,
    JobPosting,
    JobRef,
    UnsupportedUrl,
    make_job_id,
    parse_items,
    validate_board,
)
from applypilot.discovery.htmltext import html_to_text

API = "https://boards-api.greenhouse.io/v1/boards"
EU_HOSTS = {"boards.eu.greenhouse.io", "job-boards.eu.greenhouse.io"}
HOSTS = {"boards.greenhouse.io", "job-boards.greenhouse.io", *EU_HOSTS}
_PATH = re.compile(r"^/(?P<board>[^/]+)/jobs/(?P<id>\d+)")
_TYPES = {
    "input_text": "text",
    "textarea": "textarea",
    "input_file": "file",
    "multi_value_single_select": "single_select",
    "multi_value_multi_select": "multi_select",
    "input_hidden": "hidden",
}


class GreenhouseAdapter:
    ats = "greenhouse"

    def __init__(self, http: Http | None = None, api_base: str = API) -> None:
        self._http = http or Http()
        self._api = api_base  # tests point this at a local fake board

    def matches(self, url: str) -> bool:
        return (urlparse(url).hostname or "").lower() in HOSTS

    def parse_url(self, url: str) -> JobRef:
        u = urlparse(url)
        if not self.matches(url):
            raise UnsupportedUrl(f"not a Greenhouse board URL: {url}")
        if (u.hostname or "").lower() in EU_HOSTS:
            # the EU job-board API host is unverified, so refuse instead of calling the wrong one
            raise UnsupportedUrl("Greenhouse EU boards are not supported yet")
        if (m := _PATH.match(u.path)) is not None:
            return JobRef(ats=self.ats, board=m["board"], job_id=m["id"])
        q = parse_qs(u.query)  # embed form: /embed/job_app?for=<board>&token=<id>
        if q.get("for") and q.get("token"):
            return JobRef(ats=self.ats, board=q["for"][0], job_id=q["token"][0])
        raise UnsupportedUrl(f"cannot find board and job id in {url}")

    def _posting(self, board: str, j: dict[str, Any], company: str | None) -> JobPosting:
        job_id = str(j["id"])
        loc = j.get("location")
        location = (loc.get("name") if isinstance(loc, dict) else loc) or ""
        return JobPosting(
            id=make_job_id(self.ats, board, job_id),
            ats=self.ats,
            board=board,
            job_id=job_id,
            company=company or j.get("company_name") or board,
            title=(j.get("title") or "").strip(),
            location=location,
            remote=True if "remote" in location.lower() else None,
            url=j.get("absolute_url") or "",
            apply_url=f"https://boards.greenhouse.io/{board}/jobs/{job_id}",
            description=html_to_text(j.get("content") or "", unescape_first=True),
            # updated_at, not first_published: evergreen requisitions keep an old first_published
            posted_at=j.get("updated_at") or j.get("first_published"),
            departments=[d["name"] for d in j.get("departments") or [] if d.get("name")],
        )

    def list_jobs(self, board: str, company: str | None = None) -> list[JobPosting]:
        validate_board(board)
        data = self._http.get_json(f"{self._api}/{board}/jobs", {"content": "true"})
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            raise AdapterError(f"unexpected Greenhouse list shape for board {board}")
        return parse_items(
            data["jobs"], lambda j: self._posting(board, j, company) if j.get("id") else None, board
        )

    def get_job(self, ref: JobRef) -> JobPosting:
        validate_board(ref.board)
        data = self._http.get_json(f"{self._api}/{ref.board}/jobs/{ref.job_id}")
        if not isinstance(data, dict) or "id" not in data:
            raise AdapterError(f"unexpected Greenhouse job shape for {ref.job_id}")
        return self._posting(ref.board, data, None)

    def get_form_schema(self, ref: JobRef) -> FormSchema:
        validate_board(ref.board)
        data = self._http.get_json(
            f"{self._api}/{ref.board}/jobs/{ref.job_id}", {"questions": "true"}
        )
        if not isinstance(data, dict) or not isinstance(data.get("questions"), list):
            raise AdapterError(f"no questions in Greenhouse job {ref.job_id}")
        fields: list[FormField] = []
        sections: list[tuple[str, list[Any], bool]] = [
            ("application", data.get("questions") or [], False),
            ("location", data.get("location_questions") or [], False),
        ]
        for block in data.get("compliance") or []:  # EEOC and similar self-identification
            sections.append(("compliance", block.get("questions") or [], True))
        demo = data.get("demographic_questions")
        demographic: list[dict[str, Any]] = (
            demo.get("questions") or [] if isinstance(demo, dict) else []
        )
        for section, questions, sensitive in sections:
            for q in questions:
                for f in q.get("fields") or []:
                    fields.append(
                        FormField(
                            name=f.get("name", ""),
                            label=(q.get("label") or "").strip(),
                            type=_TYPES.get(f.get("type", ""), "unknown"),
                            required=bool(q.get("required")),
                            options=[
                                FormOption(
                                    label=str(v.get("label", "")), value=str(v.get("value", ""))
                                )
                                for v in f.get("values") or []
                            ],
                            section=section,
                            sensitive=sensitive,
                        )
                    )
        for q in demographic:  # the newer survey: one field per question, options are objects
            if not isinstance(q, dict) or "id" not in q:
                continue
            fields.append(
                FormField(
                    name=f"demographic_question_{q['id']}",
                    label=(q.get("label") or "").strip(),
                    type=_TYPES.get(q.get("type", ""), "unknown"),
                    required=bool(q.get("required")),
                    options=[
                        FormOption(label=str(o.get("label", "")), value=str(o.get("id", "")))
                        for o in q.get("answer_options") or []
                    ],
                    section="compliance",
                    sensitive=True,
                )
            )
        return FormSchema(
            ats=self.ats, board=ref.board, job_id=ref.job_id, readable=True, fields=fields
        )
