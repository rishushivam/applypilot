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

## Added 2026-10-29: fifteen more job-board systems (read only)

Each was probed live with real companies, then built as an adapter (`src/applypilot/discovery/<name>.py`) with a
trimmed real response in `tests/fixtures/ats/`. None of them lets a third party read the application form, so jobs
from these are opened on the company page; only Greenhouse, Lever and Ashby have the Fill this form filler
(`registry.FILLABLE`).

| ATS | How the list is read | Board name in targets.yaml | Text of the job | Notes |
|---|---|---|---|---|
| Workable | `POST apply.workable.com/api/v3/accounts/{slug}/jobs` | slug | one request per job (`/api/v2/.../jobs/{code}`) | public API |
| SmartRecruiters | `GET api.smartrecruiters.com/v1/companies/{id}/postings` | company id | one request per job | official API |
| Recruitee | `GET {slug}.recruitee.com/api/offers/` | slug | in the list | has salary |
| Breezy HR | `GET {slug}.breezy.hr/json` | slug | one request per job (page JSON-LD) | |
| Pinpoint | `GET {slug}.pinpointhq.com/postings.json` | slug | in the list | custom careers domains cannot be matched |
| BambooHR | `GET {slug}.bamboohr.com/careers/list` | slug | one request per job | |
| Teamtailor | `GET {slug}.teamtailor.com/jobs.rss` | slug | in the feed | custom domains cannot be matched |
| Freshteam | `GET {slug}.freshteam.com/hire/widgets/jobs.json` | full subdomain | in the list | |
| Manatal | `GET www.careers-page.com/api/v1.0/c/{slug}/jobs/` | slug | in the list | follows `next` |
| Rippling | `GET api.rippling.com/platform/api/ats/v1/board/{slug}/jobs` | slug | one request per job | |
| Zoho Recruit | JSON inside the careers page (`<input id="jobs">`) | `org` (.com), `org.in`, `org.eu` | in the page | no API: page parse |
| Jobvite | HTML list `jobs.jobvite.com/{id}/jobs` | company id | one request per job (JSON-LD) | regex on markup: fragile |
| Trakstar | HTML list `{slug}.hire.trakstar.com/jobs` | slug | one request per job (JSON-LD) | regex on markup: fragile |
| Workday | `POST {tenant}.wd{N}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs` | `tenant.wdN.site` | one request per job | the career site's own search endpoint, not a documented API; the server returns 20 per page, so a run reads at most 2000 jobs (about 100 requests) |
| Oracle Cloud HCM | `GET {host}.fa.{dc}.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions` | `host.dc.site` (e.g. `hcbt.em2.CX`) | one request per job | own search endpoint, not documented; at most 2000 jobs per run |

How discovery uses them:
- Jobs whose list has no text are filled in after the rule filter, only for postings not seen before, at most 100
  requests per board per run (`pipeline.fill_descriptions`). Text already stored is reused. A failed fetch leaves that
  posting for the next run and never fails the board.
- Workday and Oracle boards cannot be guessed from a company name: paste a link to one of its jobs.
- The HTTP client reads only these hosts (exact names and `*.recruitee.com`-style company subdomains matched on a dot
  boundary), over https, to public addresses, with byte and time caps.
