# Job discovery

Discovery finds open jobs at the companies you list, drops what does not fit your preferences, scores the rest and puts
the best on **Jobs**, where **Fill this** takes over. Everything you set on the **Discovery** page is saved to
`data/targets.yaml`, which every run reads, so there is one source of truth.

## The flow

1. **Preferences** (Discovery page, or `targets.yaml` → `search`): roles, places, level, work mode, minimum salary and
   currency, maximum posting age, preferred tech, "must mention" words, excluded title words, dealbreakers. An empty
   box allows anything. Work mode and salary only apply when a posting states them; an unknown never rejects a job.
2. **Companies**: each row is a public board on Greenhouse, Lever or Ashby. Add one by name or by pasting any job link;
   the page checks the board, shows how many jobs are open and how many fit, and only then adds it. A suggested list
   (`src/applypilot/discovery/catalog.yaml`, boards that were checked to exist) is ranked against your preferences.
   Pause, resume, run one company now, or remove it. A paused company is skipped in every run.
3. **Run**: *Find jobs now* queues a run (also once a day at `discovery_time` in `config.yaml`, default 07:00). Steps:
   fetch → rule filter → ingest (an exact repeat of a live posting is skipped, not stored twice) → score → shortlist.
4. **Understand**: each job on Jobs shows why it matches and what does not (role, level, skills, place, work mode,
   preferred tech, pay, age). The explanation is computed from the score and your preferences, not by a model.

## Run health

Every board keeps its own status (`board_status`): last run, last success, jobs fetched, new, filtered, repeats, and
consecutive failures with the last error. A failing board is shown in red with the reason and when it last worked; one
bad board never stops the others. A failed run is retried (up to 3 attempts); a run cut short by a restart is queued
again. Run output and failures are listed under *Recent runs* on the Discovery page.

## Safe editing

Saving from the page validates the file, keeps a copy as `targets.backup-<timestamp>.yaml` (newest 10) and replaces the
file atomically. **Saving rewrites the file, so comments you wrote by hand are not kept**; the copy still has them. If
the file is invalid, the page shows the one-line reason and a run refuses to start instead of searching with defaults.

## Limits

- 18 job-board systems are read (Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Recruitee, Breezy, Pinpoint, BambooHR, Teamtailor, Freshteam, Manatal, Rippling, Workday, Oracle, Zoho Recruit, Jobvite, Trakstar; details in `ats_apis.md`). A company on another system or its own careers site cannot be added.
- Fill this works for Greenhouse, Lever and Ashby jobs. Jobs from the other 15 systems show *Open and apply* (the company page); the browser extension can fill the form there.
- Workday and Oracle read at most 2000 jobs per company per run, and they use the career sites' own search endpoints, which can change without notice. Jobvite and Trakstar are read from page markup, which can break if the site changes.
- Salary is compared only when the posting lists pay.
- The schedule time is still set in `config.yaml` (`discovery_time`), not on the page.
- Scoring uses the configured model; with no model reachable, jobs wait under *Waiting to be scored*.
