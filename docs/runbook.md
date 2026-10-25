# Runbook

## Commands (every `make` target is also a `uv run` command)
| make | uv run |
|---|---|
| `make check` | `uv run applypilot check` |
| `make lint` / `typecheck` / `test` / `fmt` | `uv run applypilot lint` / `typecheck` / `test` / `fmt` |

## Setup
1. `cp config.example.yaml config.yaml` and `cp .env.example .env`; put `ANTHROPIC_API_KEY` in `.env`.
2. `uv run applypilot host-check` (read-only report; creates `data/chrome-profile/`).
3. Profile: put your resume in `data/inbox/`, then
   `uv run applypilot profile parse data/inbox/<file>` -> review -> `uv run applypilot profile save --yes`.
   FixedAnswers go in `data/fixed_answers.yaml`, written by you only (see `FixedAnswers` for keys).

## Host readiness (macOS first host)
- [ ] Disk encryption on: `fdesetup status` says "FileVault is On."
- [ ] No sleep on power: `sudo pmset -c sleep 0` (or leave `uv run applypilot keep-awake` running)
- [ ] Dedicated Chrome profile at `data/chrome-profile/` (log into job sites there once; never your everyday profile)
- [ ] Service file generated: `uv run applypilot install-service` (written to `data/service/`, never auto-loaded;
      `run` now exists: it needs WEB_PASSWORD_HASH and SESSION_SECRET in .env, see docs/web.md)

## Decision backend
The system runs with no Jev key (fallback only). To try Jev later: put `JEV_API_KEY` in `.env`, add approved
tasks to `decision.jev_tasks`, optionally set `decision.shadow_mode: true` to compare answers in the logs.


## Poppler (`pdftotext`): needed for clean resume text
Without it the PDF parser falls back to pypdf, which merges words ("bookings16x") and degrades the profile draft.
`applypilot check` warns when it is missing.
- macOS: `brew install poppler`
- Debian/Ubuntu: `sudo apt-get install poppler-utils`
- Fedora: `sudo dnf install poppler-utils`
- Windows: `choco install poppler` or `scoop install poppler`, then make sure `pdftotext.exe` is on PATH.
Check: `pdftotext -v`.

## Pilot checks
- `applypilot preflight` (add `--telegram` for one getMe call): PASS/WARN/FAIL for keys (names only), web secrets,
  Chrome profile, migrations, profile, fixed answers, targets, caps, pause, binds, disk, last discovery. Exit 1 on FAIL.
- `applypilot rescore [--dry-run]` re-judges skipped jobs with the current weights (no model); `applypilot unskip <id>`.
- The routine for the pilot is in docs/pilot.md.

## Applying (Phase 3, Greenhouse)
```
uv run applypilot apply <link or job id>      # intake, advisory score, tailor, fill, build the package
uv run applypilot review <job id>             # the package: fields, source, flag, resume, hash
uv run applypilot review <job id> --set question_123="Yes"     # answer a red field yourself
uv run applypilot review <job id> --approve <first 12+ chars of the hash>
uv run applypilot submit <job id>             # dry run while config dry_run is true (the default)
uv run applypilot shortlist                   # also lists applications that need you
```
- `apply` never submits. A dry run fills and verifies the form but never clicks the final control.
- To really send: set `dry_run: false` in config.yaml, run `applypilot confirm-live` once (type the phrase), then
  `submit <job id> --yes`. The daily cap defaults to 3.
- `applypilot pause` is the emergency stop (`data/PAUSED`); `applypilot resume` lifts it.
- `review <id> --unapprove` withdraws an approval; `review <id> --skip` drops the job (both before sending).
- `applypilot report` (or `--week`) is the pilot scorecard; `applypilot mark-wrong <id> "why"` records a bad submit.
- Add `authorized_countries: [India]` and `willing_to_relocate: true/false` to data/fixed_answers.yaml so yes/no
  questions are answered from structure, not wording.
- Chrome uses `data/chrome-profile/` (the dedicated profile). Close any other Chrome using it first.
- A captcha, login wall, block or closed posting makes the job `manual`: apply by hand. Drafts stay
  in `review`. `apply <job id> --retry` tries again.
- If a submit ended `needs_attention` or `submitted_unconfirmed`, check your email or the company
  site before doing anything else: the application may have gone through.
