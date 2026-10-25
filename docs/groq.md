# Groq: verified 2026-10-25

Official pages read: console.groq.com/docs/models, /rate-limits, /structured-outputs, /your-data.
`/docs/pricing` returned 404. Everything marked LIVE was tested with the project's own key.

## Models (docs/models)
| Model id | Context | Max output | Price in/out per 1M | Note |
|---|---|---|---|---|
| `openai/gpt-oss-20b` | 131,072 | 65,536 | $0.075 / $0.30 | ~1,000 tok/s. Our `score` and `map` tiers. |
| `openai/gpt-oss-120b` | 131,072 | 65,536 | $0.15 / $0.60 | ~500 tok/s. Our `tailor`, `agent`, `parse` tiers. |
| `llama-3.3-70b-versatile` | 131,072 | 32,768 | enterprise / contact sales | not used |
| `llama-3.1-8b-instant` | 131,072 | 131,072 | enterprise / contact sales | **LIVE: HTTP 404 "does not exist or you do not have access"** for our account, so it is not in the preset |

Preview models (Qwen 3.8-27B, Meta Muse Spark Open) may be discontinued; not used.

## Structured outputs (docs/structured-outputs)
- `json_schema` with `strict: true` or best-effort `strict: false`: gpt-oss-20b, gpt-oss-120b, qwen3.8-27b, muse-spark-open.
- Every other model: `json_object` only (valid JSON, no schema guarantee).
- Our adapter sends `strict: false` (best effort), which tolerates optional fields in our Pydantic schemas.
  **LIVE: works on both gpt-oss models.** The client still validates with Pydantic and retries twice.

## Rate limits (docs/rate-limits)
- Limits are per **organization**, in RPM / RPD / TPM / TPD. 429 responses carry `retry-after`,
  `x-ratelimit-remaining-requests` and `x-ratelimit-remaining-tokens`. The OpenAI SDK retries 429s using
  `retry-after`; our adapter sets `max_retries=4`.
- The page lists only free-tier numbers for gpt-oss-120b: **30 RPM, 1K RPD, 8K TPM, 200K TPD**. Numbers for
  gpt-oss-20b and for paid tiers were not on the page; check your org's limits page.
- Practical effect on the free tier: a scoring call is ~800-1,500 input tokens, so about 5-10 jobs per minute
  and about 80 jobs per day before the 200K tokens/day cap (see "Verified limits" below). `scoring.max_description_chars` (default 6,000)
  keeps each call small. Cached tokens do not count toward limits.

## Data terms (docs/your-data)
- Default: Groq **does not retain** inference inputs/outputs. Usage metadata (no inputs or outputs) is always kept.
- Inputs/outputs may be logged for up to **30 days** only when troubleshooting reliability errors or suspected
  abuse; opt out in Data Controls.
- **Zero Data Retention** is self-serve for all customers in Data Controls (global or per feature). It disables
  batch and fine-tuning, which we do not use.
- The page says nothing explicit about training on customer data. Secondary sources claim the DPA forbids
  training; that is not verified here.
- **Recommendation:** enable ZDR in Data Controls before sending resume or profile text (the profile parser
  sends your whole resume). The decision tier sends only a minimal profile summary and the job text; FixedAnswers
  and contact details are never sent **by the decision tier** (scoring, field mapping): that is blocked in code by
  `DecisionClient(forbidden=...)`. The **profile parse sends the whole resume**, including name, email and phone, to
  the parse-tier provider.

## LIVE smoke test (same decision question set, 3 questions, ~800 input tokens)
| Model | structured | reasoning_effort | latency | output tokens | picks |
|---|---|---|---|---|---|
| gpt-oss-20b | json_schema | default | 1.2 s | 317 | correct, conf 0.90-0.95 |
| gpt-oss-20b | json_schema | **low** | **0.5 s** | **129** | same |
| gpt-oss-20b | prompt only | default | 1.2 s | 688 | same picks, odd confidences (0.3-0.4) |
| gpt-oss-120b | json_schema | default | 1.4 s | 543 | same |
| gpt-oss-120b | json_schema | low | 1.0 s | 180 | same |
| gpt-oss-120b | prompt only | default | 1.5 s | 540 | same picks, lower confidences |

Conclusion: native `json_schema` plus `reasoning_effort: low` is the best setting for `score` and `map`
(set through `tiers.<tier>.extra_params`). Reported confidences vary a lot with the mode, so calibration must be
measured by `applypilot eval run`, not assumed.

## Profile parse (LIVE, gpt-oss-120b)
Parsing the real resume worked after switching PDF extraction to `pdftotext` (poppler). pypdf merged words
("bookings16x", "aRedis-backed"), which the model copied verbatim. `extract_text` now prefers `pdftotext` and
falls back to pypdf with a logged warning.

## Throughput on the free tier (LIVE, 12 real jobs, gpt-oss-20b, ~2-3K input tokens per job)
Scoring took 2 min 28 s for 12 jobs: about 17-19 s per job, versus 0.5-1.2 s in the small smoke test. The delay is
the per-minute token limit (TPM): the OpenAI SDK sleeps on `retry-after` and retries. Cost was ~$0.00022 per job
(about $0.04 for all 191 filtered jobs), so the limit, not money, is the bottleneck:
- The free tier's daily cap allows about 80 scored jobs a day, so a 190-job run does not fit in one day. Options: a paid/developer tier, a smaller
  `scoring.max_description_chars`, or a tighter rule filter (locations and roles in `data/targets.yaml`).
- Latency in `eval run` includes these waits, so it overstates real model latency. Judge speed from the
  single-call smoke test numbers above, or run the eval on a tier without the limit.


## Re-verified 2026-10-25 (step 4 gate)
- Official models page: gpt-oss-20b ($0.075 / $0.30) and gpt-oss-120b ($0.15 / $0.60), 131,072 context, 65,536 max
  output, both production. `llama-3.1-8b-instant` is "Enterprise" (contact sales). Developer plan limits listed for
  both gpt-oss models: **250K tokens/minute, 1K requests/minute**.
- **Live, from response headers on our key (free tier): 8,000 tokens/minute and 1,000 requests/day on BOTH models.**
  So the bottleneck is tokens per minute (a scoring call is ~2-3K tokens, i.e. about 3 jobs a minute), and the
  Developer plan would lift it about 30x.
- Models visible to this key (11): gpt-oss-20b, gpt-oss-120b, gpt-oss-safeguard-20b, qwen/qwen3.8-27b and two
  `meta-llama/llama-prompt-guard-2` classifiers (22m, 86m). The prompt-guard models are prompt-injection detectors and
  are a candidate for a second, model-based injection check later (the regex gate stays the first layer).
- Retries: `tiers.<tier>.max_retries` (preset: 8) makes the SDK wait out 429s using `retry-after` instead of failing.
- **Intermittent 400 on structured output**: one job in a live run failed with a Groq 400 ("Failed to ..." JSON
  generation) and could not be reproduced. A provider format error now retries once in prompt-only JSON mode.
- Data terms re-read on console.groq.com/docs/your-data: unchanged from above (no retention by default, 30-day
  troubleshooting logs with opt-out, ZDR self-serve, nothing explicit about training).


## Verified limits (supersedes the older estimates above)
Source: live response headers and 429 messages on our key, 2026-10-25, plus the official models and rate-limits pages.
- **gpt-oss-20b and gpt-oss-120b, free tier, each model separately: 200,000 tokens per day, 1,000 requests per day,
  8,000 tokens per minute, all per organization.** (Developer plan per the models page: 250K tokens/minute, 1K
  requests/minute.)
- At the measured ~2.4K tokens per scoring call the daily cap allows **about 80 jobs a day per model** (a borderline
  job resampled 3x costs about 3x the tokens). The claim "~190 jobs in an hour" in earlier notes was wrong; the daily
  cap, not the minute cap, is what stops a full run.
- A daily-cap 429 ("tokens per day (TPD)") is detected and stops the run at once ("daily cap reached, N of M scored");
  `eval run --resume` finishes the rest the next day without paying twice. Per-minute 429s are paced and waited out
  (`requests_per_minute`, `rate_limit_waits`).
