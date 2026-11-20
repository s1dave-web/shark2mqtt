"""Schedule parsing, next start, summary and the fast-poll window."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from src.mqtt_client import MqttClient
from src.schedule import next_start, parse_schedule, seconds_until_fast_poll, summary
from src.shark_device import SharkVacuum
from tests.conftest import make_skegox_device

LONDON = ZoneInfo("Europe/London")


def entry(time="14:30", enabled=True, cleantype="deep", rooms=()):
    return {"Time": time, "Enabled": enabled, "Name": "Vacuum", "Operating_Mode": 2,
            "Mode": {"floor": "F1", "cleantype": cleantype, "type": "", "rooms": list(rooms)}}


DAILY = {d: {"value": [entry()]} for d in
         ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")}


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=LONDON)


def test_parse_skips_disabled_and_bad_entries():
    sched = {"Monday": {"value": [entry(), entry(enabled=False), entry(time="nope")]},
             "Funday": {"value": [entry()]}}
    parsed = parse_schedule(sched)
    assert len(parsed) == 1 and parsed[0].clean_type == "Vacuum + Mop"
    assert parse_schedule(None) == [] and parse_schedule("x") == []


def test_next_start_rolls_to_tomorrow_after_todays_run():
    entries = parse_schedule(DAILY)
    assert next_start(entries, at("2026-11-20T09:00"))[0] == at("2026-11-20T14:30")
    assert next_start(entries, at("2026-11-20T14:31"))[0] == at("2026-11-21T14:30")


def test_next_start_finds_next_week():
    entries = parse_schedule({"Monday": {"value": [entry("08:00")]}})
    assert next_start(entries, at("2026-11-17T09:00"))[0] == at("2026-11-23T08:00")  # Tue -> next Mon


@pytest.mark.parametrize("now, wait", [
    ("2026-11-20T14:28:00", 60.0),     # window opens 14:29
    ("2026-11-20T14:29:30", 0.0),      # inside: poll fast
    ("2026-11-20T14:34:59", 0.0),
    ("2026-11-20T14:36:00", (timedelta(hours=23, minutes=53)).total_seconds()),
])
def test_fast_poll_window(now, wait):
    assert seconds_until_fast_poll(parse_schedule(DAILY), at(now)) == wait


def test_fast_poll_window_just_after_midnight_for_yesterdays_late_clean():
    entries = parse_schedule({"Thursday": {"value": [entry("23:58")]}})
    assert seconds_until_fast_poll(entries, at("2026-11-20T00:01")) == 0.0   # Fri 00:01


@pytest.mark.parametrize("sched, text", [
    (DAILY, "Daily at 14:30 (Vacuum + Mop)"),
    ({"Monday": {"value": [entry("09:00", cleantype="dry")]},
      "Wednesday": {"value": [entry("09:00", cleantype="dry")]}}, "Mon, Wed at 09:00 (Vacuum)"),
    ({d: {"value": [entry("07:15", cleantype="wet", rooms=["AZ_4"])]} for d in
      ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")}, "Weekdays at 07:15 (Mop, 1 room)"),
    ({}, "No scheduled cleans"),
])
def test_summary(sched, text):
    assert summary(parse_schedule(sched)) == text


@pytest.mark.asyncio
async def test_schedule_sensors(mock_config):
    data = make_skegox_device()
    data["shadow"]["properties"]["reported"]["Schedule"] = {"value": DAILY}
    data["shadow"]["properties"]["reported"]["TimeZoneName"] = {"value": "Europe/London"}
    vac = SharkVacuum.from_skegox(data)
    attrs = vac.to_attributes_payload()
    assert attrs["schedule_summary"] == "Daily at 14:30 (Vacuum + Mop)"
    assert datetime.fromisoformat(attrs["next_scheduled_clean"]).strftime("%H:%M") == "14:30"
    client = MqttClient(mock_config)
    client._publish = AsyncMock()
    await client.publish_discovery(vac)
    calls = {c.args[0]: c.args[1] for c in client._publish.call_args_list}
    nxt = calls["homeassistant/sensor/shark2mqtt_DSN123_next_scheduled_clean/config"]
    assert nxt["device_class"] == "timestamp"
    assert calls["homeassistant/sensor/shark2mqtt_DSN123_schedule_summary/config"]["name"] == "Schedule"


def test_poll_loop_picks_the_soonest_window_and_ignores_robots_without_schedules(monkeypatch):
    from types import SimpleNamespace

    import src.main as main

    entries = parse_schedule(DAILY)
    robots = [SimpleNamespace(scheduled_cleans=entries, time_zone=LONDON),
              SimpleNamespace(scheduled_cleans=[], time_zone=LONDON)]

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return at("2026-11-20T14:20:00").astimezone(tz)

    monkeypatch.setattr(main, "datetime", FrozenDatetime)
    assert main._seconds_until_schedule_window(robots) == 9 * 60   # window opens 14:29
    assert main._seconds_until_schedule_window(robots[1:]) is None
