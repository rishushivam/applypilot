# Assumptions log

Spec rule 5: when something is ambiguous, ask, and record every assumption. There are no pull
requests in this repo, so this file is the record. One entry per assumption: what we assumed,
why, what it touches in the spec, and how to undo it. Status is `open` until you confirm or
change it.

## Phase 1

### P1-A1: PDF text extraction prefers `pdftotext`, falls back to pypdf
- **Assumed:** resume PDFs are read with Poppler's `pdftotext` when installed. pypdf is the
  fallback and logs a warning.
- **Why:** pypdf merged words ("bookings16x", "aRedis-backed") and the parser copied them into
  the profile draft. `pdftotext` gives clean text for the real resume. Commit `e5f41cb`.
- **Spec impact:** adds a system dependency (Poppler) outside the Python lockfile. Spec 2.4
  asks for macOS, Windows and Linux. `pdftotext` exists on all three but must be installed.
- **To do:** add the install line per OS to `docs/runbook.md` and make `applypilot check`
  warn when it is missing. Until then a missing Poppler silently degrades parse quality.
- **Undo:** remove the preference in `extract_text`. Status: open.

### P1-A2: skills in your own skills section are kept as `listed`
- **Assumed:** a skill named in the resume's skills section but not tied to a role is kept in
  the profile with `listed: true` and no experience link. Before, such skills were dropped.
  A skill that does not appear in the resume text is still excluded. Commit `e5f41cb`.
- **Why:** dropping them lost real, self-declared skills and made the scorer under-rate
  skills fit.
- **Spec impact:** spec 7.1 says skills are each linked to experience ids, and Phase 0 task
  0.10 tested "skills must reference real experiences". That invariant is relaxed to "linked
  or listed" (`profile/schema.py`, `Skill._linked`).
- **Rule to enforce in Phase 2:** the provenance checker may let a `listed` skill appear in
  the skills section, but a resume bullet must never claim hands-on use of it, because
  there is no source bullet to cite. Add that as a test before tailoring ships.
- **Undo:** make `listed` invalid again; the parser then asks you to link the skill. Status:
  open, needs your confirmation.

### P1-A3: JSON logs go to `data/logs/applypilot.jsonl`, not the terminal
- **Assumed:** structured logs are written to a file so CLI output stays readable. Commit
  `2905c5d`.
- **Why:** the JSON log lines flooded the terminal during `score` and `daily`.
- **Spec impact:** none on rule 9.9 (no secrets or full profile text in logs; redaction is
  unchanged). The file sits under gitignored `data/`. There is no rotation until Phase 7.
- **Caveat:** the file was empty at review time because the live scoring run happened before
  this change. Run `applypilot score --limit 1` and confirm a `decision` line with backend,
  model, latency, cost and confidence appears (spec 8.3).
- **Undo:** point logging back at stderr. Status: open.

### P1-A4: `data/targets.yaml` is a smoke-test copy with guessed roles
- **Assumed:** to prove the pipeline works live, `data/targets.yaml` was created from the
  template with roles `software engineer`, `backend engineer`, `engineer`, guessed from the
  resume. It keeps the three template boards (Stripe, Spotify, Ashby). Locations,
  seniority, excluded lists and dealbreakers are empty.
- **Consequences to know:**
  - The 876 jobs, the 191 that passed the filter and the 12 scored jobs come from those
    template boards, not from your real targets.
  - With no locations set, your location preferences are not applied at all.
  - `data/labels/to_label.csv` (50 jobs) was sampled from this set, so labels given now
    would measure the wrong thing.
- **To do (yours):** put your real companies, roles, locations and dealbreakers in
  `data/targets.yaml`, then run `applypilot eval sample --force` before labeling.
- Status: open, blocks the Phase 1 acceptance measurement.

### Recorded elsewhere, listed here for completeness
These are already documented in `docs/`; they are assumptions until the eval or a vendor
confirms them.
- Score and map tiers use `openai/gpt-oss-20b`, the others `openai/gpt-oss-120b`, because
  `llama-3.1-8b-instant` returned 404 on this Groq account. Neither model has passed a tier
  eval yet (spec 8.1). `docs/groq.md`.
- Groq structured output uses `json_schema` with `strict: false` and `reasoning_effort: low`
  on the cheap tiers, from a small live smoke test. `docs/groq.md`.
- `FallbackDecisionClient` is our own implementation because no open-source System One
  adapter was found. `docs/jev.md`.
- Decision state is capped at 24,000 tokens on the basis of a 32k Jev context. Gateway request
  formats are unverified and no Jev call has been made live. `docs/jev.md`.
- Groq free-tier limits are now verified from live headers: 200K tokens/day, 1,000 requests/day and
  8K tokens/minute per model per organization, so about 80 jobs a day. `docs/groq.md`.
- Spend cap $2 a day, score threshold 70, application cap 15 a day: your answers, kept as
  config values.

## Step 1.8 (2026-10-25)

### P1-A6: the only acceptance-relevant eval so far ran on gpt-oss-120b, partially
- **Assumed / recorded:** Run A scored 28 of 50 jobs on `openai/gpt-oss-120b` (not the 20b score-tier model in the
  preset) before Groq's 200K tokens/day cap stopped it. Its row in `docs/eval_results.md` is partial and is not an
  acceptance result. Nothing was scored on `gpt-oss-20b` in an eval.
- Status: open until a full run exists on the model actually configured.

### P1-A7: Gemini preset models
- **Assumed:** `config.gemini.example.yaml` points every tier at `gemini-3.5-flash-lite`, the only Gemini model
  live-tested here. `gemini-2.5-flash-lite` returned 404 for a new account; 2.5 models in general are assumed
  unavailable to new users. `gemini-3.8-flash` was too slow in a probe. No Gemini model has passed a tier eval, and
  tailor/agent/parse on it are untested. `requests_per_minute: 10` in the preset is a guess for the free tier.
- Privacy: free-tier Gemini may use content to improve Google products; a billing-linked key is assumed for real data.
- Status: open. `docs/gemini.md`.

### P1-A8: the active targets file was switched
- **Done:** `data/targets.yaml` now holds the 12 India-hiring boards from `targets.proposed.yaml` (the old template
  file is saved as `targets.backup-20261025.yaml`). Seniority junior/mid/senior; excluded keywords clearance, unpaid.
- **Deviation from the brief, on purpose:** "intern", "new grad" and "early career" are in the new
  `excluded_title_keywords` (title only), not in `excluded_keywords` (title and description). Measured on 90 jobs that
  passed role and seniority: description-wide matching dropped 4 extra jobs, including Stripe "Backend/API Engineer,
  Money as a Service" (its text says "if you are an intern or new grad, do not apply here") and the "Early Career"
  roles, while title-only still removes every "New Grad" title. "Early career" was added because those titles
  otherwise count as junior and pass.
- **Consequence:** the 50-job label set (`to_label.csv`) came from the template boards, not these targets. The next
  label set should come from `eval sample --from-scores` after `discover` and `score` on the real targets.
- Status: open until the user confirms the title-only choice.

### P1-A9: acceptance amendment (A2 superseded by A3)
- `docs/spec_amendments.md` A2 (lift >= 2x) could never pass at a 68% base rate (best possible lift 1.47x). **A3** replaces
  its lift test: R-precision >= 70% AND at least 10 points above the base rate, on >= 25 yes labels. It drives the verdict
  line and exit code 3 of `eval run`. Phase 1 acceptance is waived by the user and does not block Phase 2.
- Status: open (A3 awaits the user's explicit approval; fixed from pool arithmetic, not tuned to pass).

## Resolved
- Spec open question "Ashby's submit endpoint usable by third parties": no. See
  `docs/spec_amendments.md` A1.

## Phase 2 (tailoring)
### P2-A1: offline mode is a supported no-model path
- `tailor --offline` ranks bullets by keyword overlap. It is a fallback and a free dry run, not the quality target.
- Status: open until the user confirms.

### P2-A2: hands-on skills only in prose
- The summary names only skills whose level is not `listed`. Listed skills may appear in the Skills section only.
- Status: open.

### P2-A3: 2-page cap, dropping bullets only as a last resort
- Fit tries scale 1.0 to 0.85 first and then drops last bullets, keeping at least 1 per role.
- Status: open.

### P2-A4: live tailoring evaluation needs an explicit "go live"
- `tailor-eval --live` spends real money, so it was not run. Gate 3 is deferred.
- Status: open.

## Content and scorer changes (2026-10-25)
### P2-A1: summary variants are drafts written from the user's resume facts
Assumed: role-specific summaries built only from facts already in the saved profile are acceptable once the user reviews them.
Guard: the provenance checker must accept each one (numbers, tools, employers must exist in the profile). Edit or delete them in
`data/resume_extras.yaml`. Status: open, needs the user's review of the wording.
### P2-A2: the user's own text may name `listed` skills
`docs/phase2_requirements.md` bans claiming a `listed` skill in prose. For text the user wrote (summary variants) that one rule is
relaxed (Java, Kafka, AWS appear in the user's own summary); every other provenance check still applies. Model-written text is
unchanged: still banned. Status: open, confirm.
### P1-A5: scorer weights and title exclusions are inferred from 50 noisy labels
See docs/scoring.md. Weights 0.8/0.0/0.2 and 13 title exclusions (AI-product, security, test, architecture, growth, PM, mobile,
ML) come from the user's v2 labels and are reversible config. Status: open, confirm the AI-title exclusion in particular:
the user has MCP/LLM experience but labeled every AI-framework or agentic title a "no".

## Phase 3 (apply)
### P3-A1: a required file we do not have makes the job `manual`
A required cover letter (or any unsupported required control) ends the job as `manual` instead of going to review: nothing typed in review can supply a file.
Undo: allow a "no file" decision at review. Status: open.
### P3-A2: consent questions are never answered for you
Opt-in, privacy-notice, "I agree" and recording-consent questions are sensitive; no model, memory or fixed answer fills them, and a consent box is never ticked by the filler (step 3.5: not even from `extra.consent`). Only your `review --set` can. Status: open, confirm.
### P3-A3 (closed in step 3.5): unanswered demographic keys stay blank and red; a key set to "decline" picks the decline option
Decided by the user's step-3.5 instruction. `applypilot check` now says exactly that. The original text follows.
### P3-A3 (original): unanswered demographic keys stay blank and red
`applypilot check` says unanswered optional demographic keys are "treated as decline". The filler follows the Phase 3 rule instead (sensitive and missing: blank and red); a required EEO question then blocks approval until you answer it. Decision for you: select the form's own "decline" option when the key is blank (one-line change in `Mapper._from_fixed`), or fill the keys in fixed_answers.yaml. Status: open, needs your decision.
### P3-A4: the daily cap counts attempts, not confirmed submissions
Every `approved -> submitting` counts, whatever happened next. Status: open.
### P3-A5: unconfirmed means "check the site", and blocks a second attempt
`submitted_unconfirmed`, `needs_attention` after a click, and `in_flight` all block `apply`/`submit` for that job until you act. Status: open.
### P3-A6: acceptance measured on simulated pages
The 24-form acceptance uses real public question sets rendered by a fake board; the real DOM is not verified (go live). Status: open.

### P3-A7: country detection for work-authorization yes/no is a built-in list of about 45 countries
A question naming a country outside the list (and a job location likewise) cannot be answered by `authorized_countries`: the field stays blank and red. Add countries in `apply/yesno.py`. Status: open.
### P3-A8: review time is "first package shown to approve or skip"
Time spent thinking before the first `review` is not counted, and a package looked at, left, and approved a day later counts the whole gap. Status: open.
### P3-A9: the pilot cap counts attempts, default 3
Changed from 15 by the step-3.5 instruction; your own config.yaml keeps its value until you edit it. Status: open.

## Phase 4 (web, worker, Telegram)
### P4-A1: Telegram approves, the web app sends
An Approve button moves the job to `approved`; the Send button on the web page (with its own confirmations) queues the submit. Say if you want Send in Telegram too. Status: open.
### P4-A2: the session lasts 12 hours and the login limit is 5 failures per 15 minutes
Configurable under `web:`. Status: open.
### P4-A3 (superseded by P4-A4): phone access through `tailscale serve`
Put on hold by the user.
### P4-A4: Tailscale deferred by the user; web app is local-only; phone approvals via Telegram only
The app binds loopback only, cookies are not `Secure` on plain http://localhost, Telegram messages say where to edit on the Mac, and no checklist, preflight check or default mentions Tailscale. The optional code stays, off by default. Status: closed (user decision).
### P4-A5: the alert thresholds
Worker silent 180 s, no discovery for 30 h. Status: open.
### P4-A6: icons are generated placeholders
A blue circle with a check mark, made by code. Replace `web/static/icon-*.png` if you want your own. Status: open.
### P4-A7: a reject now needs a score 20+ points below the threshold
`scoring.reject_gap: 20`. Closer scores stay `scored` for a human, and a skip is recoverable (`unskip`, `rescore`). Status: open, confirm the 20.
