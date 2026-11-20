"""App-style floor plan with a live robot marker, rendered as SVG.

Draws the map the way the SharkClean app does - lavender rooms with purple
outlines on a grey halo, furniture from the robot's scan, pill labels - and
places the dock and the robot on it.

Everything is drawn in the robot's own metric frame (metres, y up), which is
the frame the live position (telemetry ``LiveLocation``) is reported in:

- ``mapStatePbFloorBase64String`` field 5 is the occupancy grid: 1 = metres
  per cell, 2 = origin {1: x, 2: y} of cell (0, 0), 3 = width, 4 = height,
  6 = cells, row 0 at the *lowest* y. Field 7 is the dock pose
  {1: x, 2: y, 3: heading in radians}; field 5.9 is the robot's last pose.
- Field 28 holds each room's outline in metres (16 = "AZ_n"): type 4 is the
  simplified outline the app draws, type 9 a detailed one.
- ``areas[].points`` hold the same simplified outlines in grid cells, but the
  axes are not the grid's: on an RV3023XEUK x is mirrored and y offset. They
  are only used as a fallback, with the transform fitted per file by matching
  each room against its metric outline.

Carpet comes from a separate file, ``Persistent_Floor_<n>``: its field 20.4
is a grid (same header layout) where non-zero cells are carpet the robot has
detected under it (Map_Review_Status "...CarpetDetect"). The raw layer is
streaky - one stripe per pass - so it is closed into solid areas before
drawing. As in the app, carpet is shown dotted while the robot is cleaning
(it vacuums carpet first, then vacuums and mops hard floor).

Pure standard library, like ``map_render``.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import struct
import zlib
from typing import Any
from xml.sax.saxutils import escape

logger = logging.getLogger(__name__)

PX_PER_M = 80.0
MARGIN_M = 0.6
HALO_M = 0.30          # grey border around the rooms
ROBOT_R_M = 0.19       # ~34 cm robot, drawn a touch larger to read well

BG = "#fafafc"
HALO = "#d9d9de"
ROOM_FILL = "#ddccf7"
ROOM_IDLE = "#f1f0f5"   # hard floor, while a clean is running
DOT = "#8a3cf2"
CARPET_CLOSE = 3        # cells: join carpet stripes into solid areas
ROOM_LINE = "#7a1ff0"
FURN = (200, 200, 205, 255)
FURN_SHADOW = (150, 150, 158, 255)
LABEL_BG = "#7a1ff0"
ROBOT = "#2d2d32"

WALL = 100


# --- protobuf ------------------------------------------------------------------

def _varint(b: bytes, i: int) -> tuple[int, int]:
    v = shift = 0
    while True:
        c = b[i]
        i += 1
        v |= (c & 0x7F) << shift
        shift += 7
        if not c & 0x80:
            return v, i


def _all_fields(b: bytes) -> dict[int, list[Any]]:
    """Every field of a protobuf message, repeated ones kept in order."""
    i, out = 0, {}
    while i < len(b):
        key, i = _varint(b, i)
        num, wire = key >> 3, key & 7
        if wire == 0:
            v, i = _varint(b, i)
        elif wire == 1:
            v = struct.unpack("<d", b[i:i + 8])[0]
            i += 8
        elif wire == 5:
            v = struct.unpack("<f", b[i:i + 4])[0]
            i += 4
        elif wire == 2:
            n, i = _varint(b, i)
            v = b[i:i + n]
            i += n
        else:
            raise ValueError(f"unsupported protobuf wire type {wire}")
        out.setdefault(num, []).append(v)
    return out


def _pose(b: bytes) -> tuple[float, float, float] | None:
    f = _all_fields(b)
    try:
        return float(f[1][0]), float(f[2][0]), float(f.get(3, [0.0])[0])
    except (KeyError, IndexError, TypeError):
        return None


def _points(b: bytes) -> list[tuple[float, float]]:
    pts = []
    for p in _all_fields(b).get(1, []):
        f = _all_fields(p)
        pts.append((float(f.get(1, [0.0])[0]), float(f.get(2, [0.0])[0])))
    return pts


# --- parsing -------------------------------------------------------------------

def parse_map(mard: dict[str, Any]) -> dict[str, Any] | None:
    """Grid, dock, robot and rooms (in metres) from a MARD dict, or None."""
    blob = mard.get("mapStatePbFloorBase64String")
    if not isinstance(blob, str) or not blob:
        return None
    top = _all_fields(base64.b64decode(blob))
    g = _all_fields(top[5][0])
    origin = _all_fields(g[2][0])
    m: dict[str, Any] = {
        "res": float(g[1][0]),
        "ox": float(origin[1][0]),
        "oy": float(origin[2][0]),
        "w": int(g[3][0]),
        "h": int(g[4][0]),
        "cells": g[6][0],
        "dock": _pose(top[7][0]) if 7 in top else None,
        "pose": _pose(g[9][0]) if 9 in g else None,
    }
    if len(m["cells"]) != m["w"] * m["h"] or m["res"] <= 0:
        return None

    # field 28: type 4 ("edge") = the simplified outline the app draws, in
    # metres; type 9 = the detailed one. Prefer 4.
    edges: dict[str, list[tuple[float, float]]] = {}
    simple: dict[str, list[tuple[float, float]]] = {}
    for r in top.get(28, []):
        f = _all_fields(r)
        if 16 not in f or 4 not in f:
            continue
        rid = f[16][0].decode(errors="replace")
        pts = _points(f[4][0])
        (simple if f.get(1, [0])[0] == 4 else edges)[rid] = pts
        edges.setdefault(rid, pts)

    rooms_cells = []
    for area in mard.get("areas", []) or []:
        if not isinstance(area, dict) or not str(area.get("area_meta_data", "")).startswith("UserRoom:"):
            continue
        pts = area.get("points") or []
        if isinstance(pts, str):
            pts = json.loads(pts)
        cells = [(float(p["x"]), float(p["y"])) for p in pts if "x" in p and "y" in p]
        if len(cells) >= 3:
            rooms_cells.append({
                "id": str(area.get("robot_room_name") or ""),
                "name": str(area.get("user_room_name") or area.get("robot_room_name") or "Room"),
                "cells": cells,
            })

    if rooms_cells and all(len(simple.get(r["id"], [])) >= 3 for r in rooms_cells):
        m["rooms"] = [{"id": r["id"], "name": r["name"], "pts": simple[r["id"]]} for r in rooms_cells]
        return m

    # Fallback: convert MARD's cell outlines into metres.
    xf = _fit_cells_to_metres(rooms_cells, edges, m["res"])
    if xf is None:
        logger.debug("Could not match MARD room outlines to the metric map")
        return None
    sx, ax, sy, ay = xf
    m["rooms"] = [{"id": r["id"], "name": r["name"],
                   "pts": [(sx * (cx - ax) * m["res"], sy * (cy - ay) * m["res"]) for cx, cy in r["cells"]]}
                  for r in rooms_cells]
    return m


def _fit_cells_to_metres(rooms, edges, res):
    """Find sx, ax, sy, ay with metres = s * (cell - a) * res, per axis.

    Uses each room's bounding-box centre in both frames; the sign that gives
    the most consistent offset across rooms wins.
    """
    pairs = []
    for r in rooms:
        e = edges.get(r["id"])
        if not e:
            continue
        cxs, cys = [p[0] for p in r["cells"]], [p[1] for p in r["cells"]]
        exs, eys = [p[0] / res for p in e], [p[1] / res for p in e]
        pairs.append(((min(cxs) + max(cxs)) / 2, (min(cys) + max(cys)) / 2,
                      (min(exs) + max(exs)) / 2, (min(eys) + max(eys)) / 2))
    if not pairs:
        return None

    def axis(ci, ei):
        best = None
        for s in (1, -1):
            offs = [p[ci] - s * p[ei] for p in pairs]
            mean = sum(offs) / len(offs)
            spread = max(abs(o - mean) for o in offs)
            if best is None or spread < best[0]:
                best = (spread, s, mean)
        if len(pairs) == 1:  # can't tell the sign from one room; use what's observed
            s = -1 if ci == 0 else 1
            return s, pairs[0][ci] - s * pairs[0][ei]
        if best[0] > 3:  # more than ~3 cells disagreement: don't trust it
            return None
        return best[1], best[2]

    fx, fy = axis(0, 2), axis(1, 3)
    if fx is None or fy is None:
        return None
    # metres/res = (cell - a) / s  ->  since s = +-1, (cell - a) * s
    return fx[0], fx[1], fy[0], fy[1]


def _morph(mask: list[list[bool]], r: int, grow: bool) -> list[list[bool]]:
    """Square dilation (grow) or erosion of a boolean grid, separable."""
    h, w = len(mask), len(mask[0])
    pick = any if grow else all

    def run(rows):
        out = []
        for row in rows:
            n = len(row)
            out.append([pick(row[max(0, i - r):min(n, i + r + 1)]) for i in range(n)])
        return out

    rows = run(mask)
    cols = run([[rows[y][x] for y in range(h)] for x in range(w)])
    return [[cols[x][y] for x in range(w)] for y in range(h)]


def _fill_holes(mask: list[list[bool]]) -> list[list[bool]]:
    """Fill gaps fully enclosed by carpet (under tables and sofas the robot
    can't reach, so it never feels the carpet there)."""
    h, w = len(mask), len(mask[0])
    outside = [[False] * w for _ in range(h)]
    stack = [(x, y) for x in range(w) for y in (0, h - 1)] + [(x, y) for y in range(h) for x in (0, w - 1)]
    while stack:
        x, y = stack.pop()
        if 0 <= x < w and 0 <= y < h and not mask[y][x] and not outside[y][x]:
            outside[y][x] = True
            stack += ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1))
    return [[mask[y][x] or not outside[y][x] for x in range(w)] for y in range(h)]


def parse_carpet(body: bytes) -> dict[str, Any] | None:
    """Carpet areas from a Persistent_Floor file, or None if it has none.

    Returns the grid header plus ``mask``: rows (row 0 = lowest y) of booleans.
    """
    try:
        layer = _all_fields(_all_fields(_all_fields(body)[20][0])[4][0])
        origin = _all_fields(layer[2][0])
        res, ox, oy = float(layer[1][0]), float(origin[1][0]), float(origin[2][0])
        w, h, cells = int(layer[3][0]), int(layer[4][0]), layer[6][0]
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    if w <= 0 or h <= 0 or len(cells) != w * h or res <= 0:
        return None
    raw = [[cells[y * w + x] > 0 for x in range(w)] for y in range(h)]
    if not any(any(row) for row in raw):
        return None
    closed = _morph(_morph(raw, CARPET_CLOSE, True), CARPET_CLOSE, False)
    return {"res": res, "ox": ox, "oy": oy, "w": w, "h": h, "mask": _fill_holes(closed)}


# --- drawing -------------------------------------------------------------------

def _png(w: int, h: int, rgba_rows: list[bytes]) -> bytes:
    raw = b"".join(b"\x00" + row for row in rgba_rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


def _inside(x: float, y: float, poly: list[tuple[float, float]]) -> bool:
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def _furniture_png(m: dict[str, Any], colour: tuple[int, int, int, int]) -> bytes:
    """Obstacle cells well inside a room (walls on the outline are dropped)."""
    w, h, res, ox, oy, cells = m["w"], m["h"], m["res"], m["ox"], m["oy"], m["cells"]
    polys = [r["pts"] for r in m["rooms"]]
    inner = 2  # cells: ignore walls hugging the outline

    def in_rooms(c: int, r: int) -> bool:
        x, y = ox + (c + 0.5) * res, oy + (r + 0.5) * res
        return any(_inside(x, y, p) for p in polys)

    clear = (0, 0, 0, 0)
    rows = []
    for r in range(h - 1, -1, -1):  # PNG top row = highest y
        row = bytearray()
        for c in range(w):
            hit = cells[r * w + c] == WALL and all(
                in_rooms(c + dc, r + dr) for dc, dr in ((-inner, 0), (inner, 0), (0, -inner), (0, inner)))
            row += bytes(colour if hit else clear)
        rows.append(bytes(row))
    return _png(w, h, rows)


def render_app_svg(mard: dict[str, Any], robot: tuple[float, float, float] | None = None,
                   docked: bool = False, cleaning: bool | None = None,
                   carpet: dict[str, Any] | None = None) -> str | None:
    """SVG floor plan in the app's style.

    ``robot`` is the live pose (x, y, heading) in metres. When ``docked`` (or
    no pose is known) the robot is drawn on its dock. While ``cleaning``
    (default: not docked and a live pose is known) hard floor is drawn pale
    and ``carpet`` (from :func:`parse_carpet`) dotted, as the app does.
    """
    try:
        m = parse_map(mard)
    except Exception:
        logger.debug("Could not parse map state", exc_info=True)
        return None
    if not m or not m["rooms"]:
        return None

    pose = None if docked else robot
    if pose is None:
        pose = m["dock"] or m["pose"]

    xs = [x for r in m["rooms"] for x, _ in r["pts"]]
    ys = [y for r in m["rooms"] for _, y in r["pts"]]
    for p in (m["dock"], pose):
        if p:
            xs.append(p[0])
            ys.append(p[1])
    xmin, xmax = min(xs) - MARGIN_M, max(xs) + MARGIN_M
    ymin, ymax = min(ys) - MARGIN_M, max(ys) + MARGIN_M
    k = PX_PER_M
    W, H = (xmax - xmin) * k, (ymax - ymin) * k

    def X(x: float) -> float:
        return (x - xmin) * k

    def Y(y: float) -> float:
        return (ymax - y) * k

    def poly(pts):
        return " ".join(f"{X(x):.1f},{Y(y):.1f}" for x, y in pts)

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W:.0f} {H:.0f}" '
        f'width="{W:.0f}" height="{H:.0f}" '
        f'font-family="Helvetica Neue, Helvetica, Arial, sans-serif">',
        f'<rect width="100%" height="100%" fill="{BG}"/>',
    ]
    halo_px = 2 * HALO_M * k
    for r in m["rooms"]:
        out.append(f'<polygon points="{poly(r["pts"])}" fill="{HALO}" stroke="{HALO}" '
                   f'stroke-width="{halo_px:.0f}" stroke-linejoin="round"/>')
    if cleaning is None:
        cleaning = not docked and robot is not None
    base = ROOM_IDLE if cleaning else ROOM_FILL
    for r in m["rooms"]:
        out.append(f'<polygon points="{poly(r["pts"])}" fill="{base}"/>')
    if cleaning and carpet:
        out.append(_carpet_svg(carpet, m["rooms"], k, X, Y, poly))

    # furniture: one PNG with the grid, stretched over the grid's footprint
    gx, gy = X(m["ox"]), Y(m["oy"] + m["h"] * m["res"])
    gw, gh = m["w"] * m["res"] * k, m["h"] * m["res"] * k
    off = 0.035 * k
    for colour, dx in ((FURN_SHADOW, off), (FURN, 0.0)):
        png = base64.b64encode(_furniture_png(m, colour)).decode()
        out.append(f'<image href="data:image/png;base64,{png}" x="{gx + dx:.1f}" y="{gy + dx:.1f}" '
                   f'width="{gw:.1f}" height="{gh:.1f}" preserveAspectRatio="none"/>')

    for r in m["rooms"]:
        out.append(f'<polygon points="{poly(r["pts"])}" fill="none" stroke="{ROOM_LINE}" '
                   f'stroke-width="3" stroke-linejoin="round"/>')

    # dock and robot
    rr = ROBOT_R_M * k
    if m["dock"]:
        dx_, dy_, da = m["dock"]
        bx, by = X(dx_ - math.cos(da) * ROBOT_R_M * 1.05), Y(dy_ - math.sin(da) * ROBOT_R_M * 1.05)
        deg = -math.degrees(da)
        out.append(f'<rect x="{bx - rr * 0.35:.1f}" y="{by - rr * 1.05:.1f}" width="{rr * 0.7:.1f}" '
                   f'height="{rr * 2.1:.1f}" rx="{rr * 0.2:.1f}" fill="{ROBOT}" '
                   f'transform="rotate({deg:.1f} {bx:.1f} {by:.1f})"/>')
    if pose:
        out.append(_robot_svg(X(pose[0]), Y(pose[1]), pose[2], rr, beam=bool(cleaning)))

    # pill labels, centred on each room's bounding box
    fs = 22
    for r in m["rooms"]:
        rx = [x for x, _ in r["pts"]]
        ry = [y for _, y in r["pts"]]
        cx, cy = X((min(rx) + max(rx)) / 2), Y((min(ry) + max(ry)) / 2)
        tw = len(r["name"]) * fs * 0.58
        ph = fs * 1.6
        out.append(f'<rect x="{cx - tw / 2 - fs * 0.7:.1f}" y="{cy - ph / 2:.1f}" '
                   f'width="{tw + fs * 1.4:.1f}" height="{ph:.1f}" rx="{ph / 2:.1f}" fill="{LABEL_BG}"/>')
        out.append(f'<text x="{cx:.1f}" y="{cy:.1f}" text-anchor="middle" dominant-baseline="central" '
                   f'font-size="{fs}" font-weight="700" fill="#ffffff">{escape(r["name"])}</text>')

    out.append("</svg>")
    return "\n".join(out)


CARPET_PX = 6            # PNG pixels per carpet cell
DOT_EVERY = 7            # px between dots (~7 cm at 6 cm cells)


def _carpet_png(carpet: dict[str, Any]) -> str:
    """Dotted lavender carpet as a base64 PNG (cached on the carpet dict)."""
    if "png" in carpet:
        return carpet["png"]
    w, h, s = carpet["w"], carpet["h"], CARPET_PX
    fill = bytes(int(ROOM_FILL[i:i + 2], 16) for i in (1, 3, 5)) + b"\xff"
    dot = bytes(int(DOT[i:i + 2], 16) for i in (1, 3, 5)) + b"\xff"
    clear = b"\x00\x00\x00\x00"
    rows = []
    for py in range(h * s):
        cells = carpet["mask"][h - 1 - py // s]  # PNG top row = highest y
        on_dot_row = (py % DOT_EVERY) in (2, 3)
        row = bytearray()
        for px in range(w * s):
            if not cells[px // s]:
                row += clear
            elif on_dot_row and (px % DOT_EVERY) in (2, 3):
                row += dot
            else:
                row += fill
        rows.append(bytes(row))
    carpet["png"] = base64.b64encode(_png(w * s, h * s, rows)).decode()
    return carpet["png"]


def _carpet_svg(carpet, rooms, k, X, Y, poly) -> str:
    """Dotted carpet areas, clipped to the rooms."""
    w, h, res = carpet["w"], carpet["h"], carpet["res"]
    gx, gy = X(carpet["ox"]), Y(carpet["oy"] + h * res)
    clip = "".join(f'<polygon points="{poly(r["pts"])}"/>' for r in rooms)
    return (f'<defs><clipPath id="rooms">{clip}</clipPath></defs>'
            f'<image href="data:image/png;base64,{_carpet_png(carpet)}" x="{gx:.1f}" y="{gy:.1f}" '
            f'width="{w * res * k:.1f}" height="{h * res * k:.1f}" preserveAspectRatio="none" '
            f'clip-path="url(#rooms)"/>')


def _robot_svg(px: float, py: float, heading: float, rr: float, beam: bool) -> str:
    """Robot marker: dark body, front sensor bar, and a sensor beam when moving.

    Drawn facing +x, then rotated to the heading (SVG angles run clockwise,
    hence the minus).
    """
    deg = -math.degrees(heading)
    parts = [f'<g transform="translate({px:.1f},{py:.1f}) rotate({deg:.1f})">']
    if beam:
        reach, spread = rr * 3.8, math.radians(32)
        bx, by = math.cos(spread) * reach, math.sin(spread) * reach
        parts.append(
            '<defs><radialGradient id="beam" cx="0" cy="0" r="1" gradientUnits="objectBoundingBox" '
            'fx="0" fy="0.5">'
            f'<stop offset="0" stop-color="{ROOM_LINE}" stop-opacity="0.6"/>'
            f'<stop offset="1" stop-color="{ROOM_LINE}" stop-opacity="0"/>'
            '</radialGradient></defs>'
            f'<path d="M{rr * 0.5:.1f},0 L{bx:.1f},{-by:.1f} A{reach:.1f},{reach:.1f} 0 0 1 {bx:.1f},{by:.1f} Z" '
            'fill="url(#beam)"/>')
    parts.append(f'<circle r="{rr:.1f}" fill="{ROBOT}" stroke="#141414" stroke-width="2"/>')
    # sensor housing along the heading, lens at the front
    parts.append(f'<rect x="{-rr * 0.62:.1f}" y="{-rr * 0.3:.1f}" width="{rr * 1.3:.1f}" '
                 f'height="{rr * 0.6:.1f}" rx="{rr * 0.3:.1f}" fill="#cfcfd4"/>')
    parts.append(f'<circle cx="{rr * 0.36:.1f}" r="{rr * 0.2:.1f}" fill="{ROBOT}"/>')
    parts.append(f'<circle cx="{rr * 0.36:.1f}" r="{rr * 0.08:.1f}" fill="#cfcfd4"/>')
    parts.append(f'<circle cx="{-rr * 0.3:.1f}" r="{rr * 0.11:.1f}" fill="#8e8e96"/>')
    parts.append("</g>")
    return "".join(parts)


def live_pose(value: Any) -> tuple[float, float, float] | None:
    """Parse telemetry ``LiveLocation`` ({x_coord, y_coord, theta}), JSON or dict."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    if not isinstance(value, dict):
        return None
    try:
        return float(value["x_coord"]), float(value["y_coord"]), float(value.get("theta", 0.0))
    except (KeyError, TypeError, ValueError):
        return None
