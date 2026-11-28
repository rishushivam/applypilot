"""Cross-platform entry point: every Makefile target is also `uv run applypilot <name>`."""

from __future__ import annotations

import platform
import shutil
import subprocess  # noqa: S404
import sys
from pathlib import Path

import typer

from applypilot.cli_apply import apply, handoff, mark_wrong, report, review, submit
from applypilot.cli_common import ConfigOpt as ConfigOptShared
from applypilot.cli_common import DataDirOpt
from applypilot.cli_common import load as load_shared
from applypilot.cli_common import session_factory as session_factory_shared
from applypilot.cli_pipeline import (
    daily,
    discover,
    eval_app,
    refilter,
    rescore,
    score,
    shortlist,
    unskip,
)
from applypilot.cli_run import (
    backup,
    chrome,
    cloudflare_check,
    ext_token,
    forget,
    gen_secret,
    job_facts_cmd,
    learned,
    preflight,
    run,
    snapshot_check,
    snapshot_form,
    web_password,
)
from applypilot.cli_safety import confirm_live, pause, resume
from applypilot.cli_tailor import tailor, tailor_eval
from applypilot.core.config import LoadedConfig, load_config
from applypilot.core.costs import CostGuard, DbCostRecorder
from applypilot.core.db import (
    session_scope,
)
from applypilot.core.paths import detect_chrome
from applypilot.llm.client import CallRecorder, LLMClient
from applypilot.profile.fixed_answers import load_fixed_answers
from applypilot.profile.parser import (
    extract_text,
    format_draft,
    load_draft,
    parse_resume,
    pdf_links,
    save_draft_file,
    save_profile,
)
from applypilot.service import (
    host_checks,
    install_hint,
    keep_awake_command,
    keep_awake_windows,
    render_service,
    service_filename,
)

app = typer.Typer(no_args_is_help=True, add_completion=False, help="ApplyPilot")


# Coverage gate (spec section 11): 95% on the safety-critical modules.
GATED_MODULES = (
    "applypilot.core.states",
    "applypilot.intake.integrity_gate",
    "applypilot.tailor.provenance",
    "applypilot.apply.service",
    "applypilot.apply.sensitivity",
    "applypilot.apply.models",
    "applypilot.apply.mapper",
    "applypilot.intake.link",
    "applypilot.web.security",
    "applypilot.web.app",
    "applypilot.worker.tasks",
    "applypilot.worker.alerts",
)
_COV = [*(f"--cov={m}" for m in GATED_MODULES), "--cov-report=term-missing", "--cov-fail-under=95"]


def _py(*args: str) -> list[str]:
    return [sys.executable, "-m", *args]


_STEPS: dict[str, list[list[str]]] = {
    "lint": [_py("ruff", "check", "."), _py("ruff", "format", "--check", ".")],
    "typecheck": [_py("mypy", "src", "tests")],
    "test": [_py("pytest", *_COV)],
    "fmt": [_py("ruff", "check", "--fix", "."), _py("ruff", "format", ".")],
}
_STEPS["check"] = _STEPS["lint"] + _STEPS["typecheck"] + _STEPS["test"]


def commands_for(name: str) -> list[list[str]]:
    return _STEPS[name]


def _run(name: str) -> None:
    for cmd in commands_for(name):
        code = subprocess.run(cmd, check=False).returncode  # noqa: S603
        if code != 0:
            raise typer.Exit(code)


POPPLER_HINT = {
    "Darwin": "brew install poppler",
    "Linux": "sudo apt-get install poppler-utils   (Fedora: sudo dnf install poppler-utils)",
    "Windows": "choco install poppler   (or: scoop install poppler)",
}


def poppler_warning() -> str | None:
    """pdftotext keeps word spaces that pypdf drops; without it resume parsing silently degrades."""
    if shutil.which("pdftotext") is not None:
        return None
    hint = POPPLER_HINT.get(platform.system(), "install Poppler and put pdftotext on PATH")
    return (
        "WARNING: pdftotext (Poppler) is not installed. Resume PDFs fall back to pypdf, which can "
        f"merge words and degrade the profile draft. Install it with: {hint}"
    )


def fixed_answers_lines(path: Path) -> list[str]:
    """Which fixed-answer keys are unanswered. Key NAMES only: values are never read into output."""
    if not path.exists():
        return [
            f"fixed answers: {path} not found (copy data/fixed_answers.example.yaml and fill it in)"
        ]
    try:
        fa = load_fixed_answers(path)
    except Exception as exc:  # noqa: BLE001 - a broken file must not stop `check`
        return [f"fixed answers: {path.name} could not be read ({type(exc).__name__})"]
    core, optional = fa.unanswered()
    lines = [f"fixed answers: {len(fa.keys())} answered"]
    lines.append(
        "  UNANSWERED core keys (form fields stay blank and red): " + (", ".join(core) or "none")
    )
    if optional:
        lines.append(
            "  unanswered optional keys (the filler leaves those form fields blank and red; "
            "set a key to 'decline' to pick the form's own decline option): " + ", ".join(optional)
        )
    answered = fa.keys()
    if "authorized_countries" not in answered:
        lines.append(
            "  tip: set authorized_countries (and willing_to_relocate) so yes/no "
            "work-authorization and relocation questions are answered from your list, not wording"
        )
    return lines


@app.command()
def check(config: Path = ConfigOptShared, data_dir: Path | None = DataDirOpt) -> None:
    """ruff + mypy + pytest (excluding live tests). Also warns about missing tools and answers."""
    warning = poppler_warning()
    if warning:
        typer.echo(warning, err=True)
    base = data_dir or (config.resolve().parent / "data")
    for line in fixed_answers_lines(base / "fixed_answers.yaml"):
        typer.echo(line)
    _run("check")


@app.command()
def lint() -> None:
    """ruff check and format --check."""
    _run("lint")


@app.command()
def typecheck() -> None:
    """mypy strict."""
    _run("typecheck")


@app.command()
def test() -> None:
    """pytest (excluding live tests)."""
    _run("test")


@app.command()
def fmt() -> None:
    """Auto-fix with ruff."""
    _run("fmt")


profile_app = typer.Typer(no_args_is_help=True, help="Parse, review and save your profile.")
app.add_typer(profile_app, name="profile")
for _fn in (
    discover,
    refilter,
    score,
    shortlist,
    daily,
    tailor,
    apply,
    review,
    handoff,
    submit,
    pause,
    resume,
    report,
    rescore,
    unskip,
):  # top-level: `applypilot discover` etc.
    app.command(_fn.__name__)(_fn)
app.command("tailor-eval")(tailor_eval)
app.command("confirm-live")(confirm_live)
app.command("mark-wrong")(mark_wrong)
app.command("run")(run)
app.command("preflight")(preflight)
app.command("backup")(backup)
app.command("chrome")(chrome)
app.command("snapshot-form")(snapshot_form)
app.command("snapshot-check")(snapshot_check)
app.command("web-password")(web_password)
app.command("ext-token")(ext_token)
app.command("cloudflare-check")(cloudflare_check)
app.command("job-facts")(job_facts_cmd)
app.command("learned")(learned)
app.command("forget")(forget)
app.command("gen-secret")(gen_secret)
app.add_typer(eval_app, name="eval")

ConfigOpt = ConfigOptShared
_load = load_shared


def _build_llm(loaded: LoadedConfig, recorder: CallRecorder | None) -> LLMClient:
    from applypilot.llm.providers.factory import build_llm_client

    return build_llm_client(loaded, recorder)


def _draft_path(loaded: LoadedConfig) -> Path:
    return loaded.data_dir / "inbox" / "profile_draft.json"


_factory = session_factory_shared


@profile_app.command("parse")
def profile_parse(
    resume: Path, config: Path = ConfigOpt, data_dir: Path | None = DataDirOpt
) -> None:
    """Parse a resume into a DRAFT profile for review. Nothing is saved."""
    loaded = _load(config, data_dir)
    cfg = loaded.config
    recorder = DbCostRecorder(
        _factory(loaded), CostGuard(cfg.daily_spend_cap_usd, cfg.per_job_token_budget)
    )
    urls = pdf_links(resume) if resume.suffix.lower() == ".pdf" else []
    draft = parse_resume(_build_llm(loaded, recorder), extract_text(resume), urls)
    save_draft_file(_draft_path(loaded), draft)
    typer.echo(format_draft(draft))
    typer.echo(f"\nDraft written to {_draft_path(loaded)}. Profile NOT saved.")
    typer.echo("Review it, edit the draft JSON if needed, then run: applypilot profile save --yes")


@profile_app.command("show")
def profile_show(config: Path = ConfigOpt, data_dir: Path | None = DataDirOpt) -> None:
    """Print the current draft."""
    loaded = _load(config, data_dir)
    typer.echo(format_draft(load_draft(_draft_path(loaded))))


@profile_app.command("save")
def profile_save(
    yes: bool = typer.Option(False, "--yes", help="I reviewed the draft and want to save it"),
    config: Path = ConfigOpt,
    data_dir: Path | None = DataDirOpt,
) -> None:
    """Save the reviewed draft as a new profile version."""
    loaded = _load(config, data_dir)
    if not yes:
        typer.echo("Refusing to save without --yes. Review with `profile show` first.", err=True)
        raise typer.Exit(2)
    draft = load_draft(_draft_path(loaded))
    with session_scope(_factory(loaded)) as s:
        version = save_profile(s, draft.profile, confirmed=True)
    typer.echo(f"Saved profile version {version}.")


@app.command("install-service")
def install_service(
    out_dir: Path = typer.Option(None, "--out-dir", help="Where to write the service file"),
    os_name: str = typer.Option(None, "--os", help="Darwin | Linux | Windows (default: this OS)"),
    config: Path = ConfigOpt,
) -> None:
    """Generate the boot-time service file for this OS. It is written, never loaded."""
    system = os_name or platform.system()
    base = config.resolve().parent
    target_dir = out_dir or (base / "data" / "service")
    log_dir = base / "data" / "logs"
    try:
        text = render_service(system, sys.executable, base, log_dir)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    target_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / service_filename(system)
    path.write_text(text)
    typer.echo(f"Wrote {path}\nService NOT loaded. `applypilot run` arrives in Phase 4;")
    typer.echo(f"when ready, install with:\n  {install_hint(system, path)}")


@app.command("keep-awake")
def keep_awake() -> None:
    """Prevent sleep while this command runs (leave it running, or use the OS power settings)."""
    system = platform.system()
    cmd = keep_awake_command(system)
    if cmd is None:
        keep_awake_windows()
        return
    raise typer.Exit(subprocess.run(cmd, check=False).returncode)  # noqa: S603


@app.command("host-check")
def host_check(config: Path = ConfigOpt) -> None:
    """Read-only host readiness report (python, chrome, disk encryption, sleep)."""
    base = config.resolve().parent
    override = None
    if config.exists():
        loaded = load_config(config, env_file=base / ".env")
        cp = loaded.config.paths.chrome_path
        override = Path(cp) if cp else None
        base = loaded.data_dir
    else:
        base = base / "data"
    chrome = detect_chrome(override)
    bad = 0
    for c in host_checks(platform.system(), base, chrome):
        typer.echo(f"[{'ok' if c.ok else '!!'}] {c.name}: {c.detail}")
        bad += not c.ok
    raise typer.Exit(1 if bad else 0)
