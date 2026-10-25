"""Alerts: the worker heartbeat went stale, discovery has not succeeded for too long. Each condition
alerts once when it starts and once when it clears, not every minute."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from applypilot.core.config import AlertConfig
from applypilot.web import heartbeat
from applypilot.web.app import last_task_end


class Watchdog:
    def __init__(
        self,
        factory: sessionmaker[Session],
        data_dir: Path,
        cfg: AlertConfig,
        clock: Callable[[], float],
    ) -> None:
        self._factory, self._dir, self._cfg, self._clock = factory, data_dir, cfg, clock
        self._active: set[str] = set()

    def conditions(self) -> dict[str, str]:
        now = self._clock()
        out: dict[str, str] = {}
        age = heartbeat.age_seconds(heartbeat.read(self._dir), now)
        if age is None:
            out["worker"] = "The worker has not reported in (no heartbeat)."
        elif age > self._cfg.worker_stale_seconds:
            out["worker"] = f"The worker has been silent for {int(age)} seconds."
        with self._factory() as s:
            last = last_task_end(s, "discover")
        limit = timedelta(hours=self._cfg.discovery_max_age_hours)
        if last is None or datetime.fromtimestamp(now, UTC) - datetime.fromisoformat(last) > limit:
            out["discovery"] = (
                f"No discovery has succeeded in the last {self._cfg.discovery_max_age_hours} hours."
            )
        return out

    def evaluate(self) -> list[str]:
        """Messages for conditions that just started or just cleared."""
        now_bad = self.conditions()
        msgs = [f"ALERT: {text}" for key, text in now_bad.items() if key not in self._active]
        msgs += [f"Recovered: {key}." for key in sorted(self._active - set(now_bad))]
        self._active = set(now_bad)
        return msgs
