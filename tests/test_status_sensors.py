"""Readable status sensors (words instead of OK/Problem) and lifetime stats.

Values mirror an RV3023XEUK during a vacuum-then-mop clean: the mop pad and
the robot's water tank come off for the carpet pass and go back on to mop.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from src.mqtt_client import MqttClient
from src.shark_device import SharkVacuum
from tests.conftest import make_skegox_device


def vacuum(**reported) -> SharkVacuum:
    data = make_skegox_device(operating_mode=reported.pop("operating_mode", 0))
    rep = data["shadow"]["properties"]["reported"]
    rep["DockedStatus"]["value"] = reported.pop("docked", 1)
    for key, value in reported.items():
        rep[key] = {"value": value}
    return SharkVacuum.from_skegox(data)


MOPPING = dict(operating_mode=8, docked=0, MopPlateAttached=True, WaterTankInstalled=True,
               Water_Tank_Empty=False, CleaningParameters='{"Wet":1,"Dry":0,"Deep":1,"CleanStage":2}')
VACUUMING = dict(operating_mode=8, docked=0, MopPlateAttached=False, WaterTankInstalled=False,
                 CleaningParameters='{"Wet":0,"Dry":1,"Deep":1,"CleanStage":2}')


@pytest.mark.parametrize("props, expected", [
    ({}, "Docked"),
    (VACUUMING, "Vacuuming"),
    (MOPPING, "Mopping"),
    (dict(operating_mode=2, docked=0), "Cleaning"),      # no CleaningParameters
    (dict(operating_mode=3, docked=0), "Returning"),
])
def test_cleaning_phase(props, expected):
    assert vacuum(**props).cleaning_phase == expected


def test_mop_pad_and_robot_tank_follow_the_phase():
    mop, vac = vacuum(**MOPPING), vacuum(**VACUUMING)
    assert (mop.mop_pad, mop.robot_water_tank) == ("Attached", "OK")
    assert (vac.mop_pad, vac.robot_water_tank) == ("Removed", "Removed")
    assert vacuum(WaterTankInstalled=True, Water_Tank_Empty=True).robot_water_tank == "Empty"


@pytest.mark.parametrize("value, health", [(0, "Good"), (False, "Good"), (1, "Replace"), ("true", "Replace")])
def test_battery_health(value, health):
    assert vacuum(ReplaceBattery=value).battery_health == health


def test_recharge_and_resume_wording():
    v = vacuum(RecommendRandR=False, Recharge_Resume=True)
    assert (v.recharge_resume_suggested, v.recharge_resume) == ("No", "On")


def test_missing_data_reads_as_unknown():
    v = vacuum()
    assert v.mop_pad is None and v.robot_water_tank is None and v.recharge_resume is None
    assert v.total_cleans is None and v.cleaning_rooms is None


def test_lifetime_stats():
    data = make_skegox_device()
    data["shadow"]["properties"]["reported"]["total_statistics"] = {
        "cleanTimeMin": {"value": 73}, "cleanAreaSqft": {"value": 4330}, "cleanCount": {"value": 15}}
    v = SharkVacuum.from_skegox(data)
    assert (v.total_cleans, v.total_clean_minutes, v.total_clean_area_sqft) == (15, 73, 4330.0)


def _areas_vacuum(reported, rep_at, desired=None, des_at="", cleaning=True):
    data = make_skegox_device(operating_mode=2 if cleaning else 0)
    props = data["shadow"]["properties"]
    props["reported"]["DockedStatus"]["value"] = 0 if cleaning else 1
    props["reported"]["AreasToClean_V3"] = {"value": reported, "updatedAt": rep_at}
    if desired is not None:
        props.setdefault("desired", {})["AreasToClean_V3"] = {"value": desired, "updatedAt": des_at}
    v = SharkVacuum.from_skegox(data)
    v.room_name_map = {"AZ_3": "Hallway", "AZ_4": "Kitchen"}
    return v


HALL = '{"areas_to_clean":{"UserRoom":["AZ_3"]},"clean_count":1,"floor_id":"F","cleantype":"deep"}'


@pytest.mark.parametrize("kwargs, rooms", [
    # the robot echoes the room clean on the reported side
    (dict(reported=HALL, rep_at="2026-11-21T10:30:00Z"), ["Hallway"]),
    # not echoed yet, but a room clean was requested after the last reset
    (dict(reported="*", rep_at="2026-11-21T09:00:00Z", desired=HALL, des_at="2026-11-21T10:30:00Z"), ["Hallway"]),
    # an old room request, older than the last reset: a whole-home clean
    (dict(reported="*", rep_at="2026-11-21T11:00:00Z", desired=HALL, des_at="2026-11-21T10:30:00Z"), None),
    # not cleaning: no rooms
    (dict(reported=HALL, rep_at="2026-11-21T10:30:00Z", cleaning=False), None),
])
def test_cleaning_rooms(kwargs, rooms):
    assert _areas_vacuum(**kwargs).cleaning_rooms == rooms


@pytest.mark.asyncio
async def test_discovery_uses_words_and_retracts_old_binary_sensors(mock_config):
    client = MqttClient(mock_config)
    client._publish = AsyncMock()
    await client.publish_discovery(vacuum(**MOPPING, ReplaceBattery=0, RecommendRandR=False, Recharge_Resume=True))
    calls = {c.args[0]: c.args[1] for c in client._publish.call_args_list}

    def cfg(key, domain="sensor"):
        return next(p for t, p in calls.items() if t.endswith(f"/{domain}/shark2mqtt_" + t.split("shark2mqtt_")[1])
                    and t.endswith(f"_{key}/config"))

    health = cfg("battery_health")
    assert health["device_class"] == "enum" and health["options"] == ["Good", "Replace"]
    assert cfg("cleaning_phase")["options"][:4] == ["Docked", "Starting clean", "Vacuuming", "Mopping"]
    assert cfg("mop_pad")["value_template"] == "{{ value_json.mop_pad }}"
    for old in ("replace_battery", "recommend_randr"):
        assert cfg(old, "binary_sensor") == ""
    # no lifetime stats reported -> those sensors are retracted, not left unknown
    assert cfg("total_cleans") == ""


@pytest.mark.asyncio
async def test_area_is_published_in_square_feet_for_ha_to_convert(mock_config):
    data = make_skegox_device()
    data["shadow"]["properties"]["reported"]["total_statistics"] = {"cleanAreaSqft": {"value": 4330}}
    client = MqttClient(mock_config)
    client._publish = AsyncMock()
    await client.publish_discovery(SharkVacuum.from_skegox(data))
    area = next(c.args[1] for c in client._publish.call_args_list
                if c.args[0].endswith("_total_clean_area_sqft/config"))
    assert (area["unit_of_measurement"], area["device_class"]) == ("ft²", "area")


@pytest.mark.asyncio
async def test_discovery_republishes_when_new_data_appears(mock_config):
    client = MqttClient(mock_config)
    client._publish = AsyncMock()
    await client.publish_discovery(vacuum())
    first = client._publish.await_count
    await client.publish_discovery(vacuum())                 # nothing new: skipped
    assert client._publish.await_count == first
    await client.publish_discovery(vacuum(MopPlateAttached=True))  # mop pad now known
    assert client._publish.await_count > first


@pytest.mark.parametrize("code, text", [(0, "No code"), (8, "Code 8"), (20, "Find robot")])
def test_warning_text_names_the_code(code, text):
    assert vacuum(Warning_Code=code).warning_text == text


def test_known_warning_codes_get_their_meaning(monkeypatch):
    monkeypatch.setitem(__import__("src.const", fromlist=["WARNING_CODES"]).WARNING_CODES, 99, "Test warning")
    assert vacuum(Warning_Code=99).warning_text == "Test warning"


@pytest.mark.asyncio
async def test_alert_and_button_names(mock_config):
    from tests.test_shark_device import make_wet_dry_vacuum

    client = MqttClient(mock_config)
    client._publish = AsyncMock()
    dev = make_wet_dry_vacuum()
    dev.rooms = ["Lounge"]  # the clean-mode controls are published with rooms
    await client.publish_discovery(dev)
    calls = {c.args[0].rsplit("/", 2)[-2]: c.args[1] for c in client._publish.call_args_list}
    names = {k.split("_", 2)[-1]: v["name"] for k, v in calls.items() if isinstance(v, dict) and "name" in v}
    assert calls[next(k for k in calls if k.endswith("_error"))] == ""  # alert retracted
    assert calls[next(k for k in calls if k.endswith("_warning"))] == ""  # alert retracted
    assert names["status_code"] == "Status code"
    assert names["clean_all_areas"] == "Clean All Areas"
    deep = calls[next(k for k in calls if k.endswith("_clean_all_areas"))]
    assert (deep["payload_press"], deep["icon"]) == ("clean_all", "mdi:home")



@pytest.mark.parametrize("code, text", [(0, "No dock error"), (5, "Code 5")])
def test_dock_error_text(code, text):
    assert vacuum(DockErrorCode=code).dock_error_text == text


@pytest.mark.asyncio
async def test_dock_error_is_a_text_sensor_and_the_number_sensor_is_retracted(mock_config):
    client = MqttClient(mock_config)
    client._publish = AsyncMock()
    await client.publish_discovery(vacuum())
    calls = {c.args[0]: c.args[1] for c in client._publish.call_args_list}
    new = next(p for t, p in calls.items() if t.endswith("_dock_error_status/config"))
    assert new["name"] == "Dock error" and new["value_template"] == "{{ value_json.dock_error_text }}"
    assert next(p for t, p in calls.items() if t.endswith("_dock_error/config")) == ""


@pytest.mark.asyncio
async def test_suction_and_water_flow_selects_match_the_app(mock_config):
    from tests.test_shark_device import make_wet_dry_vacuum

    client = MqttClient(mock_config)
    client._publish = AsyncMock()
    await client.publish_discovery(make_wet_dry_vacuum())
    calls = {c.args[0]: c.args[1] for c in client._publish.call_args_list}
    suction = next(p for t, p in calls.items() if t.endswith("_suction/config"))
    flow = next(p for t, p in calls.items() if t.endswith("_water_flow/config"))
    for cfg in (suction, flow):
        assert cfg["options"] == ["Eco", "Normal", "Max"]
        assert cfg["value_template"].endswith("| title }}")
    assert suction["command_topic"].endswith("/set_fan_speed")
    # water flow is hidden (unavailable) unless the clean mode mops
    assert [a["topic"].rsplit("/", 1)[-1] for a in flow["availability"]] == ["available", "mop_settings"]
    assert flow["availability_mode"] == "all"
    assert [a["topic"].rsplit("/", 1)[-1] for a in suction["availability"]] == ["available"]


def test_stain_settings_are_exposed_for_identifying_uv_stain_detect():
    v = vacuum(stain_sensitivity=5, stain_UV_light=1, stain_vac_passes=3)
    assert v.stain_settings == {"stain_sensitivity": 5, "stain_UV_light": 1, "stain_vac_passes": 3}
    assert v.to_attributes_payload()["stain_settings"]["stain_sensitivity"] == 5
    assert vacuum().stain_settings is None


SETTINGS = dict(stain_LED_light=1, stain_UV_light=0, under_glow_lights=1, button_sounds=1,
                Recharge_Resume=True, Evacuate_Resume=False, PMLocked=False, pad_wash_frequency=0)


def test_settings_read_as_on_off_and_raw_settings_are_kept():
    v = vacuum(**SETTINGS)
    assert v.settings == {"stain_led": "ON", "stain_uv": "OFF", "under_glow": "ON", "button_sounds": "ON",
                          "recharge_resume": "ON", "evacuate_resume": "OFF"}
    assert v.raw_settings is None  # PMLocked / pad_wash_frequency are no longer raw
    assert vacuum().settings == {}


def test_pad_settings_read_as_app_options():
    v = vacuum(pad_wash_frequency=30, PadDryDuration=150)
    assert v.setting_selects == {"pad_wash_frequency": "30 min", "pad_dry_duration": "2.5 hours"}
    assert v.to_attributes_payload()["settings"]["pad_dry_duration"] == "2.5 hours"
    # never changed: 0 is the app's default of 2 hours; wash 0 is off
    assert vacuum(pad_wash_frequency=0, PadDryDuration=0).setting_selects == {
        "pad_wash_frequency": "Off", "pad_dry_duration": "2 hours"}
    assert vacuum().setting_selects == {}


def test_do_not_disturb_reads_as_times_or_off():
    on = {"id": {"value": 0}, "modifier": {"value": 130},
          "startTimeMin": {"value": 1320}, "endTimeMin": {"value": 420}}
    off = {"id": {"value": 0}, "modifier": {"value": 0},
           "startTimeMin": {"value": 0}, "endTimeMin": {"value": 0}}
    assert vacuum(dnd_info=on).do_not_disturb == "22:00–07:00"
    assert vacuum(dnd_info=off).do_not_disturb == "Off"
    assert vacuum().do_not_disturb is None


@pytest.mark.asyncio
async def test_pad_selects_and_dnd_sensor_published(mock_config):
    client = MqttClient(mock_config)
    client._publish = AsyncMock()
    await client.publish_discovery(vacuum(pad_wash_frequency=15, dnd_info={"modifier": {"value": 0}}))
    calls = {c.args[0]: c.args[1] for c in client._publish.call_args_list}
    wash = calls["homeassistant/select/shark2mqtt_DSN123_pad_wash_frequency/config"]
    assert wash["options"] == ["Off", "15 min", "30 min", "45 min", "1 hour"]
    assert wash["command_topic"] == "shark2mqtt/DSN123/setting/pad_wash_frequency"
    assert calls["homeassistant/select/shark2mqtt_DSN123_pad_dry_duration/config"] == ""  # not reported
    dnd = calls["homeassistant/sensor/shark2mqtt_DSN123_do_not_disturb/config"]
    assert dnd["name"] == "Do not disturb" and "device_class" not in dnd


@pytest.mark.asyncio
async def test_setting_switches_published_only_for_reported_settings(mock_config):
    client = MqttClient(mock_config)
    client._publish = AsyncMock()
    await client.publish_discovery(vacuum(under_glow_lights=1, Recharge_Resume=True))
    calls = {c.args[0]: c.args[1] for c in client._publish.call_args_list}
    glow = calls["homeassistant/switch/shark2mqtt_DSN123_under_glow/config"]
    assert glow["name"] == "Under glow lights" and glow["entity_category"] == "config"
    assert glow["command_topic"] == "shark2mqtt/DSN123/setting/under_glow"
    assert glow["value_template"] == "{{ value_json.settings.under_glow }}"
    assert calls["homeassistant/switch/shark2mqtt_DSN123_recharge_resume/config"]["name"] == "Recharge and resume"
    assert calls["homeassistant/switch/shark2mqtt_DSN123_stain_uv/config"] == ""  # not reported
    assert calls["homeassistant/sensor/shark2mqtt_DSN123_recharge_resume/config"] == ""  # old sensor


@pytest.mark.asyncio
async def test_switch_state_holds_until_the_robot_catches_up(mock_config):
    client = MqttClient(mock_config)
    client._publish = AsyncMock()
    client._setting_overrides["DSN123"] = {"under_glow": "OFF"}
    await client.publish_state(vacuum(under_glow_lights=1))   # robot still says on
    attrs = next(c.args[1] for c in client._publish.call_args_list if c.args[0].endswith("/attributes"))
    assert attrs["settings"]["under_glow"] == "OFF"
    client._publish.reset_mock()
    await client.publish_state(vacuum(under_glow_lights=0))   # caught up
    assert client._setting_overrides["DSN123"] == {}


@pytest.mark.asyncio
async def test_router_writes_settings_like_the_app():
    from unittest.mock import MagicMock

    from src.main import CommandRouter

    skegox, ayla = AsyncMock(), AsyncMock()
    devices = {"SND1": MagicMock(api_backend="skegox"), "DSN2": MagicMock(api_backend="ayla")}
    router = CommandRouter(skegox, ayla, devices)
    await router.set_setting("SND1", "under_glow_lights", 0)
    skegox.set_desired_property.assert_awaited_once_with("SND1", "under_glow_lights", 0)
    await router.set_setting("DSN2", "button_sounds", 1)
    ayla.set_device_property.assert_awaited_once_with("DSN2", "SET_button_sounds", 1)


@pytest.mark.asyncio
async def test_find_robot_button(mock_config):
    client = MqttClient(mock_config)
    client._publish = AsyncMock()
    await client.publish_discovery(vacuum())
    cfg = next(c.args[1] for c in client._publish.call_args_list if c.args[0].endswith("_locate/config"))
    assert (cfg["name"], cfg["payload_press"]) == ("Find robot", "locate")
    assert cfg["command_topic"].endswith("/command")


RETURNING_WITH_MOP = dict(operating_mode=3, docked=0, MopPlateAttached=True, WaterTankInstalled=True)


@pytest.mark.parametrize("props, pos, expected", [
    (RETURNING_WITH_MOP, (-0.25, 0.12), "Washing mop pad"),   # parked by the dock after mopping
    (RETURNING_WITH_MOP, (-3.0, 2.0), "Returning"),           # still on its way
    (dict(RETURNING_WITH_MOP, MopPlateAttached=False), (-0.25, 0.12), "Returning"),  # vacuum-only return
])
def test_washing_mop_pad_phase(props, pos, expected):
    v = vacuum(**props)
    v.dock_position = (-0.55, 0.05)
    v._properties["GET_LiveLocation"] = {"x_coord": pos[0], "y_coord": pos[1], "theta": 0}
    assert v.cleaning_phase == expected


def test_no_washing_phase_without_a_dock_position():
    v = vacuum(**RETURNING_WITH_MOP)
    v._properties["GET_LiveLocation"] = {"x_coord": 0, "y_coord": 0, "theta": 0}
    assert v.cleaning_phase == "Returning"


def test_washing_from_dock_activity_sys_st():
    v = vacuum(**dict(RETURNING_WITH_MOP, Operating_Mode_Ex='{"operating_mode":3,"sys_st":32}'))
    assert v.cleaning_phase == "Washing mop pad"
    v = vacuum(**dict(RETURNING_WITH_MOP, MopPlateAttached=False, Operating_Mode_Ex='{"operating_mode":3,"sys_st":32}'))
    assert v.cleaning_phase != "Washing mop pad"


def _at_dock(sys_st, last_phase, mop=True):
    v = vacuum(**dict(RETURNING_WITH_MOP, MopPlateAttached=mop,
                      Operating_Mode_Ex=f'{{"operating_mode":3,"sys_st":{sys_st}}}'))
    v.last_work_phase = last_phase
    return v.cleaning_phase


def test_dock_stop_mid_clean_is_preparing_to_mop():
    # 27 Nov: vacuumed, docked (sys_st 32) to empty the bin and pick up the mop
    assert _at_dock(32, "Vacuuming") == "Preparing to mop"
    assert _at_dock(32, "Vacuuming", mop=False) == "Preparing to mop"


def test_dock_stop_after_mopping_is_washing():
    assert _at_dock(32, "Mopping") == "Washing mop pad"
    assert _at_dock(32, None) == "Washing mop pad"   # e.g. add-on restarted mid-clean


def test_sys_st_robots_are_not_washing_on_the_way_in():
    # returning (sys_st 7) right next to the dock: not washing yet
    v = vacuum(**dict(RETURNING_WITH_MOP, Operating_Mode_Ex='{"operating_mode":3,"sys_st":7}'))
    v.dock_position = (-0.55, 0.05)
    v._properties["GET_LiveLocation"] = {"x_coord": -0.25, "y_coord": 0.12, "theta": 0}
    assert v.cleaning_phase == "Returning"


def test_work_phase_tracking():
    from src.main import _track_work_phase

    seen = {}
    assert _track_work_phase(seen, vacuum(**VACUUMING)) == "Vacuuming"
    busy = vacuum(**dict(RETURNING_WITH_MOP, Operating_Mode_Ex='{"operating_mode":3,"sys_st":32}'))
    assert _track_work_phase(seen, busy) == "Vacuuming"   # kept through the dock stop
    assert _track_work_phase(seen, vacuum(**MOPPING)) == "Mopping"
    idle = vacuum(Operating_Mode_Ex='{"operating_mode":3,"sys_st":13}')
    assert idle.ha_state == "docked"
    assert _track_work_phase(seen, idle) == "Idle"


def test_pad_drying_phase_and_finish_time():
    v = vacuum(pad_dry=120)
    v._pad_dry_updated = "2026-11-27T15:05:08.000Z"
    assert v.cleaning_phase == "Drying mop pad"
    assert v.pad_dry_finishes.isoformat() == "2026-11-27T17:05:08+00:00"
    assert v.to_attributes_payload()["pad_dry_finishes"] == "2026-11-27T17:05:08+00:00"
    done = vacuum(pad_dry=0)
    assert done.cleaning_phase == "Docked" and done.pad_dry_finishes is None
    assert vacuum(pad_dry=120).pad_dry_finishes is None   # no updatedAt known


def test_pad_dry_updated_at_read_from_shadow():
    from tests.conftest import make_skegox_device

    raw = make_skegox_device(dsn="DSN123", name="Test Shark")
    raw["shadow"]["properties"]["reported"]["pad_dry"] = {"value": 90, "updatedAt": "2026-11-27T15:05:08.000Z"}
    v = SharkVacuum.from_skegox(raw)
    assert v.pad_dry_finishes.isoformat() == "2026-11-27T16:35:08+00:00"


@pytest.mark.asyncio
async def test_pad_dry_finishes_sensor_only_when_reported(mock_config):
    client = MqttClient(mock_config)
    client._publish = AsyncMock()
    await client.publish_discovery(vacuum(pad_dry=0))
    calls = {c.args[0]: c.args[1] for c in client._publish.call_args_list}
    assert calls["homeassistant/sensor/shark2mqtt_DSN123_pad_dry_finishes/config"]["device_class"] == "timestamp"
    client._publish.reset_mock()
    await client.publish_discovery(vacuum())
    calls = {c.args[0]: c.args[1] for c in client._publish.call_args_list}
    assert calls["homeassistant/sensor/shark2mqtt_DSN123_pad_dry_finishes/config"] == ""


def test_evacuate_40_is_not_emptying():
    # 30 Nov: evacuate stayed 40 through whole dock stops (mop pick-up and
    # pad wash alike), so it isn't a bin-emptying signal
    v = vacuum(evacuate=40, Operating_Mode_Ex='{"operating_mode":3,"sys_st":32}', MopPlateAttached=True)
    assert not v.is_evacuating
    v.last_work_phase = "Vacuuming"
    assert v.cleaning_phase == "Preparing to mop"


def test_whole_run_with_uv_stain_check():
    """29 Nov, Clean All: vacuum, dock, mop, wash, out again for the UV stain check, home."""
    from src.main import _track_work_phase

    seen = {}
    dock = '{"operating_mode":3,"sys_st":32}'
    steps = [
        (VACUUMING, "Vacuuming"),
        (dict(RETURNING_WITH_MOP, Operating_Mode_Ex=dock), "Preparing to mop"),
        (MOPPING, "Mopping"),
        (dict(RETURNING_WITH_MOP, Operating_Mode_Ex=dock), "Washing mop pad"),
        (MOPPING, "UV stain check"),
        (dict(RETURNING_WITH_MOP, Operating_Mode_Ex='{"operating_mode":3,"sys_st":7}'), "Returning"),
        (dict(Operating_Mode_Ex='{"operating_mode":3,"sys_st":13}'), "Docked"),
    ]
    for props, expected in steps:
        v = vacuum(**props)
        v.last_work_phase = _track_work_phase(seen, v)
        assert v.cleaning_phase == expected, (props, v.last_work_phase)


def test_dock_activity_before_a_clean_is_starting_clean():
    # 6 Dec 14:30:00: dock busy (sys_st 32) for ~20 s before the robot left
    assert _at_dock(32, "Idle") == "Starting clean"
    assert _at_dock(32, "Idle", mop=False) == "Starting clean"
