# Gemini: docs read and LIVE-tested 2026-10-25

Sources: ai.google.dev/gemini-api/docs/openai, /rate-limits, /pricing, plus a live run on the project's own key
(Run B and Run C in `docs/phase1_results.md`).

## How it plugs in
No new adapter. Google exposes an OpenAI-compatible endpoint, so Gemini runs through `openai_compat`
(`llm/providers/openai_compat.py`) with config only: `config.gemini.example.yaml`. Key variable: `GEMINI_API_KEY`
in `.env`. The config loader registers every tier's `api_key_env` itself, so no code change is needed.
Base URL: `https://generativelanguage.googleapis.com/v1beta/openai/`. Google still calls OpenAI-library support beta.

## LIVE findings
| Finding | Consequence |
|---|---|
| `gemini-2.5-flash-lite` returns **404 "no longer available to new users"** | Use `gemini-3.5-flash-lite` (this is what Runs B and C used). Expect the same for other 2.5 models; the preset points every tier at 3.5 Flash-Lite until a tier eval says otherwise. |
| `json_schema` with `strict: false` is **accepted** | Score and map tiers use `structured_output: true`. |
| `reasoning_effort` is **accepted** | Kept at `low` on the cheap tiers. |
| In plain (non-schema) mode the model **wraps JSON in ```json fences** | `LLMClient` strips fences (and text around the JSON) before validating. Covered by `test_fenced_and_wrapped_json_is_accepted`. |
| `gemini-3.8-flash` was **slow** (16 to 49 s per call in a probe) | Not used. |
| Free tier returns **short per-minute 429s**: 16 of 50 eval jobs failed after the SDK's 4 retries | Fixed in code: per-tier `requests_per_minute` paces calls, and `rate_limit_waits` waits out 429s (15, 30, 60 s ...). Daily quotas are detected separately and stop the run at once. |
| Measured: p50 3.5 s per job, about $0.00235 per job at paid prices (free tier costs $0) | |

## Prices (paid standard tier, pricing page, per 1M input/output tokens)
2.5 Flash-Lite $0.10/$0.40, 2.5 Flash $0.30/$2.50, 3.5 Flash-Lite $0.30/$2.50, 3.6 and 3.8 Flash $0.75/$3.75. No
cached-input discount is assumed. Free-tier limits are not published on the docs page; check AI Studio.

## Privacy (important for this project)
**Free tier: Google may use your content to improve its products. Paid (billing-linked) tier: it does not.**
Scoring sends job text plus a minimal profile summary; the profile parse sends the **whole resume** (name, email,
phone). Use a billing-linked key for anything with real personal data.

## Still unverified
Exact free-tier request and token limits, caching discount, and whether any Gemini model passes the tailor and agent
tier evals (spec 8.1: no model is used for a tier until it passes that tier's eval).

## A native adapter (spec 8.1 lists one)
Only worth building if the compatibility layer proves unreliable. So far it works with config only.
