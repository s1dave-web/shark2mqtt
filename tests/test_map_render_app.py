"""Tests for the app-style floor plan and the live robot marker.

All data is synthetic: a two-room flat whose MARD carries the metric outlines
(field 28), a dock pose (field 7) and a small scan with one piece of furniture.
"""

from __future__ import annotations

import base64
import json
import re
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.ayla_api import parse_mard
from src.main import _fetch_carpet, _publish_floor_plan
from src.map_render_app import (
    _fit_cells_to_metres,
    cleaning_phase,
    live_pose,
    parse_carpet,
    parse_map,
    render_app_svg,
)
from tests.test_map_render import _field

RES = 0.06
OX, OY = -1.5, -2.0
W, H = 40, 30


def _pt(x: float, y: float) -> bytes:
    return _field(1, x) + _field(2, y)


def _outline(pts: list[tuple[float, float]]) -> bytes:
    return b"".join(_field(1, _pt(x, y)) for x, y in pts)


def _rect(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


# Two rooms in metres, and the same outlines in MARD's cell frame
# (x mirrored, y offset - as seen on an RV3023XEUK).
ROOMS_M = {"AZ_1": ("Lounge", _rect(-1.2, -1.7, 0.6, 0.0)),
           "AZ_2": ("Kitchen", _rect(0.6, -1.7, 0.9, 0.0))}
AX, AY = 25.0, 40.0


def _to_cells(pts):
    return [{"x": -x / RES + AX, "y": y / RES + AY} for x, y in pts]


def make_map(with_metric_rooms: bool = True, dock=(0.0, -1.0, 0.0)) -> dict:
    cells = bytearray([75] * (W * H))
    for r in range(5, 25):
        for c in range(5, 35):
            cells[r * W + c] = 15
    cells[15 * W + 15] = 100  # one obstacle, well inside the Lounge
    grid = (_field(1, RES) + _field(2, _pt(OX, OY)) + _field(3, W) + _field(4, H)
            + _field(6, bytes(cells)) + _field(9, _pt(0.1, -0.9) + _field(3, 0.0)))
    msg = _field(1, 2) + _field(2, b"unnamed") + _field(3, b"FLOOR01") + _field(5, grid)
    if dock:
        msg += _field(7, _pt(dock[0], dock[1]) + _field(3, dock[2]))
    for rid, (_, pts) in ROOMS_M.items():
        detailed = _field(1, 9) + _field(3, rid.encode()) + _field(4, _outline(pts)) + _field(16, rid.encode())
        msg += _field(28, detailed)
        if with_metric_rooms:
            simple = (_field(1, 4) + _field(2, b"edge") + _field(3, rid.encode())
                      + _field(4, _outline(pts)) + _field(16, rid.encode()))
            msg += _field(28, simple)
    areas = [{"area_meta_data": f"UserRoom:{rid}", "robot_room_name": rid, "user_room_name": name,
              "area_size": 1.0, "points": _to_cells(pts)} for rid, (name, pts) in ROOMS_M.items()]
    return {"version": "1.1", "floor_id": "FLOOR01", "areas": areas,
            "mapStatePbFloorBase64String": base64.b64encode(msg).decode()}


def _close(a, b, tol=1e-4):
    return all(abs(p - q) < tol for (p0, p1), (q0, q1) in zip(a, b) for p, q in ((p0, q0), (p1, q1)))


def test_parses_rooms_dock_and_grid_in_metres():
    m = parse_map(make_map())
    assert [r["name"] for r in m["rooms"]] == ["Lounge", "Kitchen"]
    assert _close(m["rooms"][0]["pts"], ROOMS_M["AZ_1"][1])
    assert m["dock"] == pytest.approx((0.0, -1.0, 0.0))
    assert (m["w"], m["h"], m["res"]) == (W, H, pytest.approx(RES))


def test_falls_back_to_cell_outlines_when_metric_ones_are_missing():
    m = parse_map(make_map(with_metric_rooms=False))
    assert _close(m["rooms"][0]["pts"], ROOMS_M["AZ_1"][1], tol=1e-3)


def test_fit_recovers_mirrored_axes():
    rooms = [{"id": rid, "cells": [(p["x"], p["y"]) for p in _to_cells(pts)]} for rid, (_, pts) in ROOMS_M.items()]
    edges = {rid: pts for rid, (_, pts) in ROOMS_M.items()}
    sx, ax, sy, ay = _fit_cells_to_metres(rooms, edges, RES)
    assert (sx, sy) == (-1, 1)
    assert (ax, ay) == (pytest.approx(AX), pytest.approx(AY))


def _robot_centre(svg: str) -> tuple[float, float]:
    # the robot is the last translated group (the dock is drawn before it)
    m = re.findall(r'<g transform="translate\(([\d.]+),([\d.]+)\) rotate', svg)[-1]
    return float(m[0]), float(m[1])


def test_svg_has_rooms_labels_and_robot():
    svg = render_app_svg(make_map(), robot=(-0.5, -0.5, 1.0))
    assert svg.startswith("<svg") and svg.endswith("</svg>")
    assert ">Lounge<" in svg and ">Kitchen<" in svg
    assert svg.count('stroke="#7a1ff0"') == 2
    assert "data:image/png;base64," in svg  # furniture layer


def test_robot_moves_with_live_pose_and_sits_on_dock_when_docked():
    mard = make_map()
    a = _robot_centre(render_app_svg(mard, robot=(-1.0, -1.5, 0.0)))
    b = _robot_centre(render_app_svg(mard, robot=(0.5, -0.2, 0.0)))
    assert b[0] > a[0] and b[1] < a[1]  # right and up in metres -> right and up on screen
    docked = _robot_centre(render_app_svg(mard, robot=(-1.0, -1.5, 0.0), docked=True))
    on_dock = _robot_centre(render_app_svg(mard))
    assert docked == on_dock


def test_room_names_are_escaped():
    mard = make_map()
    mard["areas"][0]["user_room_name"] = "Tom & Jerry's <den>"
    assert "Tom &amp; Jerry's &lt;den&gt;" in render_app_svg(mard)


@pytest.mark.parametrize("value, expected", [
    ('{"x_coord": 1.5, "y_coord": -2, "theta": 0.5}', (1.5, -2.0, 0.5)),
    ({"x_coord": 0, "y_coord": 0}, (0.0, 0.0, 0.0)),
    (None, None), ("", None), ("nope", None), ({"x": 1}, None),
])
def test_live_pose_parsing(value, expected):
    assert live_pose(value) == expected


@pytest.mark.parametrize("mard", [{}, {"mapStatePbFloorBase64String": "!!"}, {"areas": []}])
def test_unusable_map_is_none(mard):
    assert render_app_svg(mard) is None


def _device(state="cleaning", live=None, params='{"Wet":0,"Dry":1}'):
    dev = MagicMock()
    dev.dsn, dev.product_name, dev.ha_state, dev.live_location = "SND1", "Shark", state, live
    dev.cleaning_parameters = params
    dev.cleaning_room_ids = None
    return dev


def _cfg():
    return MagicMock(map_image=True, map_show_scan=False, map_style="app")


@pytest.mark.asyncio
async def test_app_style_redraws_only_when_the_robot_moves():
    mqtt, rendered = AsyncMock(), {}
    mard = parse_mard(json.dumps(make_map()).encode(), "Shark", "SND1", source="test")
    dev = _device(live='{"x_coord": -1.0, "y_coord": -1.5, "theta": 0}')
    await _publish_floor_plan(mqtt, _cfg(), dev, mard, rendered)
    await _publish_floor_plan(mqtt, _cfg(), dev, mard, rendered)  # same pose
    assert mqtt.publish_map.await_count == 1
    dev.live_location = '{"x_coord": 0.4, "y_coord": -0.5, "theta": 0}'
    await _publish_floor_plan(mqtt, _cfg(), dev, mard, rendered)
    assert mqtt.publish_map.await_count == 2
    assert ">Lounge<" in mqtt.publish_map.await_args.args[1]


@pytest.mark.asyncio
async def test_app_style_falls_back_to_classic_for_unknown_data():
    mqtt = AsyncMock()
    body = json.dumps({"areas": [{"area_meta_data": "UserRoom:AZ_1", "user_room_name": "Den",
                                  "points": [{"x": 0, "y": 0}, {"x": 9, "y": 0}, {"x": 9, "y": 9}]}]}).encode()
    mard = parse_mard(body, "Shark", "SND1", source="test")
    await _publish_floor_plan(mqtt, _cfg(), _device(), mard, {})
    assert mqtt.publish_map.await_count == 1
    assert ">Den<" in mqtt.publish_map.await_args.args[1]



def make_persistent(stripes: bool = True) -> bytes:
    """Persistent_Floor with a carpet layer (field 20.4): the Lounge carpeted in
    stripes (as the robot senses it) with a hole under a 'table'."""
    cells = bytearray(W * H)
    if stripes:
        for r in range(8, 22, 2):          # every other row, like passes
            for c in range(6, 24):
                cells[r * W + c] = 20
        for r in range(13, 16):            # undetected under the table
            for c in range(13, 17):
                cells[r * W + c] = 0
    layer = (_field(1, RES) + _field(2, _pt(OX, OY)) + _field(3, W) + _field(4, H) + _field(6, bytes(cells)))
    return _field(1, 12) + _field(20, _field(4, layer))


def test_carpet_stripes_are_joined_and_holes_filled():
    c = parse_carpet(make_persistent())
    mask = c["mask"]
    assert mask[9][10] and mask[14][14]       # between stripes, and under the table
    assert not mask[9][30] and not mask[2][2]  # hard floor stays clear
    assert parse_carpet(make_persistent(stripes=False)) is None
    assert parse_carpet(b"not a protobuf") is None


def test_cleaning_views_follow_the_phase():
    mard, carpet = make_map(), parse_carpet(make_persistent())
    vac = render_app_svg(mard, robot=(-0.5, -0.5, 0.0), carpet=carpet, phase="vacuum")
    mop = render_app_svg(mard, robot=(-0.5, -0.5, 0.0), carpet=carpet, phase="mop")
    idle = render_app_svg(mard, docked=True, carpet=carpet)
    # cleaning: three region layers (hard floor, carpet, active) + furniture x2,
    # and an outline traced along the active area
    for svg in (vac, mop):
        assert svg.count("data:image/png") == 5 and '<path d="M' in svg
        assert 'id="beam"' in svg
    assert 'stroke="#7a1ff0" stroke-width="3" stroke-linecap' in vac and 'fill="#7a1ff0"' in vac
    assert 'stroke="#3fd3c6" stroke-width="3" stroke-linecap' in mop and 'fill="#0f86b0"' in mop
    # docked: plain lavender rooms outlined along their walls, no regions or beam
    assert idle.count("data:image/png") == 2 and 'id="beam"' not in idle
    assert idle.count('fill="none" stroke="#7a1ff0"') == 2


def test_without_carpet_data_whole_rooms_are_active():
    mop = render_app_svg(make_map(), robot=(-0.5, -0.5, 0.0), phase="mop")
    assert 'fill="#c8f5ef"' in mop and mop.count('fill="none" stroke="#3fd3c6"') == 2


@pytest.mark.parametrize("value, expected", [
    ('{"Wet":0,"Dry":1,"Deep":1,"CleanStage":2}', "vacuum"),
    ({"Wet": 1, "Dry": 0}, "mop"),
    ({"Wet": 1, "Dry": 1}, "mop"),
    ({"Wet": 0, "Dry": 0}, None), (None, None), ("garbage", None),
])
def test_cleaning_phase(value, expected):
    assert cleaning_phase(value) == expected


@pytest.mark.asyncio
async def test_fetch_carpet_uses_the_current_floor_and_never_raises():
    api = AsyncMock()
    api.fetch_property_file.return_value = make_persistent()
    dev = _device()
    dev.default_floor = 1
    assert (await _fetch_carpet(api, dev))["w"] == W
    api.fetch_property_file.assert_awaited_with("SND1", "Persistent_Floor_2")
    api.fetch_property_file.side_effect = RuntimeError("boom")
    assert await _fetch_carpet(api, dev) is None


@pytest.mark.asyncio
async def test_new_carpet_map_triggers_a_redraw():
    mqtt, rendered = AsyncMock(), {}
    mard = parse_mard(json.dumps(make_map()).encode(), "Shark", "SND1", source="test")
    dev = _device(live={"x_coord": -1.0, "y_coord": -1.0, "theta": 0})
    await _publish_floor_plan(mqtt, _cfg(), dev, mard, rendered, None)
    await _publish_floor_plan(mqtt, _cfg(), dev, mard, rendered, parse_carpet(make_persistent()))
    assert mqtt.publish_map.await_count == 2


@pytest.mark.asyncio
async def test_switching_to_mop_redraws_in_mop_colours():
    mqtt, rendered = AsyncMock(), {}
    mard = parse_mard(json.dumps(make_map()).encode(), "Shark", "SND1", source="test")
    dev = _device(live={"x_coord": -1.0, "y_coord": -1.0, "theta": 0})
    await _publish_floor_plan(mqtt, _cfg(), dev, mard, rendered, None)
    dev.cleaning_parameters = '{"Wet":1,"Dry":0}'  # same spot, now mopping
    await _publish_floor_plan(mqtt, _cfg(), dev, mard, rendered, None)
    assert mqtt.publish_map.await_count == 2
    assert 'fill="#0f86b0"' in mqtt.publish_map.await_args.args[1]


def test_position_log_reports_changes_and_hold_times(caplog):
    from src.main import PositionLog

    caplog.set_level("INFO")
    log, dev = PositionLog(), _device()
    dev.live_location_switch, dev.cleaning_rooms = 0, None
    for t, x in ((0.0, 1.0), (5.0, 1.0), (10.0, 1.5)):
        dev.live_location = {"x_coord": x, "y_coord": 0, "theta": 0}
        log.log(dev, t)
    dev.live_location_switch = 1
    log.log(dev, 15.0)
    dev.ha_state = "docked"
    log.log(dev, 20.0)
    text = caplog.text
    assert "started, live_location_switch=0" in text
    assert "same for 5.0s" in text and "rooms=all" in text
    assert "moved 0.50 m after 10.0s" in text
    assert "live_location_switch 0 -> 1" in text
    assert text.rstrip().endswith("docked")


@pytest.fixture
def camera_client():
    from src.mqtt_client import MqttClient

    client = MqttClient(MagicMock(mqtt_prefix="shark2mqtt", map_entity="camera"))
    client._publish = AsyncMock()
    return client


def _map_device():
    dev = MagicMock()
    dev.dsn, dev.product_name = "DSN1", "Test Shark"
    dev.device_info = {"identifiers": ["shark2mqtt_DSN1"], "name": "Test Shark"}
    return dev


@pytest.mark.asyncio
async def test_camera_entity_gets_a_png(camera_client):
    pytest.importorskip("cairosvg")
    svg = render_app_svg(make_map(), docked=True)
    await camera_client.publish_map(_map_device(), svg)
    calls = [c.args for c in camera_client._publish.call_args_list]
    assert calls[0] == ("homeassistant/image/shark2mqtt_DSN1_map/config", "")  # old image entity removed
    topic, cfg = calls[1]
    assert topic == "homeassistant/camera/shark2mqtt_DSN1_map/config"
    assert cfg["topic"] == "shark2mqtt/DSN1/map/camera" and cfg["image_encoding"] == "b64"
    assert calls[2][0] == "shark2mqtt/DSN1/map/camera"
    assert base64.b64decode(calls[2][1])[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.asyncio
async def test_camera_falls_back_to_image_without_cairosvg(camera_client, monkeypatch, caplog):
    monkeypatch.setattr("src.mqtt_client.svg_to_png", lambda svg: None)
    await camera_client.publish_map(_map_device(), "<svg>plan</svg>")
    topics = [c.args[0] for c in camera_client._publish.call_args_list]
    assert "homeassistant/image/shark2mqtt_DSN1_map/config" in topics
    assert "needs the cairosvg package" in caplog.text


def test_robot_is_drawn_above_the_room_labels():
    svg = render_app_svg(make_map(), robot=(-0.3, -0.85, 0.0))
    last_label = svg.rindex(">Kitchen<")
    robot = svg.rindex('<g transform="translate(')
    assert robot > last_label



def test_room_clean_highlights_only_the_picked_rooms():
    mard, carpet = make_map(), parse_carpet(make_persistent())
    svg = render_app_svg(mard, robot=(0.7, -0.5, 0.0), carpet=carpet, phase="mop", rooms=["AZ_2"])
    # Kitchen (picked) keeps the phase's label; Lounge gets a plain white one
    assert 'fill="#0f86b0"/>' in svg.split(">Kitchen<")[0].rsplit("<rect", 1)[1] + ">"
    assert 'fill="#ffffff" stroke="#e2e2e8"' in svg.split(">Lounge<")[0].rsplit("<rect", 1)[1]
    # unknown room IDs are ignored: everything stays in the clean
    assert "#e2e2e8" not in render_app_svg(mard, robot=(0.7, -0.5, 0.0), carpet=carpet, phase="mop", rooms=["AZ_9"])
    # docked view never greys out rooms
    assert "#e2e2e8" not in render_app_svg(mard, docked=True, carpet=carpet, rooms=["AZ_2"])



@pytest.mark.asyncio
async def test_room_clean_redraws_with_only_that_room_active():
    mqtt, rendered = AsyncMock(), {}
    mard = parse_mard(json.dumps(make_map()).encode(), "Shark", "SND1", source="test")
    dev = _device(live={"x_coord": 0.7, "y_coord": -0.5, "theta": 0})
    await _publish_floor_plan(mqtt, _cfg(), dev, mard, rendered, None)
    dev.cleaning_room_ids = ["AZ_2"]
    await _publish_floor_plan(mqtt, _cfg(), dev, mard, rendered, None)
    assert mqtt.publish_map.await_count == 2
    assert "#e2e2e8" in mqtt.publish_map.await_args.args[1]   # Lounge greyed out


def test_dock_position_is_read_once_per_map_file():
    import glob

    from src.ayla_api import MardData
    from src.main import _dock_position

    path = glob.glob("/home/claude/dump/shark_dump_docked/*MARD*")
    if not path:
        pytest.skip("no MARD capture")
    mard = MardData(raw=open(path[0], "rb").read(), rooms=[], floor_id="", name_map={})
    x, y = _dock_position("SND1", mard)
    assert (round(x, 2), round(y, 2)) == (-0.55, 0.05)
    assert _dock_position("SND1", None) is None
