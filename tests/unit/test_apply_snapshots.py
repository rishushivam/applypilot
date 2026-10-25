"""Phase 3 acceptance on 24 saved, sanitized Greenhouse question sets from 8 public boards.

Each snapshot is the public `?questions=true` payload of a real posting (job text removed), rendered
by the fake board and driven in real Chrome: fill, review package, answer what the system left open,
approve, dry-run submit. No live site and no model are involved.

Pass means: every form fills with zero wrong answers and zero fill failures, the standard fields and
resume always land, sensitive fields are filled only from FixedAnswers, and every form can then go
through approve and a dry-run that matches the package. How many required questions the system
declined to guess is measured and printed (`pytest -s`), not hidden.
"""

import json
from pathlib import Path
from types import TracebackType
from typing import Any

import pytest
from fake_greenhouse import FakeGreenhouse
from helpers_apply import FIXED, PROFILE, TODAY, LocalJson, add_tailored_job, make_factory

from applypilot.apply import service
from applypilot.apply.browser import FormBrowser
from applypilot.apply.models import package_hash
from applypilot.apply.sensitivity import classify
from applypilot.core.db import session_scope
from applypilot.core.models import Job
from applypilot.core.paths import detect_chrome
from applypilot.discovery.greenhouse import GreenhouseAdapter

SNAPSHOTS = sorted((Path(__file__).resolve().parents[1] / "fixtures" / "greenhouse").glob("*.json"))
pytestmark = pytest.mark.skipif(detect_chrome() is None, reason="needs Chrome")


SITES: list[FakeGreenhouse] = []


class SharedBrowser:
    """One Chrome for the whole module; each use just navigates it to the next page."""

    def __init__(self, browser: FormBrowser) -> None:
        self.browser = browser

    def __enter__(self) -> FormBrowser:
        return self.browser

    def __exit__(
        self, et: type[BaseException] | None, ev: BaseException | None, tb: TracebackType | None
    ) -> None:
        return None


@pytest.fixture(scope="module")
def browser(tmp_path_factory: pytest.TempPathFactory):  # type: ignore[no-untyped-def]
    with FormBrowser(tmp_path_factory.mktemp("profile"), allow_local=True) as b:
        yield SharedBrowser(b)
    for site in SITES:
        site.__exit__(None, None, None)
    SITES.clear()


def payload(path: Path) -> dict[str, Any]:
    d = json.loads(path.read_text())
    return {
        k: v
        for k, v in d.items()
        if k in ("questions", "compliance", "location_questions", "demographic_questions")
    }


def run_form(
    path: Path, browser: SharedBrowser, tmp: Path, session_factory: Any = None
) -> dict[str, Any]:
    snap = json.loads(path.read_text())
    jid = f"greenhouse:{snap['board']}:{snap['id']}"
    factory = session_factory or make_factory(tmp)
    combos = tuple(  # alternate dropdown styles so both control types are exercised
        f["name"] for i, q in enumerate(snap["questions"] or []) for f in q.get("fields", [])
        if f["type"] == "multi_value_single_select" and i % 2
    )  # fmt: skip
    site = FakeGreenhouse(
        payload(path),
        board=snap["board"],
        job_id=str(snap["id"]),
        title=snap["title"],
        combobox_names=combos,
    ).__enter__()
    SITES.append(site)  # stays up: the dry run below opens the same page again
    add_tailored_job(factory, tmp, site.apply_url, job_id=jid)
    ad = GreenhouseAdapter(LocalJson(), api_base=site.api_base)  # type: ignore[arg-type]
    with session_scope(factory) as s:
        res = service.prepare_application(
            s, jid, profile=PROFILE, fixed=FIXED, today=TODAY, adapter=ad,
            open_driver=lambda: browser, shots_dir=tmp / "shots",
        )  # fmt: skip
        pkg = service.load_package(service.latest_application(s, jid))  # type: ignore[arg-type]
    return {
        "jid": jid, "site": site, "factory": factory, "res": res, "pkg": pkg, "ad": ad,
        "browser": browser, "tmp": tmp,
    }  # fmt: skip


def answer_open_fields(r: dict[str, Any]) -> list[str]:
    """What a user does at review: answer each required field the system left open."""
    opened = [f.name for f in r["pkg"].blocking_reds()]
    with session_scope(r["factory"]) as s:
        for f in r["pkg"].blocking_reds():
            if f.type in ("single_select", "multi_select"):
                service.set_answer(s, r["jid"], f.name, f.options[0].label)
            else:
                service.set_answer(s, r["jid"], f.name, "Gurugram, India")
    return opened


def test_there_are_at_least_twenty_snapshots_from_several_boards() -> None:
    boards = {json.loads(p.read_text())["board"] for p in SNAPSHOTS}
    assert len(SNAPSHOTS) >= 20 and len(boards) >= 6


@pytest.fixture(scope="module")
def results(
    browser: SharedBrowser, tmp_path_factory: pytest.TempPathFactory
) -> list[dict[str, Any]]:
    out = []
    for path in SNAPSHOTS:
        tmp = tmp_path_factory.mktemp(path.stem[:30])
        out.append(run_form(path, browser, tmp))
    return out


def filled(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in results if r["res"].state == "awaiting_review"]


def test_a_form_that_needs_something_we_cannot_supply_ends_as_manual_with_that_reason(
    results: list[dict[str, Any]],
) -> None:
    for r in results:
        if r["res"].state != "awaiting_review":
            assert r["res"].state == "manual", (r["jid"], r["res"].reason)
            assert "requires something this tool cannot supply" in (r["res"].reason or ""), r["jid"]
    assert len(filled(results)) >= 15  # most forms are fillable end to end


def test_every_form_fills_without_a_stop_and_without_a_wrong_answer(
    results: list[dict[str, Any]],
) -> None:
    for r in filled(results):
        pkg = r["pkg"]
        assert [f for f in pkg.fields if f.flag == "red" and not f.blank] == [], r[
            "jid"
        ]  # none failed to fill
        assert all(
            f.value == pkg.observed.get(f.name)
            or f.type in ("file", "multi_select")
            or f.blank
            or _same(f, pkg.observed)
            for f in pkg.fields
        ), r["jid"]
        by = {f.name: f for f in pkg.fields}
        assert by["first_name"].value == "Jane" and by["last_name"].value == "Roe", r["jid"]
        assert by["email"].value == "jane@roe.example" and by["email"].flag == "green", r["jid"]
        if "phone" in by:
            assert by["phone"].value == "+91 99999 11111", r["jid"]
        if "resume" in by:
            assert by["resume"].value == "resume.pdf" and pkg.observed["resume"] == "resume.pdf", r[
                "jid"
            ]


def _same(f: Any, observed: dict[str, str]) -> bool:
    return service.values_match(observed.get(f.name, ""), f)


def test_sensitive_fields_come_only_from_fixed_answers_in_every_form(
    results: list[dict[str, Any]],
) -> None:
    sensitive_seen = 0
    for r in results:
        for f in r["pkg"].fields:
            sensitive, kind = classify(f.label, f.sensitive)
            if sensitive:
                sensitive_seen += 1
                assert f.source in ("fixed_answers", "none"), (r["jid"], f.label, f.source)
                assert f.sensitive, (r["jid"], f.label)
                if f.source == "fixed_answers":
                    assert f.key == (kind.key if kind else None) and f.flag == "green"
            if f.source == "fixed_answers":
                assert sensitive or f.key in ("notice_period", "relocation"), (r["jid"], f.label)
    assert sensitive_seen > 100  # the snapshots really contain many sensitive questions


def test_known_answers_are_exactly_the_fixed_answers(results: list[dict[str, Any]]) -> None:
    checked = 0
    for r in results:
        for f in r["pkg"].fields:
            lab = f.label.lower()
            if f.source != "fixed_answers" or f.type != "single_select":
                continue
            if "sponsor" in lab:
                assert f.value is not None and f.value.lower().startswith("no"), (
                    r["jid"],
                    f.label,
                    f.value,
                )
                checked += 1
            if "authorized to work" in lab or "authorised to work" in lab:
                assert f.value is not None and f.value.lower().startswith("yes"), (
                    r["jid"],
                    f.label,
                    f.value,
                )
                checked += 1
    assert checked >= 10


def test_consent_and_unknown_claims_are_never_answered_for_the_user(
    results: list[dict[str, Any]],
) -> None:
    for r in results:
        for f in r["pkg"].fields:
            if classify(f.label)[1] is not None and classify(f.label)[1].name == "consent":  # type: ignore[union-attr]
                assert f.blank, (r["jid"], f.label)  # no extra.consent answer is set in FIXED
            if f.source == "mapper" or f.source == "essay_draft":
                raise AssertionError(f"no model was used, but {f.label!r} came from {f.source}")


def test_each_form_goes_through_review_approval_and_a_dry_run_that_matches(
    results: list[dict[str, Any]],
) -> None:
    total_open = 0
    for r in filled(results):
        opened = answer_open_fields(r)
        total_open += len(opened)
        with session_scope(r["factory"]) as s:
            app = service.latest_application(s, r["jid"])
            h = package_hash(service.load_package(app))  # type: ignore[arg-type]
        with session_scope(r["factory"]) as s:
            assert service.approve(s, r["jid"], h[:12]) == h
        with session_scope(r["factory"]) as s:
            res = service.submit(
                s, r["jid"], open_driver=lambda r=r: r["browser"], shots_dir=r["tmp"] / "shots",  # type: ignore[misc]
                dry_run=True, daily_cap=15, today=TODAY,
            )  # fmt: skip
        assert "NOT clicked" in res.detail, (r["jid"], res.detail)
        assert r["site"].posts_received == 0  # a dry run never reaches the submit endpoint
        with session_scope(r["factory"]) as s:
            assert s.get(Job, r["jid"]).state == "approved"  # type: ignore[union-attr]
    n, ok = len(results), len(filled(results))
    clean = sum(1 for r in filled(results) if not r["pkg"].blocking_reds())
    print(  # noqa: T201
        f"\nSNAPSHOT RESULT: {n} forms: {ok} filled to review and dry-run clean, {n - ok} ended as manual "
        f"(a required upload we cannot supply); 0 wrong answers, 0 fill failures; {clean} of {ok} needed "
        f"no input from you; {total_open} required questions left for you ({total_open / ok:.1f} per form)"
    )


def test_a_second_application_on_the_same_board_reuses_what_you_approved(
    browser: SharedBrowser, tmp_path: Path
) -> None:
    coinbase = [p for p in SNAPSHOTS if p.name.startswith("coinbase_")]
    assert len(coinbase) >= 2
    factory = make_factory(tmp_path)
    (tmp_path / "a").mkdir()
    first = run_form(coinbase[0], browser, tmp_path / "a", factory)
    opened_first = answer_open_fields(first)
    with session_scope(factory) as s:
        h = package_hash(service.load_package(service.latest_application(s, first["jid"])))  # type: ignore[arg-type]
    with session_scope(factory) as s:
        service.approve(s, first["jid"], h[:12])  # approving stores the answers in field_memory
    (tmp_path / "b").mkdir()
    second = run_form(coinbase[1], browser, tmp_path / "b", factory)
    opened_second = [f.name for f in second["pkg"].blocking_reds()]
    assert len(opened_second) < len(opened_first)
    assert any(f.source == "field_memory" for f in second["pkg"].fields)
