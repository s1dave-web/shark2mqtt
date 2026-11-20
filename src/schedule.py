"""The robot's cleaning schedule: next start time, a readable summary, and
the window around a scheduled start in which to poll quickly.

The schedule comes from the Schedule property, one entry list per weekday:

    {"Monday": {"value": [{"Time": "14:30", "Enabled": true, "Name": "Vacuum",
                           "Operating_Mode": 2,
                           "Mode": {"cleantype": "deep", "rooms": []}}]}, ...}

Times are local to the robot (TimeZoneName, e.g. "Europe/London").
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
CLEAN_TYPES = {"deep": "Vacuum + Mop", "dry": "Vacuum", "wet": "Mop"}

# Poll quickly from shortly before a scheduled start until a few minutes
# after it (or until the robot is seen cleaning, whichever comes first).
FAST_POLL_BEFORE = timedelta(seconds=60)
FAST_POLL_AFTER = timedelta(minutes=5)


@dataclass(frozen=True)
class ScheduledClean:
    day: int            # 0 = Monday
    hour: int
    minute: int
    name: str
    clean_type: str     # "Vacuum + Mop" / "Vacuum" / "Mop" / raw value
    rooms: tuple[str, ...]


def parse_schedule(schedule: Any) -> list[ScheduledClean]:
    """Enabled schedule entries; malformed ones are skipped."""
    if not isinstance(schedule, dict):
        return []
    out = []
    for day_name, day in schedule.items():
        if day_name not in DAYS:
            continue
        entries = day.get("value") if isinstance(day, dict) else day
        for e in entries or []:
            if not isinstance(e, dict) or not e.get("Enabled"):
                continue
            try:
                hour, minute = (int(x) for x in str(e.get("Time", "")).split(":")[:2])
            except ValueError:
                continue
            if not (0 <= hour < 24 and 0 <= minute < 60):
                continue
            mode = e.get("Mode") if isinstance(e.get("Mode"), dict) else {}
            raw_type = str(mode.get("cleantype") or "")
            out.append(ScheduledClean(
                day=DAYS.index(day_name), hour=hour, minute=minute,
                name=str(e.get("Name") or "Clean"),
                clean_type=CLEAN_TYPES.get(raw_type, raw_type or "Clean"),
                rooms=tuple(str(r) for r in mode.get("rooms") or []),
            ))
    return sorted(out, key=lambda s: (s.day, s.hour, s.minute))


def robot_tz(name: Any) -> tzinfo | None:
    """The robot's time zone, or None (then the host's local time is used)."""
    if isinstance(name, str) and name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            logger.debug("Unknown robot time zone %r", name)
    return None


def _starts_around(entries: list[ScheduledClean], now: datetime) -> list[datetime]:
    """Start times from yesterday to a week ahead, in ``now``'s time zone."""
    out = []
    for offset in range(-1, 8):
        date = (now + timedelta(days=offset)).date()
        for s in entries:
            if date.weekday() == s.day:
                out.append(datetime(date.year, date.month, date.day, s.hour, s.minute, tzinfo=now.tzinfo))
    return sorted(out)


def next_start(entries: list[ScheduledClean], now: datetime) -> tuple[datetime, ScheduledClean] | None:
    """The next scheduled start after ``now`` (aware datetime) and its entry."""
    best = None
    for offset in range(0, 8):
        date = (now + timedelta(days=offset)).date()
        for s in entries:
            if date.weekday() != s.day:
                continue
            start = datetime(date.year, date.month, date.day, s.hour, s.minute, tzinfo=now.tzinfo)
            if start > now and (best is None or start < best[0]):
                best = (start, s)
        if best:
            return best
    return best


def seconds_until_fast_poll(entries: list[ScheduledClean], now: datetime) -> float | None:
    """0 while inside a scheduled start's fast-poll window, else seconds until
    the next window opens; None if there is no schedule."""
    for start in _starts_around(entries, now):
        opens, closes = start - FAST_POLL_BEFORE, start + FAST_POLL_AFTER
        if opens <= now <= closes:
            return 0.0
        if opens > now:
            return (opens - now).total_seconds()
    return None


def summary(entries: list[ScheduledClean]) -> str:
    """e.g. "Daily at 14:30 (Vacuum + Mop)" or "Mon, Wed at 09:00 (Vacuum)"."""
    if not entries:
        return "No scheduled cleans"
    groups: dict[tuple[int, int, str, tuple[str, ...]], list[int]] = {}
    for s in entries:
        groups.setdefault((s.hour, s.minute, s.clean_type, s.rooms), []).append(s.day)
    parts = []
    for (hour, minute, clean_type, rooms), days in sorted(groups.items()):
        days = sorted(set(days))
        if len(days) == 7:
            when = "Daily"
        elif days == [0, 1, 2, 3, 4]:
            when = "Weekdays"
        elif days == [5, 6]:
            when = "Weekends"
        else:
            when = ", ".join(DAYS[d][:3] for d in days)
        what = clean_type + (f", {len(rooms)} room{'s' if len(rooms) != 1 else ''}" if rooms else "")
        parts.append(f"{when} at {hour:02d}:{minute:02d} ({what})")
    return "; ".join(parts)
