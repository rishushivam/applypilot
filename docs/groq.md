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
  and roughly 100+ jobs per day before the 200K token/day cap. `scoring.max_description_chars` (default 6,000)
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
  and contact details are never sent (blocked in code by `DecisionClient(forbidden=...)`).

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
- A full daily run of ~200 jobs takes roughly an hour on the free tier. Options: a paid/developer tier, a smaller
  `scoring.max_description_chars`, or a tighter rule filter (locations and roles in `data/targets.yaml`).
- Latency in `eval run` includes these waits, so it overstates real model latency. Judge speed from the
  single-call smoke test numbers above, or run the eval on a tier without the limit.
