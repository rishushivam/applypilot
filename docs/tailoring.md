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
