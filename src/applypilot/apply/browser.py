"""Playwright driver for the application page, run in the user's dedicated Chrome profile.

It only reads, fills and (when told to) clicks the final control. It never solves or works around a
captcha, never logs in, and never follows the page off the public internet: every request the page
makes is checked against the same private-address rule as link intake. A captcha, login wall, block,
closed posting or a form it cannot find raises `Blocked`, and the job becomes `manual` with a
reason.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, Protocol
from urllib.parse import urlsplit

from pydantic import BaseModel

from applypilot.apply.form_reader import FINGERPRINT_JS, READ_JS, fingerprint, schema_from_controls
from applypilot.apply.mapper import norm, other_spelling, place_words
from applypilot.apply.models import PlannedField
from applypilot.core.paths import detect_chrome
from applypilot.discovery.base import FormSchema, Resolver, _system_resolver, is_public_address

if TYPE_CHECKING:
    from playwright.sync_api import (
        BrowserContext,
        Frame,
        Locator,
        Page,
        Playwright,
        Request,
        Route,
        WebSocketRoute,
    )

BlockKind = Literal["captcha", "login", "blocked", "closed", "unexpected"]
NAV_TIMEOUT_MS = 30_000
ACTION_TIMEOUT_MS = 20_000  # the real career pages are heavy (ads, trackers): 8 s was too tight
CONFIRM_WAIT_S = 20.0
UPLOAD_SETTLE_MS = 5_000  # the page parses the uploaded resume and may re-fill fields
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.\-\[\]]{1,120}$")


_CAPTCHA_FRAME = re.compile(r"recaptcha|hcaptcha|turnstile|challenges\.cloudflare", re.I)
_BARE_CONTROLS = "input:not([type=hidden]):not([type=submit]):not([type=button]), textarea, select"


class Blocked(RuntimeError):
    """The page cannot be handled automatically: the job goes to `manual`, never worked around."""

    def __init__(self, kind: BlockKind, reason: str) -> None:
        super().__init__(reason)
        self.kind = kind
        self.reason = reason


class BrowserError(RuntimeError):
    """The browser itself failed (cannot start, profile in use, crash)."""


class FillReport(BaseModel):
    observed: dict[str, str] = {}  # field name -> what the page shows (planned-blank fields too)
    failed: dict[str, str] = {}  # field name -> why it could not be filled
    missing: list[str] = []  # fields the page does not have
    # required controls the page shows that no planned field covers: [{"name", "label"}]
    unplanned: list[dict[str, str]] = []


class SubmitReport(BaseModel):
    clicked: bool
    confirmed: bool
    detail: str = ""
    final_url: str = ""


class FormDriver(Protocol):
    """What the apply service needs from a browser. Tests use a fake; production, FormBrowser."""

    def open(self, url: str) -> None: ...
    def fill(self, fields: list[PlannedField], resume_path: Path | None) -> FillReport: ...
    def screenshot(self, path: Path) -> None: ...
    def read_form_schema(self, ats: str, board: str, job_id: str) -> FormSchema: ...
    def form_fingerprint(self) -> str: ...
    def click_submit(self) -> SubmitReport: ...
    def final_url(self) -> str: ...


_BLOCK_TEXT = re.compile(
    r"access denied|you have been blocked|unusual traffic|verify (that )?you are (a )?human"
    r"|are you a "
    r"robot|checking your browser|attention required|request blocked|too many requests",
    re.I,
)
_CLOSED_TEXT = re.compile(
    r"no longer (accepting|available)|(position|job|role|posting) (has been|is|was) (filled|closed|"
    r"removed)|job (not found|has expired)|page (you were looking for )?(was )?not found|this job "
    r"(is not available|does not exist)",
    re.I,
)
_CONFIRM_TEXT = re.compile(
    r"thank you for (applying|your application)|thanks for applying|application (has been )?"
    r"(submitted|received|sent)|we('ve| have) received your application|successfully submitted",
    re.I,
)
_CONFIRM_ELEM = "#application_confirmation, .application--confirmation"
_CAPTCHA_JS = """() => {
  const big = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 120 && r.height > 60 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const sel = ['iframe[src*="hcaptcha"]', 'iframe[src*="captcha"][title*="challenge" i]',
               'iframe[src*="turnstile"]', '.g-recaptcha', '.h-captcha', '.cf-turnstile',
               '#cf-challenge-running', '#challenge-form'];
  for (const s of sel) for (const el of document.querySelectorAll(s)) {
    if (el.getAttribute('data-size') === 'invisible') continue;
    if (big(el)) return s; }
  return null; }"""
_LOGIN_JS = """() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  return Array.from(document.querySelectorAll('input[type=password]')).some(vis); }"""
# the radio buttons or checkboxes that share one name with the located input, with their labels
_GROUP_JS = """el => {
  const scope = el.form || document;
  const en = el.closest('[data-field-path]');
  const multi = en && en.querySelectorAll('input[type=checkbox]').length > 1;
  const all = (root, sel) => Array.from(root.querySelectorAll(sel));
  const items = multi ? all(en, 'input[type=checkbox]')
    : all(scope, 'input[type=radio], input[type=checkbox]').filter(i => i.name === el.name);
  return items.map(i => {
    const l = (i.labels && i.labels[0]) ? i.labels[0].textContent
      : (i.closest('label') ? i.closest('label').textContent
      : (i.getAttribute('aria-label') || i.value || ''));
    return {label: l.replace(/\\s+/g, ' ').trim(), checked: i.checked}; }); }"""
_SET_GROUP_JS = """(el, wanted) => {
  const scope = el.form || document;
  const en = el.closest('[data-field-path]');
  const multi = en && en.querySelectorAll('input[type=checkbox]').length > 1;
  const all = (root, sel) => Array.from(root.querySelectorAll(sel));
  const items = multi ? all(en, 'input[type=checkbox]')
    : all(scope, 'input[type=radio], input[type=checkbox]').filter(i => i.name === el.name);
  items.forEach((i, n) => { if (i.checked !== wanted.includes(n)) { i.click(); } });
  return items.map(i => i.checked); }"""
# API field name -> the id the real page uses (verified on live Greenhouse forms, 2026-10-25)
_ALIASES = {"location": "candidate-location"}
_LOCATION_NAMES = {"location", "candidate-location", "_systemfield_location"}
# visible, named form controls in a scope, with their label and whether they are marked required
_CONTROLS_JS = """() => Array.from(document.querySelectorAll('input, select, textarea'))
  .filter(e => e.type !== 'hidden' && e.id !== 'g-recaptcha-response' && !/recaptcha/i.test(e.name)
               && (e.id || e.name) && e.offsetParent !== null)
  .map(e => {
    const by = document.getElementById((e.getAttribute('aria-labelledby') || '').split(' ')[0]);
    const l = (e.labels && e.labels[0]) ? e.labels[0].innerText : (by ? by.innerText : '');
    const label = l.replace(/\\s+/g, ' ').trim();
    const ctl = e.closest('[class*="select__control"]');
    const sv = ctl ? ctl.querySelector('[class*="single-value"]') : null;
    const shown = sv ? sv.textContent.trim() : (e.value || '');
    return {id: e.id || '', name: e.name || '', label: label, type: e.type, shown: shown,
            required: e.required || e.getAttribute('aria-required') === 'true'
                      || /\\*\\s*$/.test(label)};
  })"""
_OAUTH_LABEL = re.compile(r"\bwith\b|linkedin|indeed|google|\bsign\b", re.I)


class Guard:
    """Aborts any request the page makes to a non-public address (redirects, subresources)."""

    def __init__(self, allow_local: bool, resolver: Resolver = _system_resolver) -> None:
        self._allow_local = allow_local
        self._resolver = resolver
        self._cache: dict[str, bool] = {}
        self.blocked: list[str] = []

    def allows(self, url: str) -> bool:
        parts = urlsplit(url)
        if parts.scheme in ("data", "blob", "about"):
            return True
        if parts.scheme not in ("http", "https", "ws", "wss") or not parts.hostname:
            return False
        if self._allow_local:
            return True
        host = parts.hostname.lower()
        if host not in self._cache:
            try:
                addrs = [host] if re.fullmatch(r"[\d.:a-f]+", host) else self._resolver(host)
                self._cache[host] = bool(addrs) and all(is_public_address(a) for a in addrs)
            except OSError:
                self._cache[host] = False
        if not self._cache[host]:
            self.blocked.append(host)
        return self._cache[host]


class FormBrowser:
    """A started Chrome with the dedicated profile. Use as a context manager."""

    def __init__(
        self,
        profile_dir: Path,
        chrome_path: Path | None = None,
        headless: bool = True,
        allow_local: bool = False,
        resolver: Resolver = _system_resolver,
    ) -> None:
        self._profile_dir = profile_dir
        self._chrome = chrome_path or detect_chrome()
        self._headless = headless
        self._upload_settle_ms = 300 if allow_local else UPLOAD_SETTLE_MS  # fake sites are instant
        self._allow_local = allow_local
        self._resolver = resolver
        self.guard = Guard(allow_local, resolver)
        self._pw: Playwright | None = None
        self._ctx: BrowserContext | None = None
        self._page: Page | None = None
        self._form: Locator | None = None  # the <form> that holds the fields we filled
        self._scope: Page | Frame | None = None  # where the form lives: the page or an iframe

    def __enter__(self) -> FormBrowser:
        """Start Playwright only; Chrome itself starts at the first `open`, because the address of
        the application host is pinned on its command line (see `chrome_args`)."""
        from playwright.sync_api import sync_playwright

        if self._chrome is None:
            raise BrowserError("Chrome was not found; set paths.chrome_path in config.yaml")
        self._profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = sync_playwright().start()
        return self

    def pin_for(self, url: str) -> tuple[str, str] | None:
        """(host, ip) to pin for this URL: the public IPv4 we just verified. None when pinning does
        not apply (local test hosts, IP literals, IPv6-only names)."""
        host = (urlsplit(url).hostname or "").lower()
        if self._allow_local or not host or re.fullmatch(r"[\d.:a-f]+", host):
            return None
        try:
            addrs = self._resolver(host)
        except OSError:
            return None
        v4 = [a for a in addrs if ":" not in a and is_public_address(a)]
        return (host, v4[0]) if v4 and all(is_public_address(a) for a in addrs) else None

    @staticmethod
    def chrome_args(pin: tuple[str, str] | None) -> list[str]:
        """Chrome's command line. `MAP host ip` makes Chrome connect to the address we verified, so
        a DNS answer that changes between our check and Chrome's lookup cannot redirect the
        application page to a private address."""
        args = ["--disable-dev-shm-usage"]
        if pin is not None:
            args.append(f"--host-resolver-rules=MAP {pin[0]} {pin[1]}")
        return args

    def _launch(self, pin: tuple[str, str] | None) -> None:
        from playwright.sync_api import Error

        assert self._pw is not None  # noqa: S101 - set by __enter__
        try:
            self._ctx = self._pw.chromium.launch_persistent_context(
                str(self._profile_dir),
                executable_path=str(self._chrome),
                headless=self._headless,
                # a visible window uses its real size so the page scrolls; a fixed 1600px-tall
                # viewport in a smaller window hides the bottom of the form and the Submit button
                viewport={"width": 1280, "height": 1600} if self._headless else None,
                accept_downloads=False,
                service_workers="block",  # a service worker could fetch around the request guard
                args=[*self.chrome_args(pin), *([] if self._headless else ["--start-maximized"])],
            )
        except Error as exc:
            raise BrowserError(
                f"could not start Chrome with profile {self._profile_dir} "
                f"(is another Chrome using it?): {str(exc)[:200]}"
            ) from exc
        self._ctx.set_default_timeout(ACTION_TIMEOUT_MS)
        self._ctx.route("**/*", self._route)
        self._ctx.route_web_socket("**/*", self._route_ws)
        self._page = self._ctx.new_page()

    def __exit__(
        self, et: type[BaseException] | None, ev: BaseException | None, tb: TracebackType | None
    ) -> None:
        try:
            if self._ctx is not None:
                self._ctx.close()
        finally:
            if self._pw is not None:
                self._pw.stop()

    def _route(self, route: Route, request: Request) -> None:
        if self.guard.allows(request.url):
            route.continue_()
        else:
            route.abort("blockedbyclient")

    def _route_ws(self, ws: WebSocketRoute) -> None:
        if self.guard.allows(ws.url):
            ws.connect_to_server()
        else:
            ws.close(code=1008, reason="blocked by the request guard")

    @property
    def page(self) -> Page:
        if self._page is None:
            raise BrowserError("browser is not started")
        return self._page

    @property
    def scope(self) -> Page | Frame:
        """The page, or the iframe that holds the application form (company career pages embed
        Greenhouse's form as `job-boards.greenhouse.io/embed/job_app`)."""
        return self._scope or self.page

    def form_fingerprint(self) -> str:
        """Cheap id of the form's shape; the same value means the cached schema still applies."""
        self._find_scope_by_controls()
        parts: list[str] = self.scope.evaluate(FINGERPRINT_JS)
        return fingerprint(parts)

    def _find_scope_by_controls(self) -> None:
        """Pick the page or iframe that holds a form (for a form we have not read yet)."""
        for attempt in range(8):
            for frame in [self.page.main_frame, *self.page.frames]:
                if _CAPTCHA_FRAME.search(frame.url):
                    continue
                try:
                    if frame.locator("form input, form textarea, form select").count() >= 2:
                        self._scope = frame
                        return
                    # some boards (Ashby) have no <form> element at all
                    if frame.locator(_BARE_CONTROLS).count() >= 3:
                        self._scope = frame
                        return
                except Exception:  # noqa: BLE001, S112 - a frame that is navigating away
                    continue
            if attempt < 7:
                self.page.wait_for_timeout(1000)
        self._scope = None

    def agent_surface(self, allowed: list[str]) -> Any:
        """The numbered-controls surface for the agent fallback (see applypilot.agent)."""
        from applypilot.agent.surface import PlaywrightSurface

        self._find_scope_by_controls()
        return PlaywrightSurface(self.page, self._scope, allowed)

    def read_form_schema(self, ats: str, board: str, job_id: str) -> FormSchema:
        """Read the open page's form (read-only: no typing, no clicks, no submit)."""
        self.check_blockers()
        self._find_scope_by_controls()
        if self._scope is None:
            raise Blocked("unexpected", "no application form was found on the page to read")
        controls = self.scope.evaluate(READ_JS)
        schema = schema_from_controls(controls, ats, board, job_id)
        if not schema.fields:
            raise Blocked("unexpected", "the form on the page could not be parsed")
        return schema

    # ---- used by the handoff panel (the visible Chrome you are working in) ----------------------

    def fill_one(self, f: PlannedField, value: str) -> str:
        """Put one answer into one field of the open page and return what the page now shows."""
        if self._scope is None:
            self._find_scope_by_controls()
        planned = f.model_copy(update={"value": value})
        loc = self._locate(planned) if self._scope is not None else None
        if loc is None:
            raise ValueError("this field was not found on the page")
        self._fill_with_retry(loc, planned, None)
        if planned.type == "file":  # upload widgets swap the input for the file name a moment later
            self.page.wait_for_timeout(800)
            loc = self._locate(planned)
        return self._read(loc, planned) if loc is not None else self._read_file(planned, None)

    def page_controls(self) -> list[dict[str, Any]]:
        """The controls on the page right now (for a re-scan after the page changed)."""
        self._find_scope_by_controls()
        if self._scope is None:
            return []
        return list(self.scope.evaluate(READ_JS))

    def looks_confirmed(self) -> bool:
        with contextlib.suppress(Exception):
            return bool(_CONFIRM_TEXT.search(self._body_text(2000)))
        return False

    def _find_scope(self, fields: list[PlannedField]) -> None:
        """Pick the page or iframe that holds the form's fields; wait a while for a late iframe."""
        probe = [f for f in fields if not f.blank][:8] or fields[:8]
        for attempt in range(8):
            for frame in [self.page.main_frame, *self.page.frames]:
                if any(self._locate_in(frame, f) is not None for f in probe):
                    self._scope = frame
                    return
            if attempt < 7:
                self.page.wait_for_timeout(1000)
        self._scope = None

    def _decline_cookies(self) -> None:
        """A cookie banner gets the most private answer: reject everything that is not essential."""
        for sel in ("#onetrust-reject-all-handler", 'button:has-text("Reject all")'):
            btn = self.page.locator(sel)
            if btn.count() >= 1 and btn.first.is_visible():
                btn.first.click()
                self.page.wait_for_timeout(300)
                return

    # ---- navigation and stop conditions -------------------------------------------------------

    def open(self, url: str) -> None:
        from playwright.sync_api import Error

        parts = urlsplit(url)
        if not self.guard.allows(url):
            raise Blocked("blocked", f"refused: {parts.hostname} is not a public address")
        if self._ctx is None:
            self._launch(self.pin_for(url))
        try:
            resp = self.page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        except Error as exc:
            if self.guard.blocked:
                raise Blocked(
                    "blocked",
                    f"the page redirected to a non-public address ({self.guard.blocked[0]})",
                ) from exc
            raise Blocked("unexpected", f"the page did not load: {str(exc)[:160]}") from exc
        status = resp.status if resp is not None else 0
        self._scope = None
        if status in (401, 403, 429, 451, 503):
            raise Blocked("blocked", f"the site refused the request (HTTP {status})")
        if status in (404, 410):
            raise Blocked("closed", f"posting not found (HTTP {status})")
        self._decline_cookies()
        self.check_blockers()

    def final_url(self) -> str:
        return self.page.url

    def check_blockers(self) -> None:
        page = self.page
        text = page.inner_text("body", timeout=ACTION_TIMEOUT_MS)[:20000]
        kind = page.evaluate(_CAPTCHA_JS)
        if kind:
            raise Blocked(
                "captcha", f"a captcha challenge is showing ({kind}); I do not solve those"
            )
        if _BLOCK_TEXT.search(text):
            raise Blocked("blocked", "the site is blocking automated visitors")
        if page.evaluate(_LOGIN_JS):
            raise Blocked("login", "the page asks for a login; I do not sign in")
        if re.search(r"/(log-?in|sign-?in|sso)\b", urlsplit(page.url).path, re.I):
            raise Blocked("login", "the page redirected to a login page; I do not sign in")
        if _CLOSED_TEXT.search(text[:4000]):
            raise Blocked("closed", "the page says the job is closed or not found")

    # ---- locating and filling -----------------------------------------------------------------

    def _locate(self, f: PlannedField) -> Locator | None:
        return self._locate_in(self.scope, f)

    def _locate_in(self, scope: Page | Frame, f: PlannedField) -> Locator | None:
        selectors: list[str] = []
        if _SAFE_NAME.match(f.name):
            selectors = [
                f'[id="{f.name}"]',
                f'[name="{f.name}"]',
                f'[name="job_application[{f.name}]"]',
            ]
            if f.name in _ALIASES:  # the API's name and the page's id differ (seen live)
                selectors.append(f'[id="{_ALIASES[f.name]}"]')
        if _SAFE_NAME.match(f.name):  # Ashby yes/no buttons: the hidden checkbox shares the name
            yes_no = scope.locator(
                f'[data-field-path="{f.name}"] .ashby-application-form-input-yesno'
            )
            if yes_no.count() == 1:
                return yes_no
        for sel in selectors:
            loc = scope.locator(sel)
            if loc.count() >= 1:
                return loc.first
        if _SAFE_NAME.match(
            f.name
        ):  # Ashby: every question sits in an entry keyed by its field path
            entry = scope.locator(f'[data-field-path="{f.name}"]')
            if entry.count() == 1:
                inner = entry.locator("input:not([type=hidden]), select, textarea")
                if inner.count() >= 1:
                    return inner.first
        if f.label.strip():
            loc = scope.get_by_label(f.label.strip(), exact=True)
            if loc.count() == 1:
                return loc.first
            # Lever: the question text is a div inside the question block, not a <label for>
            text = re.compile(rf"^\s*{re.escape(f.label.strip())}\s*\*?\s*$")
            blocks = scope.locator(".application-question").filter(
                has=scope.locator(".application-label", has_text=text)
            )
            if blocks.count() == 1:
                inner = blocks.locator("input:not([type=hidden]), select, textarea")
                if inner.count() == 1:
                    return inner.first
        return None

    def _reveal_form(self, fields: list[PlannedField]) -> None:
        """Some boards show the form only after an 'Apply' link. Click one in-page link or plain
        button, once, if no field is there. Never a submit control, never anything inside a form
        (that would send an application before approval), never 'Apply with <provider>'."""
        if any(self._locate(f) is not None for f in fields[:6]):
            return
        for sel in (
            'a[href="#app"]',
            'a[href^="#"]:has-text("Apply")',
            'button[type="button"]:has-text("Apply")',
        ):
            cands = self.page.locator(sel)
            for i in range(min(cands.count(), 5)):
                el = cands.nth(i)
                text = (el.inner_text() or "").strip()
                if (
                    el.is_visible()
                    and not _OAUTH_LABEL.search(text)
                    and not el.evaluate("e => !!e.closest('form') || e.type === 'submit'")
                ):
                    el.click()
                    self.page.wait_for_timeout(500)
                    return

    def fill(self, fields: list[PlannedField], resume_path: Path | None) -> FillReport:
        from playwright.sync_api import Error

        self.check_blockers()
        self._find_scope(fields)
        self._reveal_form(fields)
        if self._scope is None:
            self._find_scope(fields)  # the form may only exist after the reveal click
        report = FillReport()
        located = 0
        self._form = None
        # Uploads go FIRST. Greenhouse parses an uploaded resume and re-fills name, email and phone
        # from it (first live run: the typed names were gone and the phone had been reformatted), so
        # everything typed after the upload settles is what stays.
        ordered = sorted(fields, key=lambda x: 0 if x.type == "file" and not x.blank else 1)
        for f in ordered:
            loc = self._locate(f)
            if loc is None:
                report.missing.append(f.name)
                continue
            located += 1
            # the form is found through a field the page keeps (an upload input can be replaced)
            if self._form is None and not f.blank and f.type != "file":
                self._form = loc.locator("xpath=ancestor::form[1]")
                if (
                    self._form.count() == 0
                ):  # no <form>: the nearest block that holds a submit button
                    self._form = loc.locator(
                        "xpath=ancestor::*[.//button[contains(translate(normalize-space(.), "
                        "'SUBMIT', 'submit'), 'submit')]][1]"
                    )
            try:
                if (
                    not f.blank and f.source != "page"
                ):  # "page": the page filled it, we only read it
                    self._fill_with_retry(loc, f, resume_path)
                    if f.type == "file":
                        self.page.wait_for_timeout(self._upload_settle_ms)
                # every located field is read back, planned-blank ones too: a page default,
                # browser autofill or a pre-ticked box would be sent without anyone approving it
                report.observed[f.name] = self._read(loc, f)
            except (Error, ValueError) as exc:
                report.failed[f.name] = str(exc).splitlines()[0][:160]
        if fields and located == 0:
            raise Blocked("unexpected", "the application form was not found on the page")
        self._final_read(fields, report)
        report.unplanned = self._unplanned(fields)
        self.check_blockers()  # a challenge can appear after the form is touched
        return report

    def _final_read(self, fields: list[PlannedField], report: FillReport) -> None:
        """Read every located field again after ALL of them were touched. A page can re-render and
        clear or reformat earlier fields (the first live run showed names that read back as filled
        but were empty in the screenshot), so only this last read is what the page holds."""
        from playwright.sync_api import Error

        self.page.wait_for_timeout(1200)
        for f in fields:
            if f.name in report.missing or f.name in report.failed:
                continue
            loc = self._locate(f)
            if f.type == "file":
                report.observed[f.name] = self._read_file(f, loc)
                continue
            if loc is None:
                report.missing.append(f.name)
                report.observed.pop(f.name, None)
                continue
            try:
                report.observed[f.name] = self._read(loc, f)
            except Error as exc:
                report.failed[f.name] = str(exc).splitlines()[0][:160]

    def _unplanned(self, fields: list[PlannedField]) -> list[dict[str, str]]:
        """Required controls on the page that no planned field covers (the real forms have some the
        API does not list, for example the phone's `country`). They are reported, never guessed."""
        known = {f.name for f in fields} | {_ALIASES[f.name] for f in fields if f.name in _ALIASES}
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        try:
            controls: list[dict[str, Any]] = self.scope.evaluate(_CONTROLS_JS)
        except Exception:  # noqa: BLE001 - a page that is navigating just reports nothing
            return out
        for c in controls:
            key = str(c["id"] or c["name"])
            covered = {c["id"], c["name"], re.sub(r"_\d+$", "", str(c["id"]))} & known
            if covered or not c["required"] or c["type"] in ("file", "radio", "checkbox"):
                continue
            if key not in seen:
                seen.add(key)
                out.append(
                    {
                        "name": key,
                        "label": str(c["label"] or key).rstrip("* ").strip(),
                        "shown": str(c.get("shown") or ""),
                    }
                )
        return out

    def _fill_with_retry(self, loc: Locator, f: PlannedField, resume_path: Path | None) -> None:
        """One more try when the page was merely slow (a Playwright timeout), never on a refusal."""
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        try:
            self._fill_one(loc, f, resume_path)
        except PlaywrightTimeout:
            self.page.wait_for_timeout(1500)
            self._fill_one(loc, f, resume_path)

    def _kind(self, loc: Locator) -> str:
        info: dict[str, Any] = loc.evaluate(
            "el => ({tag: el.tagName.toLowerCase(), type: (el.type || '').toLowerCase(), "
            "role: (el.getAttribute('role') || '').toLowerCase(), "
            "yesno: el.classList.contains('ashby-application-form-input-yesno')})"
        )
        if info.get("yesno"):
            return "yesno"
        if info["tag"] == "select":
            return "select"
        if info["type"] == "file":
            return "file"
        if info["role"] == "combobox" or info["type"] == "search":
            return "combobox"
        if info["type"] in ("checkbox", "radio"):
            return "choice"
        return "text"

    def _fill_one(self, loc: Locator, f: PlannedField, resume_path: Path | None) -> None:
        value = f.value or ""
        kind = self._kind(loc)
        if f.type == "file":
            path = Path(f.upload) if f.upload else resume_path
            if path is None or not path.exists():
                raise ValueError("no file to upload")
            loc.set_input_files(str(path))
        elif kind == "select":
            wanted = (
                [v.strip() for v in value.split(";") if v.strip()]
                if f.type == "multi_select"
                else [value]
            )
            try:
                loc.select_option(label=wanted)
            except Exception:  # noqa: BLE001 - fall back to the option values
                loc.select_option(
                    value=[next((o.value for o in f.options if o.label == w), w) for w in wanted]
                )
        elif kind == "combobox":
            for part in (
                [v.strip() for v in value.split(";") if v.strip()]
                if f.type == "multi_select"
                else [value]
            ):
                self._fill_combobox(loc, part, location=f.name in _LOCATION_NAMES)
        elif kind == "choice":
            self._fill_choice(loc, f, value)
        elif kind == "yesno":
            want = value.strip().lower()
            if want not in ("yes", "no"):
                raise ValueError(f"a yes/no question cannot take {value!r}")
            loc.locator(f'button[data-option="{want}"]').click()
        elif "location-input" in (loc.get_attribute("class") or ""):
            self._fill_lever_location(loc, value)
        else:
            loc.fill(value)

    def _fill_lever_location(self, loc: Locator, value: str) -> None:
        """Lever's location box: type the city, wait for its suggestion list, click the first one
        that starts with the city and holds every word of the answer (ISO country codes read as the
        country). Nothing else is ever picked."""
        loc.click()
        loc.fill("")
        self.page.keyboard.type(value.split(",")[0].strip()[:40], delay=40)
        options = self.scope.locator(".dropdown-location:visible")
        for _ in range(16):
            self.page.wait_for_timeout(250)
            if options.count() > 0:
                break
        want = [w for w in place_words(value) if w != "india"] or place_words(value)
        for i in range(options.count()):
            got = place_words(options.nth(i).inner_text())
            if got[:1] == want[:1] and set(want) <= set(got):
                options.nth(i).click()
                self.page.wait_for_timeout(300)
                return
        raise ValueError(f"no location suggestion matches {value!r}")

    def _fill_choice(self, loc: Locator, f: PlannedField, value: str) -> None:
        """Radio or checkbox group: tick exactly the options whose own label equals the answer(s),
        and untick the rest. An answer that is not one of the group's labels is refused."""
        groups: list[dict[str, Any]] = loc.evaluate(_GROUP_JS)
        names = [norm(g["label"]) for g in groups]
        wanted = (
            [v.strip() for v in value.split(";") if v.strip()]
            if f.type == "multi_select"
            else [value]
        )
        picks: list[int] = []
        for w in wanted:
            hits = [i for i, n in enumerate(names) if n == norm(w)]
            if len(hits) != 1:
                raise ValueError(f"no single option labelled {w!r} in the group")
            picks.append(hits[0])
        loc.evaluate(_SET_GROUP_JS, picks)

    def _fill_combobox(self, loc: Locator, value: str, location: bool = False) -> None:
        """react-select as the real Greenhouse forms use it: focus, ArrowDown opens the menu, typing
        filters it (location boxes fetch suggestions, so wait for them), then click the ONE option
        whose text equals the answer. A location box takes the first suggestion that starts with
        the answer ("Gurugram" -> "Gurugram, Haryana, India"); nothing else is ever guessed."""
        city = value.split(",")[0].strip()
        spellings = [city, other_spelling(city) or ""] if location else [value]
        for attempt, typed in enumerate(t for t in spellings if t):
            loc.click()
            loc.focus()
            if attempt:
                self.page.keyboard.press("ControlOrMeta+A")
                self.page.keyboard.press("Backspace")
            self.page.keyboard.press("ArrowDown")
            self.page.keyboard.type(typed[:40], delay=25)
            options = self.scope.locator('[role="option"]:visible')
            for _ in range(16):  # up to 4 s for async suggestions
                self.page.wait_for_timeout(250)
                if options.count() > 0:
                    break
            exact = options.filter(has_text=re.compile(rf"^\s*{re.escape(value)}\s*$"))
            if exact.count() == 1:  # one exact match only; never a partial or ambiguous pick
                exact.first.click()
                return
            if location:  # first suggestion that starts like the answer and holds all its words
                want = place_words(value)
                for i in range(options.count()):
                    got = place_words(options.nth(i).inner_text())
                    if got[:1] == want[:1] and set(want) <= set(got):
                        options.nth(i).click()
                        return
        raise ValueError(f"no single dropdown option named {value!r}")

    def _read_file(self, f: PlannedField, loc: Locator | None) -> str:
        """The uploaded file's name. After an upload the real page removes the file input and shows
        the name in a widget, so a missing input is not an error: look for the name on the page."""
        if loc is not None and loc.count() > 0:
            with contextlib.suppress(Exception):
                name = str(
                    loc.evaluate(
                        "el => (el.files && el.files[0]) ? el.files[0].name : ''", timeout=3000
                    )
                )
                if name:
                    return name
        want = Path(f.value).name if f.value else ""
        if want and self.scope.get_by_text(want).count() > 0:
            return want
        return ""

    def _read(self, loc: Locator, f: PlannedField) -> str:
        if f.type == "file":
            return self._read_file(f, loc)
        kind = self._kind(loc)
        if kind == "yesno":
            return str(
                loc.evaluate(
                    "el => { const b = el.querySelector('button[aria-pressed=\"true\"]'); "
                    "return b ? b.textContent.trim() : ''; }"
                )
            )
        if kind == "choice":
            groups: list[dict[str, Any]] = loc.evaluate(_GROUP_JS)
            return "; ".join(g["label"] for g in groups if g["checked"])
        if kind == "select":
            return str(
                loc.evaluate(
                    "el => Array.from(el.selectedOptions).filter(o => o.value !== '')"
                    ".map(o => o.label).join('; ')"
                )
            )
        if kind == "combobox":
            return str(
                loc.evaluate(
                    "el => { const c = el.closest('[class*=\"select__control\"]') "
                    "|| el.closest('[class*=\"select__container\"]') "
                    "|| el.closest('[class*=\"select\"]'); "
                    "if (!c) return el.value; "
                    "const m = Array.from(c.querySelectorAll('[class*=\"multi-value__label\"]'));"
                    "if (m.length) return m.map(x => x.textContent).join('; ');"
                    "const v = c.querySelector('[class*=\"single-value\"]'); "
                    "return v ? v.textContent : el.value; }"
                )
            )
        return loc.input_value()

    def screenshot(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=str(path), full_page=True)

    def _body_text(self, timeout: int = ACTION_TIMEOUT_MS) -> str:
        """Visible text of the page and, when the form is in an iframe, of that iframe too."""
        text = self.page.inner_text("body", timeout=timeout)[:20000]
        if self._scope is not None and self._scope is not self.page.main_frame:
            with contextlib.suppress(Exception):  # the frame may be navigating away
                text += "\n" + self._scope.locator("body").inner_text(timeout=timeout)[:20000]
        return text

    def _where(self) -> str:
        """The page URL plus the form frame's URL: either one changing means navigation."""
        frame = self._scope.url if self._scope is not None else ""
        return f"{self.page.url}|{frame}"

    # ---- the final click ----------------------------------------------------------------------

    def click_submit(self) -> SubmitReport:
        """Click the form's own final control once, then look for a NEW confirmation signal.

        The control is searched only inside the form that holds the fields we filled, and a button
        such as "Apply with LinkedIn" is never chosen. A confirmation phrase that was already on
        the page before the click (a job description can say "thank you for applying") does not
        count unless the page navigated or the form went away."""
        page = self.page
        form = self._form
        if form is None or form.count() == 0:
            raise Blocked("unexpected", "the form that was filled is not on the page")
        button = None
        for sel in ("#submit_app", 'button[type="submit"]', 'input[type="submit"]', "button"):
            cands = form.locator(sel)
            for i in range(cands.count()):
                cand = cands.nth(i)
                label = (cand.inner_text() or cand.get_attribute("value") or "").strip()
                if (
                    cand.is_visible()
                    and re.search(r"submit|apply", label, re.I)
                    and not re.search(r"\bwith\b", label, re.I)
                ):
                    button = cand
                    break
            if button is not None:
                break
        if button is None:
            raise Blocked("unexpected", "the final submit control was not found")
        before_url = self._where()
        before_body = self._body_text()
        had_text = bool(_CONFIRM_TEXT.search(before_body))
        had_elem = self.scope.locator(_CONFIRM_ELEM).count() > 0
        button.click()
        waited = 0
        while waited < int(CONFIRM_WAIT_S * 1000):
            page.wait_for_timeout(500)
            waited += 500
            try:
                body = self._body_text(2000)
                url = self._where()
                form_present = form.count() > 0
                elem_now = self.scope.locator(_CONFIRM_ELEM).count() > 0
            except Exception:  # noqa: BLE001, S112 - the page may be mid-navigation
                continue
            navigated = url != before_url
            if _CONFIRM_TEXT.search(body) and (not had_text or navigated or not form_present):
                return SubmitReport(
                    clicked=True,
                    confirmed=True,
                    detail="confirmation shown",
                    final_url=url.split("|")[0],
                )
            if elem_now and (not had_elem or navigated or not form_present):
                return SubmitReport(
                    clicked=True,
                    confirmed=True,
                    detail="confirmation shown",
                    final_url=url.split("|")[0],
                )
            if navigated and re.search(r"confirm|thank|success|submitted", url, re.I):
                return SubmitReport(
                    clicked=True,
                    confirmed=True,
                    detail="confirmation page",
                    final_url=url.split("|")[0],
                )
        challenge = ""
        with contextlib.suppress(Exception):
            challenge = str(page.evaluate(_CAPTCHA_JS) or "")
        why = (
            f"a captcha challenge ({challenge}) appeared after the click, so the site did not "
            "accept it; I do not solve those: finish this one by hand on the company's page"
            if challenge
            else "no new confirmation signal within the wait"
        )
        return SubmitReport(clicked=True, confirmed=False, detail=why, final_url=page.url)


def make_browser_factory(
    profile_dir: Path,
    chrome_path: Path | None,
    headless: bool,
    allow_local: bool = False,
) -> Callable[[], FormBrowser]:
    def factory() -> FormBrowser:
        return FormBrowser(profile_dir, chrome_path, headless, allow_local)

    return factory
