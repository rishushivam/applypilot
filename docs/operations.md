# Operations

Day-to-day running is in docs/runbook.md and docs/pilot.md. This page covers what keeps it healthy.

## Backups
`applypilot run` makes one nightly at 03:00 local time (`applypilot backup` does it by hand). Written to
`data/backups/`, owner-only, newest 14 of each kind kept:
- `db-<stamp>.sqlite`: SQLite online backup (consistent while the app writes)
- `resumes-<stamp>.tar.gz`: tailored resumes and application evidence
- `files-<stamp>.tar.gz`: fixed_answers.yaml, resume_extras.yaml, targets.yaml, resume template

Never included: `.env`, the Chrome profile, logs. Copy `data/backups/` somewhere off the Mac now and then
(the backup is on the same disk as the data).

Restore: stop `applypilot run`; copy the chosen `db-*.sqlite` over `data/db.sqlite`; `tar xzf` the others
inside `data/`; start `applypilot run`. Run `applypilot preflight` after.

## Logs
`data/logs/applypilot.jsonl` rotates at 5 MB, keeping five older files (`.1` to `.5`). Never contains field
values from FixedAnswers.

## Weekly summary
Sundays 20:00 the runner sends a Telegram summary: jobs found, scored, applied, costs this week and total,
and the age of the last backup (it warns if no backup in over 36 hours).

## Snapshot refresh (Lever and Ashby readers)
Sites change their markup. To keep the readers honest:
1. `applypilot snapshot-form <apply url> --ats lever --name paytm-backend` records the page read-only into
   `tests/fixtures/forms/` (scripts, hidden values, e-mails and phone numbers removed) with the schema the
   reader produced. Open both files and check them before committing. The link is checked by the same
   intake rules (public, supported hosts only).
2. `applypilot snapshot-check` re-reads every saved snapshot with the current reader and compares.
3. If a site changed: re-record that snapshot, look at the diff, fix the reader if it regressed.
Target set for acceptance (A1.3): 10 Lever, 10 Ashby. NOT yet recorded: it needs live access (say "go live").

## Pinned upgrade procedure
Dependencies are pinned by `uv.lock`. To upgrade: `uv lock --upgrade-package <name>`, then
`uv run ruff check . && uv run mypy src tests && uv run pytest`, then `applypilot snapshot-check`, then one
dry-run `apply` on a known Greenhouse job, then commit `uv.lock`. Upgrade Playwright and Chrome separately,
and re-run the dry-run, since the driver depends on page behaviour. Roll back with `git checkout uv.lock && uv sync`.

## Definition of done (spec 14), checklist
- [ ] Nightly backup produced and a restore tried on a copy
- [ ] A week of `applypilot run` without a crash, weekly summary received
- [ ] Greenhouse, Lever and Ashby each: at least 3 dry-run packages reviewed on the phone, edited, approved
- [ ] Real sends only after `confirm-live`; every one confirmed on the company site or by e-mail
- [ ] `applypilot report --week` shows no wrong submits (or each is marked and understood)
- [ ] 10+10 snapshots recorded and `snapshot-check` passes
- [ ] All tests, ruff and mypy green (not run since Phase 4.5; run them before calling this done)
