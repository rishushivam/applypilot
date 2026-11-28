# ApplyPilot

ApplyPilot finds jobs on company job boards, scores them against your profile, tailors a resume for the good
ones, and fills the application form for you. **It never submits anything on its own.** You review every filled
package, approve it, and only then can it be sent (and only after you turn live sending on).

- Runs on your own Mac, with a local web app at `http://localhost:8787`.
- Your phone gets Telegram messages to approve or skip each package (optional).
- Supported boards: Greenhouse, Lever and Ashby. Other sources are being added.

## Requirements

- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- Google Chrome (the tool drives its own Chrome profile)
- Poppler, for clean resume text: `brew install poppler` (macOS). Check with `pdftotext -v`.
- An Anthropic API key (or a Groq / other OpenAI-compatible key, see [Model setup](#model-setup))

## Quick start

```bash
uv sync                                   # install dependencies (uses uv.lock)
cp config.example.yaml config.yaml        # behaviour settings
cp .env.example .env                      # secrets (never commit this file)
```

Open `.env` and set at least `ANTHROPIC_API_KEY`. Then check the machine:

```bash
uv run applypilot host-check              # python, Chrome, disk encryption, sleep settings
uv run applypilot preflight               # PASS / WARN / FAIL for everything the pilot needs
```

Fix every FAIL before going further. `preflight` prints names only, never values.

## Set up your profile

The profile is what every score, tailored resume and form answer is built from. Nothing is saved until you
review it.

1. **Put your resume in the inbox** (PDF or text):

   ```bash
   mkdir -p data/inbox
   cp ~/Documents/resume.pdf data/inbox/
   ```

2. **Parse it into a draft.** Nothing is saved yet:

   ```bash
   uv run applypilot profile parse data/inbox/resume.pdf
   ```

3. **Review the draft** and check names, dates, skills and links against your real resume:

   ```bash
   uv run applypilot profile show
   ```

4. **Save it** once you are happy with it. This creates a new profile version:

   ```bash
   uv run applypilot profile save --yes
   ```

5. **Add your fixed answers.** Copy the example and fill in only what you want answered automatically. Blank
   fields stay empty and are flagged red for you to answer by hand:

   ```bash
   cp data/fixed_answers.example.yaml data/fixed_answers.yaml
   ```

   Important keys: `authorized_countries` (for example `[India]`), `willing_to_relocate`, `needs_sponsorship`,
   `notice_period`, `salary_expectation`. The file is yours; no model reads or writes it.

6. **Add links** that forms ask for (LinkedIn, GitHub, portfolio) to `data/resume_extras.yaml`.

Re-run steps 1 to 4 whenever your resume changes. Each save is a new version, so older versions are kept.

## Choose the companies to watch

Copy the example and list the boards you want:

```bash
cp data/targets.example.yaml data/targets.yaml
```

Each company is one line, using the board name from its job URL:

```yaml
companies:
  - {name: Stripe, ats: greenhouse, board: stripe}
  - {name: Spotify, ats: lever, board: spotify}
search:
  roles: ["backend engineer", "software engineer"]
  locations: ["India", "remote"]
  seniority: [mid, senior]
  excluded_keywords: ["clearance"]
```

`ats` is `greenhouse`, `lever` or `ashby`. Empty `roles` or `locations` means "any".

## Set up the web app and Telegram (optional, for `run`)

```bash
uv run applypilot web-password            # prints WEB_PASSWORD_HASH=...; paste it into .env
uv run applypilot gen-secret              # prints SESSION_SECRET=...; paste it into .env
```

For Telegram, create a bot with @BotFather, then put `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_CHAT_ID` in `.env`.

Sign in to job sites once in the tool's own Chrome profile. Your everyday Chrome profile is not used:

```bash
uv run applypilot chrome                  # opens Chrome; sign in to LinkedIn and the sites you use
```

Close that Chrome window before running `apply` or `handoff`. A profile has one owner.

## Run it

### One-off commands

| Goal | Command |
|---|---|
| Find new jobs on all enabled boards | `uv run applypilot discover` |
| Find jobs on one board only | `uv run applypilot discover --only stripe` |
| Score new jobs | `uv run applypilot score` (add `--limit 50` to cap it) |
| Find, score and show the shortlist | `uv run applypilot daily` |
| Show shortlisted and uncertain jobs | `uv run applypilot shortlist` |
| Tailor your resume to one job (PDF + provenance report) | `uv run applypilot tailor <job id>` |
| Prepare an application for review (never submits) | `uv run applypilot apply <job link or id>` |
| Show the review package | `uv run applypilot review <job id>` |
| Answer a field yourself | `uv run applypilot review <job id> --set question_123="Yes"` |
| Approve the exact package | `uv run applypilot review <job id> --approve <hash>` |
| Drop a job | `uv run applypilot review <job id> --skip` |
| Send (or rehearse while `dry_run` is on) | `uv run applypilot submit <job id>` |
| Fill an approved form, then solve the captcha and press Submit yourself | `uv run applypilot handoff <job id>` |
| Weekly scorecard | `uv run applypilot report --week` |

Job ids can be shortened to any unique part of the id.

### The long-running app

```bash
uv run applypilot run                     # web app, worker, 07:00 daily scheduler, Telegram bot, alerts
uv run applypilot run --no-telegram       # same, without the Telegram bot
```

Then open `http://localhost:8787` and sign in with the password you set. One `run` per data folder; a second one
refuses to start. To keep the Mac awake while it runs: `uv run applypilot keep-awake`. To start at boot:
`uv run applypilot install-service` writes the service file to `data/service/`; it is never loaded for you.

### Browser extension (optional)

The `extension/` folder is a Chrome extension that sends job pages to the app. Print its token with
`uv run applypilot ext-token` and paste it into the extension's options once.

## The daily routine

1. `discover` and `score` run by themselves at 07:00 when `run` is active (or run `daily` by hand).
2. Look at the shortlist. Skip what does not fit.
3. For each job you want: `apply <job>`, then `review <job>`. Fix red fields with `--set`, or in the web app.
4. Approve the package with its hash. Approve never sends.
5. `submit <job>`. While `dry_run` is true (the default) this only rehearses the form and never clicks the final control.

Check `/manual` in the web app once a day for jobs that need you to apply by hand. Use `apply <job> --retry` to try
them again.

## Going live (sending real applications)

The default is safe: `dry_run: true` in `config.yaml`. To send real applications:

1. Run dry runs for at least a week and read every package.
2. Set `dry_run: false` in `config.yaml`.
3. Run `uv run applypilot confirm-live` once and type the phrase it asks for.
4. Send with `uv run applypilot submit <job id> --yes`.

The daily cap is `daily_apply_cap` (default 3). Raise it only after the pilot has gone well. The full week-by-week
plan and stop rules are in [docs/pilot.md](docs/pilot.md).

Emergency stop: `uv run applypilot pause` (`apply` and `submit` refuse until `resume`).
If a submit ends as `needs_attention` or `submitted_unconfirmed`, check the company site or your email before
anything else. The application may already have gone through.

If a submission was wrong: `uv run applypilot mark-wrong <job id> "why"`. The count must stay at zero.

## Model setup

Models and prices are set per task in `config.yaml` under `tiers:`:

- `score`, `map`: cheap model for scoring and form mapping
- `tailor`, `agent`, `parse`: stronger model for resume tailoring, the form agent and profile parsing

To use Groq or another OpenAI-compatible provider, copy `config.groq.example.yaml` values into `config.yaml`
and set `GROQ_API_KEY` in `.env`. Other examples: `config.gemini.example.yaml`, `config.cloudflare.example.yaml`
(see [docs/cloudflare.md](docs/cloudflare.md)). Jev is an optional decision backend; see
[docs/jev.md](docs/jev.md).

## Data and backups

Everything personal lives in `data/` (ignored by git): the database, resumes, your profile, fixed answers,
targets, logs and the Chrome profile. `.env` and `config.yaml` are also ignored.

- `applypilot backup` makes a backup now. `applypilot run` also backs up nightly at 03:00 to `data/backups/`.
- Copy `data/backups/` off the Mac now and then. Restore steps are in [docs/operations.md](docs/operations.md).

## Checks and development

```bash
uv run applypilot check                   # ruff + mypy + pytest (no live calls)
uv run applypilot lint                    # ruff check and format check
uv run applypilot typecheck               # mypy
uv run applypilot test                    # pytest
uv run applypilot fmt                     # auto-fix with ruff
uv run applypilot eval run                # live scoring eval; calls the real model and costs money
```

`make check`, `make lint`, `make test` and the other targets are thin wrappers around the commands above.

## Project layout

```
src/applypilot/    application code (cli.py is the entry point)
  discovery/       job boards and ATS adapters
  scoring/         scoring and the shortlist
  tailor/          resume tailoring and the provenance checker
  apply/           form reading, filling, review packages and submit
  profile/         resume parsing and the profile schema
  web/             local web app and templates
  worker/          background jobs and the daily scheduler
extension/         Chrome extension
prompts/           model prompts
tests/             unit and adapter tests, with recorded fixtures
docs/              runbook, pilot guide, operations, web, discovery and more
```

## Documentation

- [docs/runbook.md](docs/runbook.md): setup, host readiness, applying step by step
- [docs/pilot.md](docs/pilot.md): four-week pilot plan and stop rules
- [docs/operations.md](docs/operations.md): backups, logs, restore, upgrades
- [docs/web.md](docs/web.md): web app, phone access, Telegram
- [docs/discovery.md](docs/discovery.md) and [docs/ats_apis.md](docs/ats_apis.md): job sources
- [docs/tailoring.md](docs/tailoring.md) and [docs/scoring.md](docs/scoring.md): how resumes and scores are built
- [docs/apply.md](docs/apply.md): how forms are filled and checked

## Safety

- Nothing is submitted without your approval of an exact, hashed package.
- Resumes and essays may only use facts from your profile. The provenance report lists every claim and its source.
- Secrets stay in `.env`. The tool never prints values, only names.
- Captchas, login walls and blocks hand the job to you as `manual`. The tool never solves them.
