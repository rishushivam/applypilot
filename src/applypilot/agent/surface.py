"""The browser surface the agent drives: a numbered snapshot of the page's controls and five safe verbs.

Refs are `data-ap-ref` attributes set by the snapshot. The surface refuses, on its own and again at
click time in the page, anything that would submit the form, whatever the loop was told.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from applypilot.agent.actions import Element, host_allowed, is_submit_like

if TYPE_CHECKING:
    from playwright.sync_api import Frame, Page

SNAPSHOT_JS = """() => {
  const vis = (e) => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const clean = (t) => (t || '').replace(/\\s+/g, ' ').trim().slice(0, 140);
  const labelOf = (e) => (e.labels && e.labels[0] ? e.labels[0].innerText : '')
    || e.getAttribute('aria-label') || (e.closest('label') ? e.closest('label').innerText : '')
    || e.getAttribute('placeholder') || e.innerText || e.value || '';
  const out = []; let n = 0;
  for (const e of document.querySelectorAll('input, select, textarea, button, a[href], [role=button]')) {
    const t = (e.type || '').toLowerCase();
    if (['hidden'].includes(t)) continue;
    if (!vis(e) && t !== 'file') continue;
    const tag = e.tagName.toLowerCase();
    let kind = 'text';
    if (tag === 'select') kind = 'select'; else if (tag === 'textarea') kind = 'textarea';
    else if (t === 'file') kind = 'file'; else if (t === 'checkbox') kind = 'checkbox'; else if (t === 'radio') kind = 'radio';
    else if (tag === 'button' || t === 'submit' || t === 'button' || e.getAttribute('role') === 'button') kind = 'button';
    else if (tag === 'a') kind = 'link';
    const ref = 'r' + (++n); e.setAttribute('data-ap-ref', ref);
    const label = clean(labelOf(e));
    out.push({ref, tag, kind, label, name: e.name || e.id || '',
      required: !!(e.required || e.getAttribute('aria-required') === 'true' || /[*]\\s*$/.test(label)),
      options: tag === 'select' ? Array.from(e.options).filter(o => o.value !== '').map(o => clean(o.textContent)) : [],
      filled: kind === 'select' ? e.selectedIndex > 0 : (kind === 'checkbox' || kind === 'radio') ? e.checked : !!e.value,
      submit_like: t === 'submit' || (tag === 'button' && !e.getAttribute('type') && !!e.closest('form'))});
  }
  return out;
}"""

SUBMIT_GUARD_JS = """e => e.type === 'submit' || (e.tagName === 'BUTTON' && !e.getAttribute('type') && !!e.closest('form'))
  || /\\b(submit|send application|apply now|finish|confirm)\\b/i.test((e.innerText || e.value || ''))"""


class AgentSurfaceError(RuntimeError):
    pass


class PlaywrightSurface:
    """Wraps the FormBrowser's page. `allowed` is the host allow-list: leaving it ends the run."""

    def __init__(self, page: Page, scope: Page | Frame | None, allowed: list[str]) -> None:
        self._page = page
        self._scope = scope or page
        self._allowed = allowed
        self.names: dict[str, str] = {}  # ref -> field name, filled by snapshot()

    @property
    def url(self) -> str:
        return str(self._page.url)

    def left_domain(self) -> bool:
        return not host_allowed(self.url, self._allowed)

    def snapshot(self) -> list[Element]:
        raw: list[dict[str, Any]] = self._scope.evaluate(SNAPSHOT_JS)
        self.names = {r["ref"]: r["name"] for r in raw}
        return [Element.model_validate({k: v for k, v in r.items() if k != "name"}) for r in raw]

    def _loc(self, ref: str) -> Any:
        return self._scope.locator(f'[data-ap-ref="{ref}"]').first

    def fill(self, ref: str, text: str) -> None:
        self._loc(ref).fill(text)

    def select(self, ref: str, option: str) -> None:
        self._loc(ref).select_option(label=option)

    def upload(self, ref: str, path: Path) -> None:
        self._loc(ref).set_input_files(str(path))

    def click(self, ref: str, el: Element) -> None:
        if is_submit_like(el) or self._loc(ref).evaluate(SUBMIT_GUARD_JS):  # again, in the page
            raise AgentSurfaceError("refused: that control sends the application")
        self._loc(ref).click()
        self._page.wait_for_timeout(600)

    def scroll(self, direction: str) -> None:
        self._page.mouse.wheel(0, 700 if direction == "down" else -700)
        self._page.wait_for_timeout(300)
