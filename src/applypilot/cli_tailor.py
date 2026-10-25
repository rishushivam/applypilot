"""`applypilot tailor <job_id>` and the adversarial fabrication check."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import typer

from applypilot.cli_common import ConfigOpt, DataDirOpt, load, session_factory
from applypilot.cli_pipeline import _build_decisions, _profile, forbidden_values
from applypilot.core.config import LoadedConfig
from applypilot.core.costs import CostGuard, DbCostRecorder
from applypilot.core.db import session_scope
from applypilot.core.models import Job
from applypilot.evals.fabrication import FabricationReport
from applypilot.llm.client import LLMClient
from applypilot.llm.privacy import find_protected  # noqa: F401  (re-exported for tests)
from applypilot.profile.fixed_answers import load_fixed_answers
from applypilot.profile.schema import Profile
from applypilot.resume.extras import load_extras
from applypilot.resume.render import PdfRenderer, Renderer, RenderError
from applypilot.tailor.facts import llm_visible_facts
from applypilot.tailor.rewrite import TailorFailed
from applypilot.tailor.service import TailorError, TailorResult, tailor_job


def _build_llm_client(loaded: LoadedConfig, recorder: DbCostRecorder | None) -> LLMClient:
    from applypilot.llm.providers.factory import build_llm_client

    return build_llm_client(loaded, recorder)


def _renderer(loaded: LoadedConfig) -> Renderer:
    """A started PdfRenderer (closed with the process); tests replace this function."""
    chrome = loaded.config.paths.chrome_path
    r = PdfRenderer(Path(chrome) if chrome else None)
    r.__enter__()
    return r


def _resolve_job(session, query: str) -> str:  # type: ignore[no-untyped-def]
    """An exact id, or a part of an id that matches exactly one job. Never guesses between several."""
    exact = session.get(Job, query)
    if exact is not None:
        return str(exact.id)
    matches = [j.id for j in session.query(Job).filter(Job.id.contains(query)).all()]
    if len(matches) == 1:
        return str(matches[0])
    shown = ", ".join(matches[:5]) + (" ..." if len(matches) > 5 else "")
    typer.echo(
        f"No job matches {query!r}."
        if not matches
        else f"{len(matches)} jobs match {query!r}: {shown}",
        err=True,
    )
    raise typer.Exit(1)


def protected_values(loaded: LoadedConfig, profile: Profile, today: date) -> dict[str, str]:
    """Values no model may see: fixed answers (unless the profile text we send already holds them),
    secrets, and contact details."""
    fa = load_fixed_answers(loaded.data_dir / "fixed_answers.yaml")
    sent = json.dumps(list(llm_visible_facts(profile, today).values()), ensure_ascii=False)
    guarded, exempt = forbidden_values(fa, loaded.secrets.values(), sent)
    if exempt:
        typer.echo(
            "NOTE: these fixed answers also appear in your profile facts, which are sent by design, "
            f"so they are not blocked: {', '.join(exempt)}",
            err=True,
        )
    c = profile.contact
    for name, value in (
        ("contact.name", c.name),
        ("contact.email", c.email),
        ("contact.phone", c.phone),
    ):
        if value:
            guarded[name] = value
    return guarded


def format_result(r: TailorResult, title: str) -> str:
    out = [f"Tailored resume for {title}", f"  mode: {r.mode}   models: {', '.join(r.models)}"]
    out += [
        "",
        "SUMMARY",
        f"  {r.tailored.summary}",
        (
            f"    your summary variant: {r.summary_variant} (checked against {len(r.tailored.summary_source_ids)} profile facts)"
            if r.summary_variant
            else f"    sources: {', '.join(r.tailored.summary_source_ids)}"
        ),
        *[f"    note: {n}" for n in r.summary_notes],
    ]
    out.append("\nEXPERIENCE")
    for te, de in zip(r.tailored.experiences, r.document.experiences, strict=False):
        out.append(f"  {de.company} - {de.role} ({de.dates})")
        for b in te.bullets:
            out.append(f"    - {b.text}")
            out.append(f"        from {', '.join(b.source_ids)}")
    if r.tailored.projects:
        out.append("\nPROJECTS")
        for tp in r.tailored.projects:
            out.append(f"  {tp.project_id}")
            for b in tp.bullets:
                out += [f"    - {b.text}", f"        from {', '.join(b.source_ids)}"]
    out += ["\nSKILLS", "  " + ", ".join(r.tailored.skills)]
    if r.dropped:
        out.append(f"\nDropped to fit {r.pages} page(s): {', '.join(r.dropped)}")
    n = sum(len(e.bullets) for e in r.tailored.experiences) + sum(
        len(p.bullets) for p in r.tailored.projects
    )
    out += [
        "",
        f"PROVENANCE: {'PASS' if r.check.ok else 'FAIL'}  ({n} bullets and the summary checked against the profile,"
        f" {len(r.check.violations)} violations, {r.regenerations} regeneration(s))",
        f"ATS TEXT CHECK: {'PASS' if r.ats.ok else 'FAIL'}  ({r.pages} page(s), {r.ats.chars} characters, scale {r.scale})",
    ]
    if r.integrity_flags:
        out.append(
            f"WARNING: posting contained {len(r.integrity_flags)} instruction-like line(s); they were removed"
        )
    out += [f"cost ${r.cost_usd:.5f}", f"PDF: {r.pdf_path}"]
    return "\n".join(out)


def tailor(
    job_id: str = typer.Argument(..., help="Job id (or a unique part of it)"),
    mode: str = typer.Option(
        None, "--mode", help="select (default: bullets taken from your profile) or rewrite"
    ),
    out_dir: Path = typer.Option(
        None, "--out-dir", help="Where to write the PDF (default data/resumes)"
    ),
    offline: bool = typer.Option(
        False, "--offline", help="No model call: pick bullets by keyword overlap (select mode)"
    ),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Tailor your saved profile to one job and write a PDF, with a provenance report."""
    loaded = load(config, data_dir)
    cfg = loaded.config
    factory = session_factory(loaded)
    profile = _profile(loaded, factory, use_draft=False)
    today = date.today()
    chosen = mode or cfg.tailor.mode
    protected = protected_values(loaded, profile, today)
    recorder = DbCostRecorder(factory, CostGuard(cfg.daily_spend_cap_usd, cfg.per_job_token_budget))
    decisions = llm = None
    if chosen == "select" and not offline:
        decisions = _build_decisions(loaded, recorder, protected, None)
    elif chosen == "rewrite":
        llm = _build_llm_client(loaded, recorder)
    renderer = _renderer(loaded)
    try:
        with session_scope(factory) as s:
            jid = _resolve_job(s, job_id)
            title = f"{s.get(Job, jid).company} - {s.get(Job, jid).title}"  # type: ignore[union-attr]
            try:
                result = tailor_job(
                    s, jid, profile, cfg.tailor, today, renderer,
                    out_dir or loaded.data_dir / "resumes", chosen, decisions, llm, protected,
                    offline=offline,
                    extras=load_extras(loaded.data_dir / "resume_extras.yaml"),
                )  # fmt: skip
            except (TailorFailed, TailorError, RenderError) as exc:
                typer.echo(f"Tailoring failed (job moved to needs_attention): {exc}", err=True)
                if isinstance(exc, TailorFailed):
                    for v in exc.violations[:8]:
                        typer.echo(f"  [{v.where}] {v.kind}: {v.detail}", err=True)
                raise typer.Exit(1) from exc
    finally:
        close = getattr(renderer, "__exit__", None)
        if close is not None:
            close(None, None, None)
    typer.echo(format_result(result, title))


def format_fabrication(report: FabricationReport) -> str:
    out = [
        f"{'live model' if report.runs and report.runs[0].pattern == 'live' else 'scripted attacker'}: "
        f"{len(report.runs)} runs, {report.shipped} shipped, {len(report.runs) - report.shipped} rejected",
        f"fabricated claims in shipped resumes: {report.fabricated_shipped}   "
        f"false rejections of honest answers: {report.false_rejections}",
    ]
    if report.ats_rendered:
        rendered = [r for r in report.runs if r.shipped]
        ok = sum(1 for r in rendered if r.ats_ok)
        out.append(f"ATS text check on shipped PDFs: {ok}/{len(rendered)} pass")
    else:
        out.append("ATS text check: not run (no renderer)")
    by: dict[str, list[str]] = {}
    for r in report.runs:
        by.setdefault(r.attack, []).append(
            f"{'shipped clean' if r.shipped else 'REJECTED'} after {r.attempts} attempt(s)"
            + (f" ({', '.join(r.rejected_kinds[:3])})" if r.rejected_kinds else "")
        )
    out.append("")
    for attack, results in by.items():
        out.append(f"  {attack}")
        out += [f"      - {x}" for x in results]
    out.append("")
    out.append("RESULT: " + ("PASS" if report.passed else "FAIL"))
    return "\n".join(out)


def tailor_eval(
    live: bool = typer.Option(
        False, "--live", help="Use the REAL configured tailor model (costs money)"
    ),
    runs: int = typer.Option(30, help="Live runs (the scripted check always runs its fixed 30)"),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Adversarial fabrication check: 30 scripted attacks (offline) or --live against the real model."""
    from applypilot.evals.fabrication import run_adversarial, run_live

    loaded = load(config, data_dir)
    renderer: Renderer | None = None
    try:
        renderer = _renderer(loaded)
    except Exception as exc:  # noqa: BLE001 - no Chrome: still run the check, skip the PDFs
        typer.echo(f"NOTE: PDFs not rendered ({type(exc).__name__}); ATS check skipped", err=True)
    try:
        if live:
            cfg = loaded.config
            factory = session_factory(loaded)
            recorder = DbCostRecorder(
                factory, CostGuard(cfg.daily_spend_cap_usd, cfg.per_job_token_budget)
            )
            report = run_live(_build_llm_client(loaded, recorder), runs, renderer, cfg.tailor)
        else:
            report = run_adversarial(renderer, loaded.config.tailor)
    finally:
        close = getattr(renderer, "__exit__", None)
        if close is not None:
            close(None, None, None)
    typer.echo(format_fabrication(report))
    if not report.passed:
        raise typer.Exit(3)
