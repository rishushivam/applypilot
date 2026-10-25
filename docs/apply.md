# Applying (Phase 3): link intake, Greenhouse filler, review gate

```
applypilot apply <link or job id>   intake -> advisory score -> tailor -> fill -> review package (stops here)
applypilot review <job id>          the package; --set name=value, --approve <hash>, --skip
applypilot submit <job id>          fill the approved package again, verify, click once (dry run by default)
applypilot shortlist                also lists applications that need you
```

## Pipeline
1. **Link intake** (`intake/link.py`). http and https only, no credentials in the URL, no `localhost`/`.local`
   names, no private, loopback, link-local or CGNAT address after DNS resolution on every redirect hop, 3 redirects,
   3 MB, 20 s per operation and 40 s overall. A block (401/403/429/5xx), a missing page, a PDF or a "job closed"
   page is a result with a reason, never an error to work around. The page text goes through the integrity gate;
   text hidden from a person (`display:none`, `hidden`, `aria-hidden`, zero font size) is never used and is
   reported if it holds instructions. The ATS is detected from the host and from what the page embeds
   (`greenhouse`, `lever`, `ashby`, `workday`, `other`, `unknown`). A company page with `gh_jid` resolves to the
   Greenhouse job when the page names the board. Anything but Greenhouse (and EU Greenhouse) becomes `manual`.
   The proxy environment variables are ignored: a proxy would resolve names where we cannot check them.
2. **Advisory score.** Recorded and shown; a low score never skips a link you pasted (new -> scored -> shortlisted
   as the user). A scoring failure only prints "no score".
3. **Tailor** (Phase 2, unchanged). Select mode by default; `--offline` for no model.
4. **Fill** (`apply/service.py`, `apply/mapper.py`, `apply/browser.py`).
5. **Review package, approval, submit** (below).

## Field mapping order (`apply/mapper.py`)
1. Code rules over the profile and the resume file: first/last name, email, phone, links, current employer and
   title, location. Contact data is filled by code and never shown to a model.
2. **FixedAnswers**: notice period, relocation and every sensitive question (see below).
3. `field_memory`: answers you approved before. Never sensitive, never an essay, and a remembered select answer
   must still be one of the field's options.
4. The decision tier (`DecisionTask.FIELD_MAP`) picks one of the field's own options or a short profile value by
   key; code supplies the value. The state holds profile headlines, skills and derived years, no bullets and no
   contact data. An unverified yes/no claim about you is never green; low confidence leaves the field blank.
5. An essay draft for free-text questions, flagged yellow, only if the model's answer cites profile facts and the
   resume provenance check (numbers, tools, proper nouns, employers) passes; no email, link or phone number.
6. Anything else stays blank and red.

Sensitive fields (work authorization, sponsorship, salary, criminal history, veteran, disability, race, gender,
orientation, pronouns, citizenship, clearance, age, legal status, consent) take only step 2. They are recognised
by code from the label (`apply/sensitivity.py`); the ATS flag only adds to it and nothing clears it. A missing or
blank answer, or an answer that matches no option, leaves the field blank and red. No sensitive question is ever
sent to a model. Consent (opt-in, privacy notice, "I agree", recording) is never answered for you.

## Review package and approval
- `applications.answers_json` holds the package: every field with value, source, flag, options and a note; the
  resume path and sha256; the form signature; warnings; screenshot paths; what the page showed after filling.
- **Hash** (`package_hash`): job id, apply URL, resume bytes, form signature, and for every field its name, label,
  type, required, section, sensitive, options, value, source, flag, key and prefilled. Left out: screenshots, notes,
  warnings, score, observed values (evidence).
- `review --set name=value` replaces one answer (select answers accept an exact option, yes/no, or one unambiguous
  part of an option), marks it `user`, and changes the hash. A failing `--set` changes nothing.
- `review --approve <hash>` needs at least 8 hex characters of the hash you saw, refuses on any mismatch, on a
  resume that changed, and while a required field is blank or red or the page pre-fills a field nobody planned.
- A page that fills a field we meant to leave blank (a default, Chrome autofill, a pre-ticked box) marks it
  `prefilled`; it blocks approval until you set that field yourself.

## Submit (`service.submit`)
Refuses unless: state is `approved`; the approved hash equals the hash of the stored package; the resume bytes
equal the approved bytes; no required field is red; the daily cap is not reached (every attempt counts).
Then: the resume is copied to a private file with the verified bytes; the page is opened and the package filled
again; every field is read back, including the ones planned blank, and must equal the approved value exactly
(case, spacing and punctuation aside, never a substring). Only then:
- **dry run** (config `dry_run`, default true): stop, screenshot, report. No state change, no click.
- **live** (`dry_run: false` and `--yes`): `applications.confirmation = "in_flight"` and `approved -> submitting`
  are committed, then the form's own final control is clicked once, then a NEW confirmation signal is awaited (a
  phrase that was already on the page does not count unless the page navigated or the form went away). Confirmed
  -> `submitted`; none -> `submitted_unconfirmed`; any error -> `needs_attention`.
A process that dies after the commit leaves `submitting`; the next command parks stale `filling`/`submitting` jobs
(untouched for 30 minutes) in `needs_attention`. `apply` and `submit` then refuse the job until you have checked
the company's site: one approval is one attempt.

## Stop conditions
A visible captcha, a login wall (a password field or a login URL), a block page or status, a closed posting, a
form that is not on the page, a page that redirects to a non-public address, or a required upload we do not have
(a cover letter) ends the job as `manual` with the reason, drafts kept (`review <id>` shows them). `apply <id>
--retry` tries again. Nothing is solved, evaded or logged into. Every request the page makes (subresources,
redirects, WebSockets) goes through a guard that refuses non-public addresses; service workers are blocked.

## How it was tested
- Unit: sensitivity table, option matching, mapping order, privacy of the decision state, essay checks, link
  intake (every refusal), approval and submit refusals, package hash, reconcile, CLI.
- A fake Greenhouse-like board (`tests/fake_greenhouse.py`): serves the public API shape and a generated form
  (native selects, react-select-like comboboxes, multi-selects, file input) and records what it receives. Real
  Chrome drives it: fill, approve, dry run (0 submissions), live submit (exactly 1, resume bytes equal), no
  confirmation, captcha, login wall, blocks, hidden instructions, pre-filled defaults, a worker killed mid-submit
  (SIGKILL after the click: 1 submission, restart reconcile, no retry).
- **Acceptance snapshots**: 24 public `?questions=true` payloads (job text removed, `tests/fixtures/greenhouse/`) from
  8 boards (airbnb, coinbase, databricks, discord, gitlab, mongodb, okta, stripe), each rendered by the fake board and
  driven in Chrome.

### Result (no model, no live site)
24 forms: 23 filled to review, approved and dry-run clean; 1 ended as `manual` (required cover-letter upload). 0 wrong
answers, 0 fill failures, 0 sensitive fields from anywhere but FixedAnswers. The system declined to guess 114
required questions (5.0 per form: "have you worked at X before", "how did you hear", country of residence,
consent, AI-usage attestations, "at least 18"). With a model the factual ones become yellow answers; after one
approval `field_memory` fills the repeats (the Coinbase pair test: the second form needs fewer answers).

## Step 3.5 additions
- **Radio and checkbox groups** (`browser._fill_choice`): the group is found by the located input's `name`; each
  option is matched by its own label (exact, ignoring case and punctuation, one hit only); the others are unticked;
  read-back is the ticked labels. Sensitive groups come only from FixedAnswers; **consent boxes are never ticked for
  you, not even from `extra.consent`** (only your explicit `review --set`); a box that is already ticked on the page is
  `prefilled` and blocks approval.
- **Structured yes/no** (`apply/yesno.py`): `needs_sponsorship` (boolean) and `willing_to_relocate` (boolean) answer
  their questions directly. `authorized_countries` (the full list you may work in) answers work-authorization yes/no:
  Yes when every country the question names is on the list, No when one is not, and when it names none the job's
  location decides; with no country anywhere the field stays blank and red. The free-text answers remain for text
  fields and as the fallback. `applypilot check` tells you when `authorized_countries` is not set.
- **Un-approve**: `approved -> awaiting_review` and `approved -> skipped` (user only): `review --unapprove`,
  `review --skip`. The approval is cleared, so a new hash must be approved.
- **Decline**: a demographic key set to a decline value ("decline", "prefer not to say", ...) picks the form's own
  decline option; unset stays blank and red. `check` says exactly this.
- **Closing the address gap**. Link intake connects to the address it verified (`PinnedTransport`: it resolves,
  requires every answer to be public, and sends the request to that IP with the original Host and TLS server name,
  so nothing is looked up a second time). Chrome starts at the first `open` with
  `--host-resolver-rules=MAP <apply host> <verified IPv4>`, so the application page itself connects to the checked
  address. Still open: other hosts the page loads (scripts, fonts, analytics) are checked once by the request guard
  and then resolved by Chrome; a DNS server that flips its answer to a private address in that gap could reach a
  local service. Acceptable on a home machine because the page is a real ATS page, the attacker would need control
  of DNS for a third-party host the page loads and perfect timing, Chrome's own private-network protections apply,
  and nothing sensitive is reachable that the user's normal browsing could not reach. Not pinned: IPv6-only hosts.
- **Pilot safety**: `daily_apply_cap` defaults to 3; `dry_run` stays true; turning it off is not enough: run
  `applypilot confirm-live` once and type `send real applications`. `applypilot pause` creates `data/PAUSED`; while it
  exists `apply` and `submit` (and the service functions they call) refuse; `applypilot resume` removes it.
- **Pilot report** (`applypilot report`, `--week`, `--date`): states entered and current, review minutes (first
  time a package is shown to approve or skip), share of forms with no manual fix, fields you edited by name, cost per
  prepared application, fabricated claims (resumes whose provenance check failed; must be 0), duplicate submissions
  (more than one `submitting` event for a job; must be 0), wrong submissions (`applypilot mark-wrong <job> <note>`),
  unsupported links and why, and daily top-10 shortlist precision (approved vs skipped). Every approve and skip is
  appended to `data/labels/decisions.csv` (same columns as the label sheets; `label` yes/no) for re-measuring the scorer.

## Live dry run (2026-10-25, Gemini 3.5 flash-lite, $0.21 of the $1 cap, nothing submitted)
Targets: Databricks `7955594002` and GitLab `8775507002`, filled in real Chrome on the real pages, never clicked.
Stripe Payin `8185012` was not run: that job is `skipped` in the database and `skipped` has no way out.
What the real pages showed against the fake board's assumptions, each now fixed with a regression test:

| Assumption | Real page | Fix |
|---|---|---|
| The form is on the job page | `boards.greenhouse.io/databricks/...` redirects to a company page; the form is an iframe `job-boards.greenhouse.io/embed/job_app?for=...` that appears about 2 s later | the driver finds the page or iframe that holds the fields, waits for a late iframe, reads text from both |
| Field ids = API names | True for `first_name`, `question_<id>`, `resume`; `location` is `candidate-location` | alias table |
| Dropdowns open on click | react-select opens on focus + ArrowDown, filters while typing; the shown value is `select__single-value`; options are `role=option` | `_fill_combobox`, `_read` rewritten for it |
| Location is a plain box | async autocomplete: type "Gurugram", options "Gurugram, Haryana, India" | type the first part, take the first option that starts like the answer and holds all its words; read-back by words |
| The API lists every field | `country` (phone country) and `preferred_name` are on the page; `country` is not in the API | page-only required controls are reported; one the page filled itself is recorded (`source: page`) and read back |
| Typed values stay | uploading the resume makes the page parse it and re-fill name, email, phone, and swaps the file input for a widget | upload first, wait 5 s, type after; read every field again at the end; read the file name from the widget |
| Page loads quickly | heavy pages (ads, trackers) | `domcontentloaded`, 20 s action timeout, one retry on a timeout |
| No cookie banner | OneTrust banner | click "Reject All" (the most private choice) |
| Checkbox groups | `name=question_<id>[]`, id `question_<id>[]_<option>` | already matched |
| Captcha | an invisible reCAPTCHA Enterprise frame is present on every page | the detector looks only for a visible challenge: it did not fire |
Also found: a DB lock (the cost recorder's own connection vs an open write transaction in `prepare`), and a model that
filled a LinkedIn question with the current employer at confidence 0.95 (every profile value was offered for every text
question). Now a text question is offered only the values its label fits (`candidates_for`), a code check repeats it,
and a question nothing can answer is not asked.
What a real page does not tell us without submitting: the submit control and the confirmation markers. They remain
unverified and the live dry run does not click them.
Result on the two real forms: all name, email, phone, resume, location, employer and Yes/No fields fill and read
back correctly (screenshot checked by eye); what stays red is what the profile or fixed answers do not hold (LinkedIn
URL, work-authorization wording, the sponsorship visa variants, legal status, programming language).

## Still not verified
- The submit control and the confirmation page on a real board (needs one real submission).
- Radio-button DOM on a real board (both live forms used react-select and checkboxes).
- The `--host-resolver-rules` pin on a real site was exercised by the live dry run (it worked); IPv6-only hosts are not pinned.
- Whether a board shows a visible captcha to this browser on submit.

## Known limits (deliberate or deferred)
- Checkbox groups are filled only from your own `review --set` or memory: the decision tier answers single
  choices (select, radio), not multi-picks.
- Radio and checkbox DOM is verified on the fake board only (see "Not verified").
- DNS rebinding, what remains (see "Closing the address gap"): third-party subresource hosts the page loads.
- `applications.confirmation` doubles as the in-flight mark (no migration).
- EU Greenhouse, Lever, Ashby: `manual` until Phase 5 (spec amendment A1).

## Independent review (Phase 3 gate 2)
A reviewer who had not seen the code traced it against the safety rules. Fixed, each with a test: a confirmation
phrase in the job text counted as a submission; substring matching in the form read-back ("No" vs "No, but ...");
fields planned blank were never read back (defaults, autofill, pre-ticked boxes); restart reconcile was never called;
an essay privacy refusal failed the whole form; a blank or non-hex hash approved anything; the hash left out labels,
options and flags; `_tailor` exited inside a rolled-back session; the page fetch had no overall deadline; question
text reached a model without the integrity gate; the "reveal form" step could click a submit button; the final click
could choose "Apply with LinkedIn"; the resume could change between check and upload; missing legal-status rules;
the daily cap missed failed attempts; a failed prepare on a broken session stayed `filling`; a schema with no
questions went to review. Left open: DNS rebinding (above) and the approved-job dead end.
