# Phase 1 results (2026-10-25)

Status: **Phase 1 acceptance NOT met.** Phase 2 stays blocked (spec rule 1, docs/process.md).
Criterion as written: at least 70% of the system's top 20 labeled yes. With the user's 5 yes labels out of 50
the maximum possible is 25%, so it cannot pass on this label set. A new metric is proposed in
docs/spec_amendments.md (A2 pending the user's approval).

## Run A: user labels (50 jobs: 5 yes, 1 maybe, 44 no), Groq gpt-oss-120b, PARTIAL
28/50 scored; 22 stopped by Groq's 200K tokens/day cap (all 22 are no/maybe). All 28 `uncertain`.
Top-20 strict 25% (max possible), yes ranks 1,3,5,11,12, R-precision(5) 60% on 28, cost $0.00138/job,
p50 40 s (rate-limit waits). Not an acceptance result. Raw: data/evals/20261024T213744.json.

## Run B: same labels, Gemini gemini-3.5-flash-lite, all 50 scored (34 + 16-job retry after per-minute 429s)
| Metric | Result |
|---|---|
| Top-20 strict | 20% (max 25%) |
| Yes ranks (of 50) | 3, 4, 6, 9, 21 |
| R-precision (k=5) | 40%, base rate 10%, lift 4.0x |
| Recall of yes in top 10 / top 20 | 80% / 80% |
| Decided jobs | 31% coverage, 87% agreement among decided |
| Plain score >= 70 | 88% (all-no baseline 88%) |
| Buckets | 1 shortlist (a New Grad role, labeled no), 14 reject, 35 uncertain |
| Cost per job | $0.00235 at paid prices (free tier costs $0) |
| Latency p50 / p95 | 3.5 s / 11.7 s |
| Calibration | does not rise with confidence |
Raw: data/evals/20261025T033949.json (34) and 20261025T034153.json (16 retry). Merged row in docs/eval_results.md.
Miss: "Senior Software Engineer, Backend" (Stripe, a yes) scored 40 and was rejected.

## Run C: matched India jobs from real targets, Gemini, 53 jobs, NO labels yet
Targets: data/targets.proposed.yaml (12 boards probed 2026-10-25), roles backend/software/platform/full stack,
India cities, intern/new grad/staff+/ML/design/security/sales/support titles dropped. Scored against the saved profile.
3 shortlist, 6 reject, 44 uncertain, no dealbreakers, $0.17 total ($0.0033/job). Raw: data/evals/matched_scores.json.
Top: Paytm Senior SWE Backend (Travel) 93; Databricks SWE Backend SDE 2 80; GitLab Intermediate Backend Engineer
India 80; MongoDB Software Engineer 3 (Gurugram) 67. Questionable: Stripe "Software Engineer, Payin" 53 (reject)
and Databricks "Senior SWE (Money)" 53 although payments is the user's core strength.
Agreement with the user's judgment is NOT measured: it needs the user's labels on this set.

## Findings
1. The ranking is useful (yes jobs average 62 vs 42 for no) but the decision layer rarely commits.
   Groq: 0% decided (confidences max ~0.77 vs fallback green 0.92 / yellow 0.75). Gemini: 31% decided.
2. New-grad and intern roles rank in the top 10; the shortlist's only job was a New Grad role. Fix is rule-based
   (seniority filter / excluded keywords), not a prompt change.
3. Calibration is not monotonic on either backend.
4. Provider limits: Groq free tier = 200K tokens/day and 8K tokens/min per model (gpt-oss-20b and 120b each);
   Gemini free tier hits short per-minute 429s. gemini-2.5-flash-lite returns 404 for new users (use
   gemini-3.5-flash-lite); gemini-3.8-flash was very slow (16 to 49 s) in a probe; json_schema strict=false and
   reasoning_effort are accepted by Gemini's OpenAI-compatible endpoint; plain mode wraps JSON in code fences.
5. Free-tier Gemini may use content to improve products: use a billing-linked key for real data.

## Open
User labels for Run C (or a v2 sample), A2 approval, Groq billing decision, Gemini key tier, the step 1.8 fixes.


## Step 1.8 close-out (2026-10-25): what changed after these results
Offline only; no live LLM calls and no live eval were run (gate 3 deferred). Details: `docs/scoring.md` (C9 diagnosis and
proposal), `docs/eval.md`, `docs/spec_amendments.md` (A2), `docs/assumptions.md` (P1-A6 to P1-A9).
- Eval robustness: daily-cap stop, per-minute pacing and waits, `--resume` cache, honest `--record`, R-precision and lift.
- Real targets are active; the v2 label sheet is drawn with `eval sample --from-scores`.
- Safety: HTTP client pinned to ATS hosts and public addresses; hidden text (TAG characters, bidi isolates, hidden HTML)
  is stripped and decoded by the gate.
- Findings to act on after v2 labels exist: confidence thresholds sit above the model's range, scores clump at 60, and
  the seniority dimension penalises the senior roles the user wants.
