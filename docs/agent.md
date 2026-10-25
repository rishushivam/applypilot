# Agent fallback (Phase 6)

For forms none of the readers understand. OFF by default (`agent.enabled: false`); needs
`agent.allowed_hosts` listing each host it may touch; used with `apply <job> --agent`.

## How it works
- The page is turned into a numbered accessibility snapshot (`agent/surface.py`). The model sees numbered
  elements and the NAMES of values it may use (e.g. `full_name`, `resume`), never the values.
- One action per step: click, fill, select, upload, scroll, done, give_up. Code (`agent/actions.py`
  `check_action`) validates each: element exists, key exists, host allowed, no submit-like click (refused in
  code and again in the page's JS), no downloads. Values are supplied by code from the profile/FixedAnswers.
- Caps: 25 steps, a per-job input-token budget (`agent.max_input_tokens`, default 60000); at the cap the job
  goes to `manual`.
- The result is converted to the same review package (source `agent`, flag yellow at best) and goes through
  the same approval hash and `submit()` path. The agent can never submit.
- Single-page replay: the apply URL is stored as the agent's final page.

## Framework comparison (decision record)
The brief asked to compare against one ready framework on 10 sample pages. NOT executed: it needs live model
calls and 10 real pages, and the instruction was to finish development first. Decision for now: keep the small
in-house loop (it is ~400 lines, fully policed by code, and every refusal is tested). Revisit when 10 real
unknown-form pages exist: run both, record success rate, cost per job and refusals here, then decide.

## Status
Tests written, not run. Never run live.
