# Spec amendments

Amends: ApplyPilot Engineering Spec and Build Plan v1.0 (October 24, 2026) plus section 8.3.
Each amendment gives the section it replaces and the replacement text. Where this file and the
spec disagree, this file wins.

## A1 (2026-10-25): Lever and Ashby forms are read in the browser

### Why
Phase 1 verified the public ATS docs (see `docs/ats_apis.md`):

| | Greenhouse | Lever | Ashby |
|---|---|---|---|
| List and read jobs | public, no key | public, no key | public, no key |
| Form questions via API | yes (`?questions=true`) | no | no |
| Submit via API | employer key only | employer key only | no public endpoint |

Consequences:
1. The spec's open question is answered: **Ashby's submit endpoint is not usable by third
   parties.** Lever's is not either. Every application on every ATS is submitted by driving the
   real application page in the browser. No API submit path exists or will be built.
2. Only Greenhouse can give `get_form_schema` from an API. For Lever and Ashby the schema
   has to be **read from the live page by browser automation**.

### A1.1 Replaces section 7.2, last two bullets

> * Greenhouse, Lever and Ashby have public job-board endpoints for listing and reading jobs
>   (paths in `docs/ats_apis.md`). Only Greenhouse also exposes form questions publicly.
> * `get_form_schema(ref)` returns a `FormSchema` with `source`: `api` or `browser`.
>   - Greenhouse: `source=api`, `readable=true`, from `?questions=true`.
>   - Lever and Ashby: the adapter returns `readable=false, source=api` with a note. The form
>     filler then calls `read_form_schema(page)` (A1.2) to produce `source=browser`.
> * Tests use recorded fixtures for the APIs and saved, sanitized HTML snapshots for the
>   browser reader, never live calls.

### A1.2 Adds to section 7.8 (Form filler), before Layer 1

> **Who decides what (spec 8.2 applies unchanged to the browser path).** Browser automation
> only reads and fills; choices go through `DecisionClient`, which is Jev when a key exists and
> the task is approved, and `FallbackDecisionClient` (LLM) otherwise. The rule is the same
> everywhere: the decision tier picks a key, option or level, and code supplies every value.
> - Reading the form: deterministic code over the ARIA snapshot. If code cannot parse a
>   control, Layer 3 asks `Choice` over snapshot elements; it never invents a field.
> - Which profile fact fits a field: `Choice` among profile fact keys (field mapping).
> - Dropdowns and radios: `Choice` among the field's own options, so an invented option is
>   impossible.
> - Sensitive or essay: `Noul` on top of the code classifier below, never instead of it.
> - Confidence sets green, yellow or red, using the per-backend thresholds from section 8.3.
> - Any decision failure goes to the fallback, and a fallback failure goes to
>   `needs_attention`. Nothing is guessed.
>
> **Schema discovery for ATSs without a public form API (Lever, Ashby).**
> `read_form_schema(page) -> FormSchema` runs in the same Playwright persistent context as the
> filler, on the job's real application page, read-only (no typing, no clicks except opening
> the application form, no submit).
> 1. Take the accessibility (ARIA) snapshot and read each visible control: label, input type,
>    required flag, and for selects, radios and checkboxes the option labels and values.
> 2. Build `FormField` entries and a `form_signature` (hash of ordered labels, types and
>    options). Store it with the schema in `action_cache` (this is the same signature Layer 2
>    uses, so the second application on the same form skips discovery).
> 3. **Sensitive classification is done in code, not by the ATS.** The API flagged Greenhouse
>    `compliance` questions; for browser-read forms a rule-based classifier marks a field
>    `sensitive` when its label matches work authorization, sponsorship, gender, race or
>    ethnicity, disability, veteran status, criminal history, or salary patterns. A `Noul`
>    "is this field sensitive" decision may be added on top but can only turn a field
>    sensitive, never clear it. Sensitive fields are filled only from FixedAnswers; if missing
>    they stay blank and red. A field the reader cannot classify is flagged yellow at best,
>    never filled silently.
> 4. Stop conditions apply during reading too: captcha, login wall, unexpected page or a
>    form that cannot be parsed ends the job as `manual` with a reason and drafts saved. No
>    evasion of any kind.
> 5. If the page's form signature differs from the cached one, the cache entry is replaced
>    only after the new schema validates, and the first fill after a change is flagged for
>    full review.

### A1.3 Replaces section 12, Phase 5

> Phase 5: More ATS and caching (1-2 weeks)
> [ ] `read_form_schema` for Lever and Ashby by browser automation, with sensitive-field
>     classifier and form signature
> [ ] Lever and Ashby fillers on top of the browser-read schema (no API submit; the Ashby
>     question is closed: not available to third parties)
> [ ] action_cache and field_memory with validation and invalidation
> [ ] Retries, stuck states, manual list improvements
> Acceptance:
> - Browser-read schemas for saved Lever and Ashby snapshots match the expected fields, types,
>   options and sensitive flags exactly (snapshot tests, no live sites).
> - Every sensitive field in the snapshots is classified sensitive and is never filled from
>   anything but FixedAnswers (adversarial snapshot with oddly worded compliance questions).
> - The second application on a known ATS uses near-zero tokens; cache mismatch falls back
>   safely.
> - A form that hits a captcha or login wall, or cannot be parsed, ends as manual with a
>   clear reason.
> - Dry-run fill of 10 saved Lever and 10 saved Ashby forms with no manual fixes.

### A1.4 Section 15 updates
- Under "Verify before coding", mark resolved: "Whether Ashby's submit endpoint works for
  third parties" -> **No** (verified 2026-10-25, `docs/ats_apis.md`).
- Add to "Verify before coding" (Phase 5, unverified): whether Lever or Ashby application
  pages show a captcha or login wall to an automated but non-evasive browser in practice; if
  they do, those forms stay manual and Phase 5 shrinks accordingly.
- Add a risk: Lever and Ashby form markup changes break the browser reader. Mitigation: form
  signature check, snapshot refresh process (Phase 7), fall back to manual.

### A1.5 Section 11 (Testing) addition
Form snapshots now also cover the schema reader: saved, sanitized HTML of real Lever and Ashby
application forms, served by the local test server, with the expected `FormSchema` stored next
to each snapshot. Phase 3's Greenhouse snapshots are unchanged.

### A1.6 Data model note
`FormSchema` gains `source: api | browser`. No table changes: the schema is stored in
`applications.form_schema` and `action_cache.form_signature` as today.

### What does not change
- Phase 3 (Greenhouse filler, review gate, link intake) is unaffected.
- All section 9 safety rules stand. Browser reading adds no new way to submit: `submit()`
  still requires `approved` state and a matching package hash.
- Discovery (listing jobs) stays API-based for all three ATSs.


## A2 (2026-10-25): Phase 1 acceptance metric for scoring

### Why
The original criterion (spec section 12, Phase 1) is "at least 70% of the system's top 20 labeled
yes". It is only reachable when the labeled pool has at least 14 yes labels. The first real label set
had 5 yes of 50, so the maximum possible score was 25% and the criterion could not pass or fail on
merit (`docs/phase1_results.md`). A top-20 measure also says nothing about whether the ranking beats
picking jobs at random on a pool where most jobs are a no.

### A2.1 Replaces the Phase 1 acceptance sentence

> **A2.** On a labeled pool with **at least 25 yes labels**, the scorer passes when both hold:
> 1. **R-precision >= 70%**: of the R highest-scored jobs, where R is the number of yes labels in
>    the pool, at least 70% are labeled yes.
> 2. **Lift >= 2x**: R-precision divided by the base rate (yes labels / scored jobs) is at least 2.
>
> Below 25 yes labels the verdict is "not enough data" unless the original top-20 criterion is
> reachable (at least 14 yes labels), in which case that criterion applies unchanged.
> Jobs the scorer did not score (provider limits) are not counted; a partial run is labelled
> `partial: N/M` and is not an acceptance result.

### A2.2 Reported by `applypilot eval run`
R-precision, base rate, lift, precision@10, recall@10, recall@20, and the original strict top-20,
per backend. The verdict line names which criterion applied (`A2`, `spec top-20` or
`none (too few yes labels)`). Exit code 3 only for an explicit fail.

### A2.3 Label pool
The pool must contain every job in the scored set, not only the top ones, so that the base rate is
honest (`applypilot eval sample --from-scores`). The `suggested` column in a sheet is a convenience
for the human labeler; the eval never reads it as a label.


## A3 (2026-10-25): replaces the lift test of A2

### Why
A2 required lift >= 2x. Lift is R-precision divided by the base rate, so its ceiling is 1 / base rate. On the
user's v2 labels the base rate is 68% (34 yes of 50), so **the best possible lift is 1.47x and A2 could never
pass**, however good the ranking. A threshold that cannot be met measures nothing.

### A3.1 Replaces A2.1 (A2's "at least 25 yes labels" and the 70% R-precision floor stay)
> **A3.** On a labeled pool with **at least 25 yes labels**, the scorer passes when both hold:
> 1. **R-precision >= 70%** (R = the number of yes labels in the pool; the share of yes among the R highest-scored jobs).
> 2. **R-precision beats the base rate by at least 10 percentage points** (base rate = yes labels / scored jobs).
>
> Lift (R-precision / base rate) is reported for information only. If the base rate is so high that beating it by
> 10 points is impossible (above 90%), there is no verdict. Below 25 yes labels the verdict is "not enough data"
> unless the original top-20 criterion is reachable (at least 14 yes labels).

### A3.2 Reporting
Every `eval run` result prints the **base rate and the maximum possible lift (1 / base rate)** next to R-precision,
lift and the gain in points, so a number is never read without its ceiling. The results table records the same.

### A3.3 Not tuned to pass
The thresholds above were fixed from the arithmetic of the pool, before the v2 re-measure was run. No scoring
threshold, rubric or weight was changed to meet them.

## A7 (2026-10-25): recoverable skips, reject policy, local-only web app
- Adds edges `skipped -> scored` and `skipped -> shortlisted` (user and system). `skipped` is no longer terminal.
- Auto-reject only on a triggered dealbreaker or a score at least `scoring.reject_gap` (20) below the threshold;
  closer scores are `uncertain` (state `scored`).
- `applypilot rescore` re-judges skipped jobs from saved dimension results with the current weights, no model call.
- The web app is loopback-only by default; `secure_cookies` is automatic (off on loopback). Tailscale is optional, later.

## A6 (2026-10-25): Phase 4 decisions
- Sessions, password hashing and CSRF use the standard library (scrypt, HMAC), not extra packages.
- The worker runs the CLI in a child process per task instead of calling the pipeline in-process: one code path for
  all safety checks, and a crashing browser cannot take the app down. A submit task is never retried.
- `tasks` gained `payload`, `output`, `created_at`, `started_at`, `finished_at` (migration 0004).
- The web app can queue a dry run or a live send but cannot change `dry_run`, the caps or the live confirmation.
- Telegram approves but does not send; sending is a separate, explicit web action.
- Phone access is `tailscale serve` to a loopback-only app (https); a direct Tailscale-address bind is allowed but
  needs plain-http cookies and is documented as weaker.

## A5 (2026-10-25): approved jobs can leave, and the pilot's switches
Adds two user-only edges to section 3.3: `approved -> awaiting_review` (un-approve) and `approved -> skipped`.
Adds `data/PAUSED` (emergency stop honoured by `apply`/`submit`), `data/.live_confirmed` (one-time typed
confirmation before `dry_run: false` can send) and the pilot default `daily_apply_cap: 3`. See docs/apply.md.

## A4 (2026-10-25): Phase 3 decisions (Greenhouse filler, review gate, link intake)

### A4.1 State machine: `new -> manual` (system)
Replaces the edge table in section 3.3 by adding one edge. A pasted link that no filler supports
(Lever and Ashby until Phase 5, Workday, other, unknown, EU Greenhouse, a blocked or closed page)
must end as `manual` with a reason, and it has not been tailored or filled, so the old path
(`filling -> manual`) is unreachable for it. `tests/unit/test_states.py` lists the edge.

### A4.2 What counts as "fillable" for Greenhouse
A form is filled to review only if every REQUIRED field is a text, textarea, select, multi-select or
the resume upload. A required file other than the resume (a cover letter) or an unsupported control
ends the job as `manual` with the field names (drafts kept): nothing the user types in review can
supply a file.

### A4.3 Sensitive classification is a superset of the ATS flag
Section 7.8 / A1.2 rules apply to Greenhouse too: every field label is classified in code
(`apply/sensitivity.py`), the ATS `compliance` / `demographic_questions` flag only adds to it.
Consent questions (opt-in, privacy notice, "I agree", marketing, recording) are treated as sensitive
with key `extra.consent`: they are never answered by a model or by memory.

### A4.4 Demographic questions
Greenhouse's newer `demographic_questions` block has a different shape (`answer_options`, no
`fields`); the adapter now reads it (field name `demographic_question_<id>`, unverified against the
live page, see docs/apply.md). A demographic key missing from FixedAnswers leaves the field blank and
red, as the rule says; it blocks approval only if the form marks it required.

### A4.5 Review package and approval (replaces the loose wording of section 9 for Phase 3)
The package hash covers: job id, apply URL, resume bytes (sha256), form signature, and every field's
name, type, value and source. It does not cover screenshots, notes, flags or what the page showed.
`approve` takes the hash the user saw (at least 12 hex characters), refuses on any mismatch, on a
changed resume, and on any required field that is blank or red. `submit` re-checks all of it and
re-fills the form from the stored package, compares what the page shows, and only then clicks.

### A4.6 One approval, one attempt
`approved -> submitting` is committed together with `applications.confirmation = "in_flight"` before
the click. A restart moves `submitting` to `needs_attention`; `apply` and `submit` refuse any job that
has an in-flight, unconfirmed or submitted attempt until the user has checked the company's site.

## A8. Phases 5 to 7 (built without a test or live run)
- A8.1 Lever and Ashby forms are read from the page (`form_reader`), classified by code, cached by form
  fingerprint in `action_cache`; fillers share the mapper, review package and approval hash.
- A8.2 The agent fallback (docs/agent.md) is off by default, cannot submit, and is host allow-listed.
- A8.3 Backup, log rotation, weekly summary, snapshot tools: docs/operations.md.
- A8.4 Not verified: real Lever/Ashby forms, the 10+10 snapshots, the agent live, the framework comparison,
  Telegram live, the definition-of-done run. Unit tests exist for most and have not been run since Phase 4.5.
