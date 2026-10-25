# ATS public APIs: verified 2026-10-25

Sources: Greenhouse (docs.greenhouse.io/job-board.html), Lever (github.com/lever/postings-api),
Ashby (developers.ashbyhq.com/docs/public-job-posting-api). Fixtures in `tests/fixtures/ats/` are trimmed
real responses recorded the same day from Stripe (Greenhouse), Spotify (Lever) and Ashby's own board.

| | Greenhouse | Lever | Ashby |
|---|---|---|---|
| List | `GET boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true` | `GET api.lever.co/v0/postings/{site}?mode=json&skip&limit` (EU: `api.eu.lever.co`) | `GET api.ashbyhq.com/posting-api/job-board/{board}?includeCompensation=true` |
| One job | `GET .../jobs/{id}` | `GET .../postings/{site}/{id}` | none (find in the list) |
| Auth for reads | none | none | none |
| Job id | `id` (numeric) | `id` (uuid) | `id` in real responses; the docs omit it, so we fall back to the uuid in `jobUrl` |
| Form questions | **yes**: `GET .../jobs/{id}?questions=true` -> `questions`, `location_questions`, `compliance` (EEOC), field types `input_text`, `input_file`, `textarea`, `multi_value_single_select`, `multi_value_multi_select`, `input_hidden` | **no** (docs: custom questions are not exposed) | **no** |
| Submit via API | `POST` needs the employer's API key (HTTP Basic) | `POST ...?key=` needs the employer's API key; 2 req/s limit | **no public endpoint for third parties** |

Consequences for the design:
- Discovery is fully public and keyless for all three.
- No ATS lets a third party submit through the API, so every application is filled and submitted in the
  browser (Phase 3 for Greenhouse; Lever and Ashby forms are read from the page in Phase 5). This also answers the
  open question in the spec: Ashby's submit endpoint is NOT usable by third parties.
- Greenhouse `compliance` questions (veteran, disability, gender, race) are marked `sensitive` in the schema so only
  FixedAnswers can fill them.
- Greenhouse `absolute_url` can point at the company's own site (`stripe.com/jobs/search?gh_jid=...`); we keep it as
  `url` and build `apply_url` as `boards.greenhouse.io/{board}/jobs/{id}`.
- Descriptions are untrusted: HTML is converted to text and zero-width/bidi characters are stripped. The full
  integrity gate (hidden text, instruction detection) arrives with link intake in Phase 3.
- Greenhouse `demographic_questions` (the newer voluntary survey) has no `fields`: each question is
  `{id, label, required, type, answer_options:[{id,label,decline_to_answer}]}`. The adapter reads them as sensitive
  `compliance` fields named `demographic_question_<id>`. Seen on 6 of 24 recorded boards (2026-10-25). The name is
  the form's convention as far as the API shows; it is not verified against the live page.
