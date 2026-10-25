"""A separate worker process for the resilience test: submits one approved job, then is killed.

usage: python tests/helpers_worker.py <sqlite path> <job id> <shots dir> <profile dir>
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

from applypilot.apply import service
from applypilot.apply.browser import FormBrowser
from applypilot.core.db import make_engine, make_session_factory, session_scope, sqlite_url


def main() -> None:
    db, job_id, shots, profile = sys.argv[1:5]
    factory = make_session_factory(make_engine(sqlite_url(Path(db))))
    with session_scope(factory) as s:
        service.submit(
            s, job_id,
            open_driver=lambda: FormBrowser(Path(profile), allow_local=True),
            shots_dir=Path(shots), dry_run=False, daily_cap=15, today=date.today(),
        )  # fmt: skip


if __name__ == "__main__":
    main()
