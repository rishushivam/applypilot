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
      do not load it before Phase 4, `run` does not exist yet)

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
