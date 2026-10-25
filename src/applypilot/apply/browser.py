"""Playwright driver for the application page, run in the user's dedicated Chrome profile.

It only reads, fills and (when told to) clicks the final control. It never solves or works around a
captcha, never logs in, and never follows the page off the public internet: every request the page
makes is checked against the same private-address rule as link intake. A captcha, login wall, block,
closed posting or a form it cannot find raises `Blocked`, and the job becomes `manual` with a
reason.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, Protocol
from urllib.parse import urlsplit

from pydantic import BaseModel

from applypilot.apply.mapper import norm
from applypilot.apply.models import PlannedField
from applypilot.core.paths import detect_chrome
from applypilot.discovery.base import Resolver, _system_resolver, is_public_address

if TYPE_CHECKING:
    from playwright.sync_api import (
        BrowserContext,
        Locator,
        Page,
        Playwright,
        Request,
        Route,
        WebSocketRoute,
    )

BlockKind = Literal["captcha", "login", "blocked", "closed", "unexpected"]
NAV_TIMEOUT_MS = 30_000
ACTION_TIMEOUT_MS = 8_000
CONFIRM_WAIT_S = 20.0
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.\-\[\]]{1,120}$")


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
  const items = Array.from(scope.querySelectorAll('input[type=radio], input[type=checkbox]'))
    .filter(i => i.name === el.name);
  return items.map(i => {
    const l = (i.labels && i.labels[0]) ? i.labels[0].textContent
      : (i.closest('label') ? i.closest('label').textContent
      : (i.getAttribute('aria-label') || i.value || ''));
    return {label: l.replace(/\\s+/g, ' ').trim(), checked: i.checked}; }); }"""
_SET_GROUP_JS = """(el, wanted) => {
  const scope = el.form || document;
  const items = Array.from(scope.querySelectorAll('input[type=radio], input[type=checkbox]'))
    .filter(i => i.name === el.name);
  items.forEach((i, n) => { if (i.checked !== wanted.includes(n)) { i.click(); } });
  return items.map(i => i.checked); }"""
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
        self._allow_local = allow_local
        self._resolver = resolver
        self.guard = Guard(allow_local, resolver)
        self._pw: Playwright | None = None
        self._ctx: BrowserContext | None = None
        self._page: Page | None = None
        self._form: Locator | None = None  # the <form> that holds the fields we filled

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
                viewport={"width": 1280, "height": 1600},
                accept_downloads=False,
                service_workers="block",  # a service worker could fetch around the request guard
                args=self.chrome_args(pin),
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

    # ---- navigation and stop conditions -------------------------------------------------------

    def open(self, url: str) -> None:
        from playwright.sync_api import Error

        parts = urlsplit(url)
        if not self.guard.allows(url):
            raise Blocked("blocked", f"refused: {parts.hostname} is not a public address")
        if self._ctx is None:
            self._launch(self.pin_for(url))
        try:
            resp = self.page.goto(url, wait_until="load", timeout=NAV_TIMEOUT_MS)
        except Error as exc:
            if self.guard.blocked:
                raise Blocked(
                    "blocked",
                    f"the page redirected to a non-public address ({self.guard.blocked[0]})",
                ) from exc
            raise Blocked("unexpected", f"the page did not load: {str(exc)[:160]}") from exc
        status = resp.status if resp is not None else 0
        if status in (401, 403, 429, 451, 503):
            raise Blocked("blocked", f"the site refused the request (HTTP {status})")
        if status in (404, 410):
            raise Blocked("closed", f"posting not found (HTTP {status})")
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
        page = self.page
        selectors: list[str] = []
        if _SAFE_NAME.match(f.name):
            selectors = [
                f'[id="{f.name}"]',
                f'[name="{f.name}"]',
                f'[name="job_application[{f.name}]"]',
            ]
        for sel in selectors:
            loc = page.locator(sel)
            if loc.count() >= 1:
                return loc.first
        if f.label.strip():
            loc = page.get_by_label(f.label.strip(), exact=True)
            if loc.count() == 1:
                return loc.first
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
        self._reveal_form(fields)
        report = FillReport()
        located = 0
        self._form = None
        for f in fields:
            loc = self._locate(f)
            if loc is None:
                report.missing.append(f.name)
                continue
            located += 1
            if self._form is None and not f.blank:
                self._form = loc.locator("xpath=ancestor::form[1]")
            try:
                if not f.blank:
                    self._fill_one(loc, f, resume_path)
                # every located field is read back, planned-blank ones too: a page default,
                # browser autofill or a pre-ticked box would be sent without anyone approving it
                report.observed[f.name] = self._read(loc, f)
            except (Error, ValueError) as exc:
                report.failed[f.name] = str(exc).splitlines()[0][:160]
        if fields and located == 0:
            raise Blocked("unexpected", "the application form was not found on the page")
        self.check_blockers()  # a challenge can appear after the form is touched
        return report

    def _kind(self, loc: Locator) -> str:
        info: dict[str, Any] = loc.evaluate(
            "el => ({tag: el.tagName.toLowerCase(), type: (el.type || '').toLowerCase(), "
            "role: (el.getAttribute('role') || '').toLowerCase()})"
        )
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
            if resume_path is None or not resume_path.exists():
                raise ValueError("no resume file to upload")
            loc.set_input_files(str(resume_path))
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
                self._fill_combobox(loc, part)
        elif kind == "choice":
            self._fill_choice(loc, f, value)
        else:
            loc.fill(value)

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

    def _fill_combobox(self, loc: Locator, value: str) -> None:
        loc.click()
        loc.fill(value[:40])
        # only the open menu's visible listbox items; native <option> elements are not matched
        visible = self.page.locator('[role="option"]:visible')
        exact = visible.filter(has_text=re.compile(rf"^\s*{re.escape(value)}\s*$"))
        if exact.count() == 1:  # one exact match only; never a partial or ambiguous pick
            exact.first.click()
        else:
            raise ValueError(f"no single dropdown option named {value!r}")

    def _read(self, loc: Locator, f: PlannedField) -> str:
        kind = self._kind(loc)
        if f.type == "file" or kind == "file":
            return str(loc.evaluate("el => (el.files && el.files[0]) ? el.files[0].name : ''"))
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
                    "el => { const c = el.closest('[class*=\"select\"]'); if (!c) return el.value; "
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
        for sel in ("#submit_app", 'button[type="submit"]', 'input[type="submit"]'):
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
        before_url = page.url
        before_body = page.inner_text("body", timeout=ACTION_TIMEOUT_MS)[:20000]
        had_text = bool(_CONFIRM_TEXT.search(before_body))
        had_elem = page.locator(_CONFIRM_ELEM).count() > 0
        button.click()
        waited = 0
        while waited < int(CONFIRM_WAIT_S * 1000):
            page.wait_for_timeout(500)
            waited += 500
            try:
                body = page.inner_text("body", timeout=2000)[:20000]
                url = page.url
                form_present = form.count() > 0
                elem_now = page.locator(_CONFIRM_ELEM).count() > 0
            except Exception:  # noqa: BLE001, S112 - the page may be mid-navigation
                continue
            navigated = url != before_url
            if _CONFIRM_TEXT.search(body) and (not had_text or navigated or not form_present):
                return SubmitReport(
                    clicked=True, confirmed=True, detail="confirmation shown", final_url=url
                )
            if elem_now and (not had_elem or navigated or not form_present):
                return SubmitReport(
                    clicked=True, confirmed=True, detail="confirmation shown", final_url=url
                )
            if navigated and re.search(r"confirm|thank|success|submitted", url, re.I):
                return SubmitReport(
                    clicked=True, confirmed=True, detail="confirmation page", final_url=url
                )
        return SubmitReport(
            clicked=True, confirmed=False,
            detail="no new confirmation signal within the wait", final_url=page.url,
        )  # fmt: skip


def make_browser_factory(
    profile_dir: Path,
    chrome_path: Path | None,
    headless: bool,
    allow_local: bool = False,
) -> Callable[[], FormBrowser]:
    def factory() -> FormBrowser:
        return FormBrowser(profile_dir, chrome_path, headless, allow_local)

    return factory
