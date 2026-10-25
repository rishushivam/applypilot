# Scoring eval (make eval)

Live: calls the real model APIs and costs money. Not part of `make check`.

## 1. Get jobs, then sample 50 to label
```
cp data/targets.example.yaml data/targets.yaml      # edit companies, roles, locations, dealbreakers
uv run applypilot discover                          # fetch, dedupe, rule-filter
uv run applypilot eval sample --n 50                # writes data/labels/to_label.csv + jobs.jsonl
```
The sampler is deterministic (`--seed`), round-robins across companies and alternates seniority levels inside a
company, and by default only samples jobs that pass your rule filter (what the scorer would really see).
It refuses to overwrite a file that already has labels unless you pass `--force`.

## 2. Label them
Open `data/labels/to_label.csv` and fill the `label` column:
- `yes`: you would apply to this job
- `no`: you would not
- `maybe`: could go either way (kept out of the agreement score, counted in the lenient top-20 number)

Columns: `job_id,company,title,location,url,label,notes`. Blank labels are ignored. `jobs.jsonl` is a frozen
snapshot of the postings so the eval is reproducible. See `data/labels.example.csv`.

## 3. Run it
```
uv run applypilot eval run                      # fallback backend (default)
uv run applypilot eval run --backend both       # fallback and Jev side by side (Jev skipped without a key)
uv run applypilot eval run --record             # also append a row to docs/eval_results.md
```
Needs a saved profile (or `--use-draft`). `--max-cost` (default $1) stops a backend when its eval spend reaches it.

## What it reports, per backend
- **Top-20 agreement (the Phase 1 acceptance criterion, >= 70%)**: of the 20 jobs the system ranks highest, the
  share you labeled `yes`. A lenient number (yes or maybe) and the recall of your `yes` jobs inside the top 20 are
  shown too. Exit code 3 if the strict number is below 70%.
- **Agreement on decided jobs**: shortlist/reject versus your yes/no, excluding `uncertain` and `maybe`, with the
  coverage (share of jobs the system was willing to decide), and the same number counting `uncertain` as wrong.
- **Plain threshold accuracy**: score >= 70 versus yes/no, ignoring confidence.
- **Cost per scored job** and total, **latency** p50/p95 per job (one decision call each).
- **Calibration**: jobs bucketed by the decision confidence (0-0.5, 0.5-0.7, 0.7-0.85, 0.85-1); accuracy of the
  threshold call in each bucket should rise with confidence. Reported as "rises: yes / NO / too little data"
  (needs at least 3 jobs in two buckets).
- How often a Jev run fell back to the LLM backend.

Results are also saved as JSON in `data/evals/`. A model or backend is approved for a task (decision.jev_tasks)
only after its eval row looks better than the fallback on agreement, cost, latency and calibration.


## Added in step 1.8
- `eval run --resume`: scores are cached per job in `data/evals/cache` (key = posting content hash + backend + model +
  rubric/prompt version + profile + scoring config). `--resume` reuses them, so a run cut off by a daily cap finishes
  the next day without paying twice. The cache is always written.
- Provider limits: a **daily** cap stops the run with "daily cap reached, N of M scored" (exit code 4); **per-minute**
  limits are paced (`requests_per_minute` per tier) and waited out. Error text is kept in full in the saved JSON.
- `--record` writes nothing for a run with 0 scored jobs, marks partial runs "partial: N/M" and records the model.
- Metrics: R-precision (k = number of yes), base rate, lift, precision@10, recall@10/20, plus the strict top-20 and a
  "why jobs were not decided" table. Acceptance is **amendment A3** (R-precision >= 70% and at least 10 points above the base rate, on a
  pool with at least 25 yes labels; lift is printed with its ceiling 1 / base rate); see `docs/spec_amendments.md`.
- `eval sample --from-scores [--out FILE]`: draws from every job already scored in the database (any bucket, so the
  base rate is honest) into `data/labels/to_label_v2.csv` with a rule-based `suggested` column. **The eval ignores
  `suggested`**; only your `label` column counts. A labeled sheet is never overwritten, not even with `--force`.
- `--data-dir DIR` points any command at a data folder other than `data/` next to the config file.
