# Jev (TypeSafe System One): verified 2026-10-25

Sources: docs.typesafe.ai/introduction/quickstart, docs.langchain.com (TypeSafe provider page), the Langfuse
"System One compatible decision models" changelog, plus third-party write-ups. Access is early access / waitlist.

## API contract (official quickstart)
`POST https://api.typesafe.ai/v1/systemone`, `Authorization: Bearer <key>`.
- Request: `{"state": <string|object>, "model": "jev-latest" | "jev-1.13.0", "questions": {<id>: <question>}}`
  - `noul`: `{"type":"noul","instructions": <claim>}`
  - `choice`: `{"type":"choice","instructions":..., "criteria": {<option>: <description>}}` (up to 255 options)
  - `score`: `{"type":"score","instructions":..., "criteria": [<level description>, ...]}` (**2 to 10 levels**, not 255)
- Response: `{"model", "answers": {<id>: {"type", "choice" | "score" | "noul", "confidence", "probabilities", "legend"}}, "usage": {"input_tokens","output_tokens"}}`.
  `score` and `noul` are 0..1 numbers; score `probabilities` are per level.
- Reported (third party): 70-500 ms, $0.042 per 1M input tokens, output free, text only, closed weights, US-operated.
  Context: Cloudflare lists 32,000 tokens (the spec said 64,000), so we cap decision state at 24,000 tokens.
- Other routes found: OpenRouter `typesafe/jev-1.13`, Cloudflare Workers AI `typesafe/jev`, Vercel AI Gateway. Their request
  formats were NOT verified; the adapter treats a gateway as `base_url` + `path` + key variable and assumes the same body.
  We did not create any account or key.

## What we built
`llm/jev.py` (`JevDecisionClient`): maps our typed questions to the contract above and the answers back to `Answer`.
Inactive without a key; with a key it is used only for tasks listed in `decision.jev_tasks`; `decision.shadow_mode`
asks Jev too on other tasks and logs both answers. Every answer is re-validated in code against the allowed options,
so an invented option counts as a Jev failure (retry once, then fallback).

## "Open-source System One adapter" (spec section 8.2): not found
We looked for a TypeSafe open-source adapter that wraps an ordinary LLM to give decision-shaped answers. The vendor
quickstart, the LangChain provider page and the Langfuse changelog mention none. What exists: a LangChain
`TypeSafeClassifier` client for the Jev API, a Langfuse option to point a "System One" connection at any
System-One-compatible base URL, and "Kev", a separate Jev-inspired open model family on Qwen (not a wrapper).
So `FallbackDecisionClient` is our own implementation (`llm/fallback.py`): the LLM picks an option key, a level
number or true/false with a confidence, and code builds the probabilities.

## Still unverified (verify before approving any task for Jev)
Approval status of our waitlist request, data-retention terms, rate limits, latency from India, gateway request
formats, and accuracy/calibration on our own data (`applypilot eval run --backend both`).


## Correction (step 1.8): which limit is which
**255 is the limit for Choice options only.** A Score question takes **2 to 10 levels** (the scorer's rubrics have 4).
`MAX_OPTIONS = 255` and `MAX_RUBRIC = 10` in `llm/decision.py` enforce both, with tests.

## Cloudflare Clef uses the same slot

Cloudflare's Clef speaks the same contract (yes/no, choice, score). Set `decision.jev` to its URL, model and
`label`, with `max_questions: 64`. See `docs/cloudflare.md` and `config.cloudflare.example.yaml`.
