"""Tests for the last-clean record."""

from datetime import datetime, timedelta, timezone

from src.clean_log import CleanLog
from tests.test_status_sensors import MOPPING, RETURNING_WITH_MOP, VACUUMING, vacuum

T0 = datetime(2026, 11, 30, 17, 53, tzinfo=timezone.utc)
DOCK_BUSY = '{"operating_mode":3,"sys_st":32}'
DOCKED = '{"operating_mode":3,"sys_st":13}'


def run(log, steps):
    last = None
    for minute, props in steps:
        last = log.update(vacuum(**props), T0 + timedelta(minutes=minute))
    return last


def test_full_clean_through_dock_stops(tmp_path):
    log = CleanLog(str(tmp_path))
    last = run(log, [
        (0, VACUUMING),
        (33, dict(RETURNING_WITH_MOP, Operating_Mode_Ex=DOCK_BUSY)),   # mop pick-up: still running
        (38, MOPPING),
        (42, dict(RETURNING_WITH_MOP, Operating_Mode_Ex=DOCK_BUSY)),   # pad wash
    ])
    assert last is None
    last = run(log, [(55, dict(Operating_Mode_Ex=DOCKED))])
    assert last == {"start": T0.isoformat(), "end": (T0 + timedelta(minutes=55)).isoformat(),
                    "minutes": 55, "cleaning_minutes": 37, "result": "Completed"}
    # survives a restart
    assert CleanLog(str(tmp_path)).last("DSN123") == last


def test_short_clean_is_stopped_early(tmp_path):
    # 30 Nov 14:30: schedule stopped with the robot's button after ~20 s
    last = run(CleanLog(str(tmp_path)), [(0, VACUUMING), (0.7, dict(Operating_Mode_Ex=DOCKED))])
    assert last["result"] == "Stopped early" and last["minutes"] == 1


def test_running_clean_survives_restart(tmp_path):
    run(CleanLog(str(tmp_path)), [(0, VACUUMING)])
    last = run(CleanLog(str(tmp_path)), [(20, dict(Operating_Mode_Ex=DOCKED))])
    assert last["minutes"] == 20 and last["result"] == "Completed"


def test_error_during_clean(tmp_path):
    log = CleanLog(str(tmp_path))
    errored = vacuum(**dict(VACUUMING, Error_Code=2))
    assert errored.ha_state == "error"
    log.update(vacuum(**VACUUMING), T0)
    log.update(errored, T0 + timedelta(minutes=5))
    last = log.update(vacuum(Operating_Mode_Ex=DOCKED), T0 + timedelta(minutes=9))
    assert last["result"] == "Error"


def test_no_directory_keeps_it_in_memory():
    log = CleanLog(None)
    log.update(vacuum(**VACUUMING), T0)
    assert log.update(vacuum(Operating_Mode_Ex=DOCKED), T0 + timedelta(minutes=10))["result"] == "Completed"


def test_short_outing_with_slow_return_is_stopped_early(tmp_path):
    # 1 Dec 14:30: out cleaning 61 s, then 80 s getting home = 2.4 min overall
    last = run(CleanLog(str(tmp_path)), [
        (0, VACUUMING),
        (1.0, dict(RETURNING_WITH_MOP, Operating_Mode_Ex='{"operating_mode":3,"sys_st":7}')),
        (2.4, dict(Operating_Mode_Ex=DOCKED)),
    ])
    assert last["result"] == "Stopped early" and last["minutes"] == 2
