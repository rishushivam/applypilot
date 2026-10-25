# Tailoring (Phase 2)

`applypilot tailor <job_id>` builds a one-job resume PDF from the saved profile. The profile is the only source of
facts. Nothing is shipped unless the provenance checker passes and the ATS check passes.

## Pipeline
1. `tailor_job` moves the job `shortlisted -> tailoring` (actor: system).
2. A mode builds a `TailoredResume` (below).
3. `tailor.provenance.check_resume` verifies every claim against the profile.
4. `resume.render` fills `template.html` (single column) and prints it to PDF with system Chrome via Playwright.
   `fit.render_fit` keeps it to 2 pages: scale 1.0, 0.95, 0.9, 0.85, then drops the last bullets of a role (never below
   1 bullet per role).
5. `resume.ats_check` re-reads the PDF text layer (pypdf, then pdftotext) and checks the result.
6. On success: `tailoring -> tailored`, a `Resume` row (mode, model, ats status) and the PDF in `data/resumes/`.
   On any failure: `needs_attention`, with the reason. `tailored` has no way back, so a tailored job is refused if
   tailored again.

## Modes
| Mode | Model use | How it works |
|------|-----------|--------------|
| `select` (default) | decision tier scores relevance only | Code assembles verbatim bullets, ranked by relevance. The summary is a code template naming only hands-on skills. |
| `rewrite` | tailor tier | The LLM rewrites bullets. The checker gates the output. Up to 2 regenerations, then `TailorFailed` -> `needs_attention`. |
| `--offline` | none | Keyword overlap between the posting and each bullet. Use when no provider is available or for a free dry run. |

## Provenance rules (`tailor/provenance.py`)
- Every bullet cites source ids. Each id must exist and belong to that bullet's own experience or project.
- Numbers, years, tools, proper nouns and employers in the text must appear in the cited sources.
- Total years of experience is computed by code (`derived:years`), never by a model.
- A skill with level `listed` may appear in the Skills section but may never be claimed in prose (summary or bullets).
- Every skill shown must exist in the profile.
- Contact details and fixed answers are never sent to a model (`llm_visible_facts` excludes them; the privacy guard
  also blocks `protected_values`).

Coverage gate: >= 95% on `tailor.provenance` (currently 97%).

## ATS check (`resume/ats_check.py`)
Contact details appear as literal text. Headings are present and in order. No `(cid:`, `�` or other garbled
characters (the form feed page separator is allowed). Every bullet is present, in reading order (typography folded
with `fold_text`).

Finding: pdftotext drops the hyphen at a line wrap, so "rule-based" came out as "rulebased". Hyphenated words are
now wrapped in `nowrap` spans (the `nb` filter), with a real-Chrome regression test.

## Running
```bash
applypilot tailor <job_id>                  # select mode
applypilot tailor <job_id> --mode rewrite   # needs a configured tailor tier
applypilot tailor <job_id> --offline        # no model
applypilot tailor-eval                      # 30 mocked adversarial runs, free
applypilot tailor-eval --live --runs N      # real model, costs money; only after an explicit "go live"
```
`tailor-eval` runs 15 attacks (invented employer, inflated numbers, listed-only skills, injected contact details, and
so on) in two patterns (wrong then honest, wrong every time) and judges the shipped text with an independent
word-level oracle. Pass means 0 fabricated claims shipped.

## Limits
- The offline summary is thin ("Skills relevant to this role: X."). Select and rewrite modes with a model rank better.
- The oracle cannot see a profile number reused in the wrong place. The checker catches that case.
- Page fit is by scale and bullet dropping. A 2-page result can leave a short Education section alone on page 2.
- A tailored job cannot be re-tailored. Create a fresh job state deliberately if that is ever needed.

## Resume look (cloned from the user's LaTeX template, 2026-10-25)
The reference is `data/resume_template.tex` (the user's own, gitignored). `resume/template.html` reproduces it: Charter,
10pt, accent `#1F3A5F`, muted `#4A4A4A`, margins 0.4in x 0.52in, `\small` (0.9em) items, bold uppercase navy headings
with a 0.6pt navy rule, dates right-aligned, role italic, place italic muted, project stack and Live link, Achievements.
Rendering stays HTML to PDF in Chrome (no TeX install needed, ATS gates unchanged).

**Extras file** `data/resume_extras.yaml` (user-written, gitignored, never seen by a model, rendered verbatim): headline,
links, skill groups, achievements (`**bold**` and `[text](https://url)` only), project stacks and links, education places,
and `bold_phrases` (shown bold wherever they appear verbatim in a bullet; without them, metrics are bold). Skill groups only
ARRANGE skills the tailored resume already shows; they never add one. The file was generated from the .tex by code.
Why it exists: the saved profile has no links, achievements, skill groups, project stacks or education place (the parser
dropped them), so the template could not be matched from the profile alone.

**Two layout rules found by the ATS gate (each has a regression test):**
1. Never `position: relative` on bullets. Chrome paints positioned boxes after in-flow content, so every entry header
   preceded every bullet in the PDF text layer and an ATS could attach one employer's bullets to another.
2. Header rows are inline-blocks, not flex or grid (Chrome writes flex/grid text out of order). Bullets are a flex row
   (marker + ONE text span); without the span, each text run became its own flex item and words glued together.

**Fill the page:** `tailor:` in config sets `max_pages: 1`, `min_relevance: 0`, `bullets_recent: 6`. Bullets stay ordered by
relevance and the fitter trims from the least relevant end, so a one-page resume uses the space.

## Content quality (2026-10-25)
**Summary variants.** `data/resume_extras.yaml` holds role-specific summaries written for the user from their own resume facts
(payments and fintech, travel and booking, scale and reliability, AI and LLM tooling, config-driven platforms, plus a default).
They are DRAFTS for the user to edit. `tailor/summary.py` picks one by counting how many of its `focus` words the posting mentions
(title words count triple); with no match the default is used. The chosen text is used only if the provenance checker finds
every number, tool, proper noun and employer in it in the saved profile (all six pass today); otherwise the code-built summary
is used and the reason is reported (`summary_notes`). One rule is relaxed for text the USER wrote: naming a skill they only
`list` (Java, Kafka); every other check applies. `{years}` is filled from the profile. The command prints which variant was used.

**Bullet order.** Relevance first, then the bullet with the most measurable results (`assemble.impact`), then profile order. It
never rewrites a bullet. **Skills:** `skills_max` 30 so every skill appears in the user's groups. **Page:** one page, filled with the
next-best bullets (`min_relevance: 0`), trimmed from the least relevant end by the fitter.
