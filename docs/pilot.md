# Pilot guide (4 weeks)

The web app is local to the Mac (`http://localhost:8787`). The phone uses Telegram to approve or skip. Nothing is sent
without your approval of an exact package.

## Before day 1
1. `uv run applypilot preflight` (and `--telegram` once). Fix every FAIL; read every WARN.
2. `dry_run: true` and `daily_apply_cap: 3` in config.yaml (the defaults). Confirm `data/fixed_answers.yaml` has
   `authorized_countries` and `willing_to_relocate`, and `data/resume_extras.yaml` has your LinkedIn and GitHub links.
3. `uv run applypilot run` (or the boot service). Open `http://localhost:8787` and sign in.

## Daily routine (10 to 20 minutes)
- Morning: discovery and scoring run by themselves (07:00). Telegram sends each filled package: screenshot, red and
  yellow fields, hash.
- On the phone: **Approve** a package with no red fields that looks right, or **Skip**. Approve never sends.
- On the Mac web page (`/review/<id>`): answer red fields, edit yellow ones, then Approve, then **Dry run** or **Send**.
  Sending needs `dry_run: false`, `applypilot confirm-live` (once) and the confirmation box.
- Check `/manual` once a day: apply by hand, retry, or skip. A skipped job can be brought back (`Unskip`).
- Look at `/costs` if anything feels slow or expensive.

## Weekly review (Sunday)
`uv run applypilot report --week`. Read: minutes of review per application, share filled with no manual fix, the fields
you edited by name (fix the mapper or add a fixed answer for repeats), cost per application, fabricated claims (must
be 0), duplicate or wrong submissions (must be 0), unsupported links and why, shortlist precision. `data/labels/decisions.csv`
holds every approve and skip: re-run `eval` on it before changing weights. Mark any bad submission with
`applypilot mark-wrong <job> "why"`.

## Stop rules (any one of these: `applypilot pause` first, then look)
- a wrong or duplicate submission,
- a fabricated claim in a resume or an essay,
- a captcha or login wall that was mishandled (anything but "job became manual"),
- an application that shows `needs_attention` or `submitted_unconfirmed`: check the company site or your email before
  doing anything else (the system will not retry it).
`applypilot resume` lifts the stop only after you know why it happened and have a fix and a test.

## Schedule
| Week | Mode | Cap |
|---|---|---|
| 1 | dry run only: fill and verify every form, never send | any |
| 2 | live sending, you approve every one | `daily_apply_cap: 3` |
| 3 to 4 | live sending | raise to at most 8, only if weeks 1 and 2 had no stop-rule event |
Moving to week 2: set `dry_run: false`, run `applypilot confirm-live`, run `preflight`.
