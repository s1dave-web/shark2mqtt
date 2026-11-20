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
from src.main import _publish_floor_plan
from src.map_render_app import (
    _fit_cells_to_metres,
    live_pose,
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
    m = re.search(r'<g transform="translate\(([\d.]+),([\d.]+)\) rotate', svg)
    return float(m.group(1)), float(m.group(2))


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


def _device(state="cleaning", live=None):
    dev = MagicMock()
    dev.dsn, dev.product_name, dev.ha_state, dev.live_location = "SND1", "Shark", state, live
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


def test_trail_draws_cleaned_floor_and_pale_rooms():
    mard = make_map()
    idle = render_app_svg(mard, robot=(-0.5, -0.5, 0.0))
    busy = render_app_svg(mard, robot=(-0.5, -0.5, 0.0), trail=[(-1.0, -1.5), (-0.5, -0.5)])
    assert 'id="dots"' not in idle and "#f1f0f5" not in idle
    assert 'id="dots"' in busy and "#f1f0f5" in busy and 'clip-path="url(#rooms)"' in busy
    assert 'id="beam"' in busy  # sensor beam while moving
    assert 'id="beam"' not in render_app_svg(mard, docked=True)


@pytest.mark.asyncio
async def test_trail_builds_while_cleaning_and_resets_on_dock():
    mqtt, rendered, trails = AsyncMock(), {}, {}
    mard = parse_mard(json.dumps(make_map()).encode(), "Shark", "SND1", source="test")
    dev = _device()
    for x in (-1.0, -0.98, -0.5, 0.0):  # the 2 cm step is ignored
        dev.live_location = {"x_coord": x, "y_coord": -1.0, "theta": 0}
        await _publish_floor_plan(mqtt, _cfg(), dev, mard, rendered, trails)
    assert trails["SND1"] == [(-1.0, -1.0), (-0.5, -1.0), (0.0, -1.0)]
    assert 'id="dots"' in mqtt.publish_map.await_args.args[1]
    dev.ha_state = "docked"
    await _publish_floor_plan(mqtt, _cfg(), dev, mard, rendered, trails)
    assert "SND1" not in trails
    assert 'id="dots"' not in mqtt.publish_map.await_args.args[1]
