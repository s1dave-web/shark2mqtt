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
drawing. While cleaning, the view follows the phase in CleaningParameters
(Dry -> vacuuming, carpet first; Wet -> mopping hard floor), as the app does:
the area being cleaned is filled and outlined along its own edge.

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
ROBOT_R_M = 0.22       # ~34 cm robot, drawn larger so it reads like the app's

BG = "#fafafc"
HALO = "#d9d9de"
CARPET_CLOSE = 3        # cells: join carpet stripes into solid areas
BEAM = "#7a1ff0"
FURN = (200, 200, 205, 255)
FURN_SHADOW = (150, 150, 158, 255)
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


# Colours per view. "idle" is the docked plan; while cleaning, the area being
# cleaned now is "active" and the rest "inactive", as the app shows them.
THEMES: dict[str, dict[str, Any]] = {
    "idle": {"label": "#7a1ff0", "line": "#7a1ff0", "fill": "#ddccf7"},
    "vacuum": {"label": "#7a1ff0", "line": "#7a1ff0",
               "active": "#ddccf7", "active_dot": "#8a3cf2", "inactive": "#f1f0f5"},
    "mop": {"label": "#0f86b0", "line": "#3fd3c6",
            "active": "#c8f5ef", "active_dot": None, "inactive": "#ececef"},
}
INACTIVE_CARPET_DOT = "#b5b5bb"  # carpet not being cleaned: grey dots, as in the app
CARPET_PX = 6            # PNG pixels per grid cell
DOT_EVERY = 7            # px between dots (~7 cm at 6 cm cells)


def _rgba(hex_colour: str) -> bytes:
    return bytes(int(hex_colour[i:i + 2], 16) for i in (1, 3, 5)) + b"\xff"


def _regions(m: dict[str, Any], carpet: dict[str, Any]) -> tuple[list[list[bool]], list[list[bool]]]:
    """(carpet, hard floor) masks on the carpet grid, both limited to the rooms.

    Cached on the carpet dict per set of room outlines.
    """
    key = tuple(tuple(r["pts"]) for r in m["rooms"])
    if carpet.get("_regions_key") == key:
        return carpet["_regions"]
    w, h, res, ox, oy = carpet["w"], carpet["h"], carpet["res"], carpet["ox"], carpet["oy"]
    polys = [r["pts"] for r in m["rooms"]]
    rug, hard, owner = [], [], []
    for y in range(h):
        rr, hr, orow = [], [], []
        for x in range(w):
            px, py = ox + (x + 0.5) * res, oy + (y + 0.5) * res
            room = next((i for i, p in enumerate(polys) if _inside(px, py, p)), -1)
            inside = room >= 0
            c = carpet["mask"][y][x]
            rr.append(inside and c)
            hr.append(inside and not c)
            orow.append(room)
        rug.append(rr)
        hard.append(hr)
        owner.append(orow)
    carpet["_owner"] = owner  # room index per cell (-1 outside), for room cleans
    # specks under ~0.1 m2 read as noise, not floor to clean
    rug, hard = _drop_specks(rug, 25), _drop_specks(hard, 25)
    carpet["_regions_key"], carpet["_regions"] = key, (rug, hard)
    return rug, hard


def _region_png(mask: list[list[bool]], fill: str, dot: str | None) -> str:
    """A region as a base64 PNG: solid fill, optionally dotted."""
    h, w, s = len(mask), len(mask[0]), CARPET_PX
    f, d, clear = _rgba(fill), _rgba(dot) if dot else None, b"\x00\x00\x00\x00"
    rows = []
    for py in range(h * s):
        cells = mask[h - 1 - py // s]  # PNG top row = highest y
        dot_row = d is not None and (py % DOT_EVERY) in (2, 3)
        row = bytearray()
        for px in range(w * s):
            if not cells[px // s]:
                row += clear
            elif dot_row and (px % DOT_EVERY) in (2, 3):
                row += d
            else:
                row += f
        rows.append(bytes(row))
    return base64.b64encode(_png(w * s, h * s, rows)).decode()


# Marching squares: for each 2x2 block of cell centres, which block edges the
# region boundary crosses (edges: 0 bottom, 1 right, 2 top, 3 left). Corner
# bits: 1 = bottom-left, 2 = bottom-right, 4 = top-right, 8 = top-left.
_MS = {1: ((3, 0),), 2: ((0, 1),), 3: ((3, 1),), 4: ((1, 2),), 5: ((3, 2), (1, 0)),
       6: ((0, 2),), 7: ((3, 2),), 8: ((2, 3),), 9: ((2, 0),), 10: ((0, 3), (2, 1)),
       11: ((2, 1),), 12: ((1, 3),), 13: ((1, 0),), 14: ((0, 3),)}
_EDGE_MID = {0: (0.5, 0.0), 1: (1.0, 0.5), 2: (0.5, 1.0), 3: (0.0, 0.5)}


def _outline_path(mask: list[list[bool]], ox: float, oy: float, res: float, X, Y) -> str:
    """SVG path along the edge of a region (marching squares, so corners are
    cut at 45 degrees like the app's outlines rather than stair-stepped)."""
    h, w = len(mask), len(mask[0])

    def on(x: int, y: int) -> bool:
        return 0 <= x < w and 0 <= y < h and mask[y][x]

    d = []
    for y in range(-1, h):
        for x in range(-1, w):
            case = (on(x, y) | on(x + 1, y) << 1 | on(x + 1, y + 1) << 2 | on(x, y + 1) << 3)
            for e0, e1 in _MS.get(case, ()):
                (ax, ay), (bx, by) = _EDGE_MID[e0], _EDGE_MID[e1]
                # block corners sit on cell centres: (x + 0.5, y + 0.5)
                x0, y0 = ox + (x + 0.5 + ax) * res, oy + (y + 0.5 + ay) * res
                x1, y1 = ox + (x + 0.5 + bx) * res, oy + (y + 0.5 + by) * res
                d.append(f"M{X(x0):.1f},{Y(y0):.1f}L{X(x1):.1f},{Y(y1):.1f}")
    return "".join(d)


def _drop_specks(mask: list[list[bool]], min_cells: int) -> list[list[bool]]:
    """Remove connected pieces smaller than ``min_cells``."""
    h, w = len(mask), len(mask[0])
    out = [row[:] for row in mask]
    seen = [[False] * w for _ in range(h)]
    for sy in range(h):
        for sx in range(w):
            if not mask[sy][sx] or seen[sy][sx]:
                continue
            comp, stack = [], [(sx, sy)]
            seen[sy][sx] = True
            while stack:
                x, y = stack.pop()
                comp.append((x, y))
                for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                    if 0 <= nx < w and 0 <= ny < h and mask[ny][nx] and not seen[ny][nx]:
                        seen[ny][nx] = True
                        stack.append((nx, ny))
            if len(comp) < min_cells:
                for x, y in comp:
                    out[y][x] = False
    return out


def cleaning_phase(params: Any) -> str | None:
    """'vacuum' or 'mop' from the CleaningParameters property, else None."""
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except json.JSONDecodeError:
            return None
    if not isinstance(params, dict):
        return None
    if params.get("Wet"):
        return "mop"
    if params.get("Dry"):
        return "vacuum"
    return None


def render_app_svg(mard: dict[str, Any], robot: tuple[float, float, float] | None = None,
                   docked: bool = False, cleaning: bool | None = None,
                   carpet: dict[str, Any] | None = None, phase: str | None = None,
                   rooms: list[str] | None = None) -> str | None:
    """SVG floor plan in the app's style.

    ``robot`` is the live pose (x, y, heading) in metres; when ``docked`` (or
    no pose is known) the robot is drawn on its dock. While ``cleaning``
    (default: not docked and a live pose is known) the view follows the
    ``phase``: "vacuum" (carpet first: carpet lavender and dotted, outlined in
    purple) or "mop" (hard floor mint, outlined in teal; carpet grey and
    dotted). Without carpet data the whole of each room is the active area.
    ``rooms`` (robot room IDs, e.g. ["AZ_3"]) limits a cleaning view to the
    rooms in a room clean: the rest are drawn inactive with plain labels.
    """
    try:
        m = parse_map(mard)
    except Exception:
        logger.debug("Could not parse map state", exc_info=True)
        return None
    if not m or not m["rooms"]:
        return None

    if cleaning is None:
        cleaning = not docked and robot is not None
    view = (phase if phase in ("vacuum", "mop") else "vacuum") if cleaning else "idle"
    theme = THEMES[view]

    pose = None if docked else robot
    if pose is None:
        pose = m["dock"] or m["pose"]

    # Frame the rooms and dock only, so the image doesn't shift as the robot moves.
    xs = [x for r in m["rooms"] for x, _ in r["pts"]]
    ys = [y for r in m["rooms"] for _, y in r["pts"]]
    if m["dock"]:
        xs.append(m["dock"][0])
        ys.append(m["dock"][1])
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
        (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W:.0f} {H:.0f}" '
         f'width="{W:.0f}" height="{H:.0f}" '
         f'font-family="Helvetica Neue, Helvetica, Arial, sans-serif">'),
        f'<rect width="100%" height="100%" fill="{BG}"/>',
    ]
    halo_px = 2 * HALO_M * k
    for r in m["rooms"]:
        out.append(f'<polygon points="{poly(r["pts"])}" fill="{HALO}" stroke="{HALO}" '
                   f'stroke-width="{halo_px:.0f}" stroke-linejoin="round"/>')

    # rooms in this clean (all of them unless it's a room clean)
    ids = {r["id"] for r in m["rooms"]}
    picked = set(rooms or ()) & ids if view != "idle" else set()
    in_clean = [r for r in m["rooms"] if not picked or r["id"] in picked]
    outline = None  # SVG for the active area's edge, drawn after furniture
    if view == "idle" or not carpet:
        # whole rooms are one area
        for r in m["rooms"]:
            fill = theme["fill"] if view == "idle" else theme["active"] if r in in_clean else theme["inactive"]
            out.append(f'<polygon points="{poly(r["pts"])}" fill="{fill}"/>')
        if view != "idle" and theme["active_dot"]:
            dot = 0.09 * k
            out.append(f'<defs><pattern id="dots" width="{dot:.1f}" height="{dot:.1f}" '
                       f'patternUnits="userSpaceOnUse"><circle cx="{dot / 2:.1f}" cy="{dot / 2:.1f}" '
                       f'r="{dot * 0.16:.1f}" fill="{theme["active_dot"]}"/></pattern></defs>')
            for r in in_clean:
                out.append(f'<polygon points="{poly(r["pts"])}" fill="url(#dots)"/>')
        outline = "".join(f'<polygon points="{poly(r["pts"])}" fill="none" stroke="{theme["line"]}" '
                          f'stroke-width="3" stroke-linejoin="round"/>'
                          for r in (m["rooms"] if view == "idle" else in_clean))
    else:
        rug, hard = _regions(m, carpet)
        active = rug if view == "vacuum" else hard
        if picked:
            # only the picked rooms' share of the active area is being cleaned
            owner = carpet["_owner"]
            keep = {i for i, r in enumerate(m["rooms"]) if r["id"] in picked}
            active = [[a and owner[y][x] in keep for x, a in enumerate(row)] for y, row in enumerate(active)]
        # everything else: carpet pale with grey dots, hard floor plain
        idle_rug = [[c and not a for c, a in zip(crow, arow)] for crow, arow in zip(rug, active)]
        idle_hard = [[f and not a for f, a in zip(frow, arow)] for frow, arow in zip(hard, active)]
        gx, gy = X(carpet["ox"]), Y(carpet["oy"] + carpet["h"] * carpet["res"])
        gw, gh = carpet["w"] * carpet["res"] * k, carpet["h"] * carpet["res"] * k
        cache = carpet.setdefault("_png", {})
        for name, mask, fill, dot in (("idle_hard", idle_hard, theme["inactive"], None),
                                      ("idle_rug", idle_rug, theme["inactive"], INACTIVE_CARPET_DOT),
                                      ("active", active, theme["active"], theme["active_dot"])):
            ck = (view, name, carpet.get("_regions_key"), tuple(sorted(picked)))
            if ck not in cache:
                cache[ck] = _region_png(mask, fill, dot)
            out.append(f'<image href="data:image/png;base64,{cache[ck]}" x="{gx:.1f}" y="{gy:.1f}" '
                       f'width="{gw:.1f}" height="{gh:.1f}" preserveAspectRatio="none"/>')
        path = _outline_path(active, carpet["ox"], carpet["oy"], carpet["res"], X, Y)
        outline = (f'<path d="{path}" fill="none" stroke="{theme["line"]}" stroke-width="3" '
                   f'stroke-linecap="round"/>')

    # furniture: one PNG with the grid, stretched over the grid's footprint
    gx, gy = X(m["ox"]), Y(m["oy"] + m["h"] * m["res"])
    gw, gh = m["w"] * m["res"] * k, m["h"] * m["res"] * k
    off = 0.035 * k
    for colour, dx in ((FURN_SHADOW, off), (FURN, 0.0)):
        png = base64.b64encode(_furniture_png(m, colour)).decode()
        out.append(f'<image href="data:image/png;base64,{png}" x="{gx + dx:.1f}" y="{gy + dx:.1f}" '
                   f'width="{gw:.1f}" height="{gh:.1f}" preserveAspectRatio="none"/>')
    out.append(outline)

    # pill labels, centred on each room's bounding box
    fs = 22
    for r in m["rooms"]:
        rx = [x for x, _ in r["pts"]]
        ry = [y for _, y in r["pts"]]
        cx, cy = X((min(rx) + max(rx)) / 2), Y((min(ry) + max(ry)) / 2)
        tw = len(r["name"]) * fs * 0.58
        ph = fs * 1.6
        # rooms outside a room clean get the app's plain white label
        plain = bool(picked) and r["id"] not in picked
        pill, text = ("#ffffff", "#2d2d32") if plain else (theme["label"], "#ffffff")
        out.append(f'<rect x="{cx - tw / 2 - fs * 0.7:.1f}" y="{cy - ph / 2:.1f}" '
                   f'width="{tw + fs * 1.4:.1f}" height="{ph:.1f}" rx="{ph / 2:.1f}" fill="{pill}"'
                   + (' stroke="#e2e2e8" stroke-width="1.5"' if plain else '') + '/>')
        out.append(f'<text x="{cx:.1f}" y="{cy:.1f}" text-anchor="middle" dominant-baseline="central" '
                   f'font-size="{fs}" font-weight="700" fill="{text}">{escape(r["name"])}</text>')

    # dock and robot last, so a room label never hides the robot
    rr = ROBOT_R_M * k
    if m["dock"]:
        out.append(_dock_svg(X(m["dock"][0]), Y(m["dock"][1]), m["dock"][2], rr))
    if pose:
        out.append(_robot_svg(X(pose[0]), Y(pose[1]), pose[2], rr, beam=bool(cleaning)))

    out.append("</svg>")
    return "\n".join(out)


def _dock_svg(px: float, py: float, heading: float, rr: float) -> str:
    """The dock: a base station behind where the robot parks, facing ``heading``.

    Drawn facing +x (the robot drives off towards +x) and rotated into place.
    """
    deg = -math.degrees(heading)
    back = -rr * 1.05            # station sits just behind the parked robot
    depth, width = rr * 1.25, rr * 2.5
    x0 = back - depth
    return (f'<g transform="translate({px:.1f},{py:.1f}) rotate({deg:.1f})">'
            f'<rect x="{x0 - 2:.1f}" y="{-width / 2 - 2:.1f}" width="{depth + 4:.1f}" '
            f'height="{width + 4:.1f}" rx="{rr * 0.25:.1f}" fill="#ffffff" opacity="0.9"/>'
            f'<rect x="{x0:.1f}" y="{-width / 2:.1f}" width="{depth:.1f}" height="{width:.1f}" '
            f'rx="{rr * 0.22:.1f}" fill="{ROBOT}"/>'
            f'<rect x="{back - rr * 0.22:.1f}" y="{-width / 2 + rr * 0.15:.1f}" width="{rr * 0.32:.1f}" '
            f'height="{width - rr * 0.3:.1f}" rx="{rr * 0.1:.1f}" fill="#5a5a62"/>'
            f'<circle cx="{x0 + depth * 0.38:.1f}" r="{rr * 0.13:.1f}" fill="#3fd3c6"/>'
            '</g>')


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
            f'<stop offset="0" stop-color="{BEAM}" stop-opacity="0.6"/>'
            f'<stop offset="1" stop-color="{BEAM}" stop-opacity="0"/>'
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


def svg_to_png(svg: str, scale: float = 1.5) -> bytes | None:
    """Rasterise an SVG to PNG with cairosvg, or None if it isn't installed.

    Used for the MQTT camera entity, which Home Assistant serves as a raster
    image (it can't carry an SVG content type).
    """
    try:
        import cairosvg  # optional; needs the cairo library (in the image already)
    except ImportError:
        return None
    return cairosvg.svg2png(bytestring=svg.encode("utf-8"), scale=scale)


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
