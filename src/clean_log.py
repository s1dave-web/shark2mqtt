"""Last-clean record: when the last clean started, how long it ran and how
it ended, kept across restarts in the token directory.

A clean runs from the robot leaving to clean until it's plainly docked
again (or stopped off the dock), so the dock stops between vacuuming and
mopping, the pad wash and a UV stain check all count as part of it. The
robot doesn't say why a clean ended, so the result only says what's
observable: it went into error, it stopped away from the dock, it was
over too quickly to be a real clean, or it completed.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .shark_device import SharkVacuum

logger = logging.getLogger(__name__)

FILE_NAME = "shark2mqtt_last_clean.json"
# Less time than this out cleaning and the clean was stopped, not finished
# (1 Dec: out for 61 s then home = 2.4 min overall, so count cleaning time,
# not the whole run)
SHORT_CLEAN_SECONDS = 180
# sys_st while the dock is busy with the robot (mop pick-up, pad wash)
SYS_ST_DOCK_ACTIVITY = 32

RESULTS = ["Completed", "Stopped early", "Stopped away from dock", "Error"]


class CleanLog:
    def __init__(self, directory: str | None) -> None:
        self._path = Path(directory) / FILE_NAME if directory else None
        self._running: dict[str, dict[str, Any]] = {}
        self._last: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self._path or not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text())
            self._last = data.get("last", {})
            self._running = data.get("running", {})
        except (OSError, ValueError):
            logger.warning("Couldn't read %s; starting a fresh clean log", self._path)

    def _save(self) -> None:
        if not self._path:
            return
        try:
            self._path.write_text(json.dumps({"last": self._last, "running": self._running}))
        except OSError:
            logger.warning("Couldn't write %s", self._path, exc_info=True)

    def last(self, dsn: str) -> dict[str, Any] | None:
        return self._last.get(dsn)

    def update(self, device: SharkVacuum, now: datetime | None = None) -> dict[str, Any] | None:
        """Follow the robot's state; returns the last finished clean."""
        now = now or datetime.now(timezone.utc)
        dsn, state = device.dsn, device.ha_state
        run = self._running.get(dsn)
        if run is None:
            if state == "cleaning":
                self._running[dsn] = {"start": now.isoformat(), "error": False,
                                      "cleaning_s": 0.0, "seen": now.isoformat()}
                self._save()
            return self.last(dsn)

        # time spent out cleaning, counted between polls
        seen = datetime.fromisoformat(run.get("seen", run["start"]))
        if run.get("was_cleaning", True):
            run["cleaning_s"] = run.get("cleaning_s", 0.0) + max(0.0, (now - seen).total_seconds())
        run["seen"] = now.isoformat()
        run["was_cleaning"] = state == "cleaning"

        if state == "error":
            if not run["error"]:
                run["error"] = True
                self._save()
            return self.last(dsn)
        ended_docked = state == "docked" and device.sys_st != SYS_ST_DOCK_ACTIVITY
        ended_away = state == "idle"
        if not (ended_docked or ended_away):
            return self.last(dsn)

        start = datetime.fromisoformat(run["start"])
        seconds = max(0, (now - start).total_seconds())
        if run["error"]:
            result = "Error"
        elif ended_away:
            result = "Stopped away from dock"
        elif run.get("cleaning_s", seconds) < SHORT_CLEAN_SECONDS:
            result = "Stopped early"
        else:
            result = "Completed"
        self._last[dsn] = {
            "start": run["start"],
            "end": now.isoformat(),
            "minutes": round(seconds / 60),
            "cleaning_minutes": round(run.get("cleaning_s", seconds) / 60),
            "result": result,
        }
        del self._running[dsn]
        self._save()
        logger.info("Clean finished on %s: %s after %d min", device.dsn, result, round(seconds / 60))
        return self._last[dsn]
