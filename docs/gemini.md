# Gemini: read 2026-10-25 (docs only, NOT live-tested)

Sources: ai.google.dev/gemini-api/docs/openai, /rate-limits, /pricing.

## How it plugs in
No new adapter. Google exposes an OpenAI-compatible endpoint, so Gemini runs through `openai_compat`
(`llm/providers/openai_compat.py`) with config only: `config.gemini.example.yaml`. Key variable: `GEMINI_API_KEY`
in `.env`. The config loader registers every tier's `api_key_env` itself, so no code change is needed.

## What the docs say
- Base URL: `https://generativelanguage.googleapis.com/v1beta/openai/`.
- Chat completions, structured outputs via `response_format`, and `reasoning_effort` (mapped to Gemini's
  thinking level/budget) are supported. Docs state OpenAI-library support is **still in beta**.
- Models and paid standard prices per 1M input/output tokens (pricing page): 2.5 Flash-Lite $0.10/$0.40,
  2.5 Flash $0.30/$2.50, 3.5 Flash-Lite $0.30/$2.50, 3.6 and 3.8 Flash $0.75/$3.75. All have a free tier.
  Preset uses 2.5 Flash-Lite for `score`/`map` and 2.5 Flash for the rest.
- Free-tier RPM/TPM/RPD are NOT published on the docs page; check your limits in AI Studio.
- Tiers: free; Tier 1 needs a linked billing account.

## Privacy (important for this project)
Free tier: content is used to improve Google products. Paid tier: it is not. The profile parse sends the whole
resume, and scoring sends job text plus a profile summary. Use a billing-linked key for real data.

## Not verified (verify on a live run before relying on it)
- Whether `json_schema` with `strict: false` is accepted by the compatibility layer (preset keeps
  `structured_output: false`, i.e. prompt-JSON with Pydantic validation and retries, until tested).
- Exact free-tier limits, caching discount, real latency and cost per job.
- Per spec 8.1, no model is used for a tier until it passes that tier's eval (`applypilot eval run`).

## A native adapter (spec 8.1 lists one)
Only worth building if the compatibility layer proves unreliable for structured output or caching. Until then
the config-only route covers it.
