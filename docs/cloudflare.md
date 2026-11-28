# Cloudflare Workers AI: Clef, Clairic and a text model on one token

One Cloudflare account and one API token (`CLOUDFLARE_API_TOKEN` in `.env`) can serve three jobs.

| Job | Model | Where it plugs in | Cost (per 1M input tokens) |
|---|---|---|---|
| **Decisions**: job scoring, form dropdown/short answers, picking resume bullets | `@cf/cloudflare/clef-flash` (9B) or `clef` (27B) | the `decision.jev` slot (it speaks the System One contract, like Jev) | $0.09 / $0.24, output not billed |
| **Writing**: essays, "Draft with AI", resume parse | `@cf/openai/gpt-oss-120b` through the OpenAI-compatible endpoint | the five `tiers` | about $0.16 in / $0.80 out (third-party listing: confirm) |
| **Reading facts out of text**: job posting facts, each with its exact quote | `@cf/cloudflare/clairic` | `extraction`, used by `job-facts` and the job page | $0.10 (field definitions count as input) |

Clef only answers typed questions (yes/no, choose one, score on a scale). Clairic only extracts typed
values. Neither writes text, so a text model is still needed for essays and the resume parse.

## Set up

1. Cloudflare dashboard: create an API token with Workers AI access; note the Account ID (an id, not a secret).
2. Copy the preset: `cp config.cloudflare.example.yaml config.yaml` (or merge its `tiers`, `decision` and `extraction`).
3. Replace `YOUR_ACCOUNT_ID` in the three places it appears.
4. Put the token in `.env`: `CLOUDFLARE_API_TOKEN=...`
5. Run `uv run applypilot cloudflare-check`. It makes one tiny real call to each piece through the app's
   own code and prints PASS / WARN / FAIL (tokens are redacted from all output).
6. Compare against your current model on your labeled jobs: `uv run applypilot eval run --backend both --record`.
7. If it looks right, approve Clef per task in the config: `decision.jev_tasks: [score, tailor_select, field_map]`.
   Until then Clef is never called, so switching the preset on changes nothing about scoring.
8. Optional: `extraction.enabled: true` for the "Facts from the posting" button and `uv run applypilot job-facts <job id>`.

## What is verified and what is not

Verified here, with mocked responses (no network):
- the System One request/response mapping through the Jev slot, the Cloudflare `result` envelope, the
  error envelope and HTTP errors (named without the token), batching at 64 questions, cost from usage;
- Clairic answers are checked by code: exact text must occur in the source (at its span), numbers must be
  numbers, dates must parse, listed items must come from the text; anything else becomes "not stated";
- the `cloudflare-check` command, the preset's safe defaults, and the job-facts page and CLI.

NOT verified until you run `cloudflare-check` with a real key:
- that Cloudflare's REST response matches the documented shape for every question type (the docs do not
  say whether the response is wrapped; both forms are handled);
- the text model id and price, and whether it enforces `json_schema` (the preset uses plain JSON, which
  the app validates itself);
- Clef's calibration on your jobs: the confidence thresholds (`decision.thresholds.jev`) are Jev's and may
  need tuning after the eval.

## Things to know

- Clairic is in preview; Cloudflare's terms allow withdrawing a model without notice. It only feeds an
  optional button, so nothing depends on it.
- Your job and profile text go to Cloudflare. Check their data terms before using it for real data.
- Free allocation (about 10,000 neurons a day) and paid limits are Cloudflare's: check your dashboard.
- Clef takes at most 64 questions per request; the adapter splits longer lists (`max_questions: 64`).
