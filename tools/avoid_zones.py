"""地图禁行圈：游走选点和寻路都避开这些区域（例如无双城传送点）。"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[1]
REPORT_DIR = local_root(ROOT) / "runtime" / "reports"
AVOID_ZONES_PATH = REPORT_DIR / "map_avoid_zones.json"

_CACHE: tuple[float, list[dict[str, Any]]] | None = None

# 落霞山青石岭河岸：23:45:22–27 的追怪补位反复往这段岸边走。
# 圈住补位路点和岸边刷新点，保留西侧正常接战位置 (355.44, 366.12)。
_DEFAULT_ZONES = (
    dict(map_id=151, name="落霞山·青石岭河岸", x=359.0, z=368.0, radius=3.9, allow_point_blank=True),
)


def load_avoid_zones() -> list[dict[str, Any]]:
    global _CACHE
    try:
        mtime = AVOID_ZONES_PATH.stat().st_mtime
    except OSError:
        return []
    if _CACHE is not None and _CACHE[0] == mtime:
        return _CACHE[1]
    try:
        data = json.loads(AVOID_ZONES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    raw = data.get("zones") if isinstance(data, dict) else None
    zones: list[dict[str, Any]] = []
    for row in raw or []:
        if not isinstance(row, dict):
            continue
        center = row.get("center") or ()
        if len(center) != 2:
            continue
        try:
            zones.append({
                "map_id": int(row.get("map_id") or 0),
                "name": str(row.get("name") or ""),
                "x": float(center[0]),
                "z": float(center[1]),
                "radius": float(row.get("radius") or 0.0),
            })
        except (TypeError, ValueError):
            continue
    _CACHE = (mtime, zones)
    return zones


def zones_for_map(map_id: int) -> list[dict[str, Any]]:
    built_in = (zone.copy() for zone in _DEFAULT_ZONES if zone["map_id"] == map_id)
    return [*built_in, *(zone for zone in load_avoid_zones()
                         if zone["radius"] > 0 and (not zone["map_id"] or zone["map_id"] == map_id))]


def position_in_zones(position: Any, zones: list[dict[str, Any]]) -> bool:
    return bool(zones and position and len(position) >= 3 and any(
        math.hypot(position[0] - zone["x"], position[2] - zone["z"]) <= zone["radius"]
        for zone in zones))


def point_in_avoid_zone(map_id: int, x: float, z: float, *, extra: float = 0.0) -> bool:
    for zone in zones_for_map(map_id):
        if math.hypot(x - zone["x"], z - zone["z"]) <= zone["radius"] + extra:
            return True
    return False


def segment_distance_to_point(ax: float, az: float, bx: float, bz: float,
                              px: float, pz: float) -> float:
    dx, dz = bx - ax, bz - az
    length_sq = dx * dx + dz * dz
    if length_sq <= 1e-9:
        return math.hypot(px - ax, pz - az)
    t = max(0.0, min(1.0, ((px - ax) * dx + (pz - az) * dz) / length_sq))
    return math.hypot(px - (ax + dx * t), pz - (az + dz * t))


def segment_enters_zone(ax: float, az: float, bx: float, bz: float,
                        zone: dict[str, Any], *, extra: float = 0.0) -> bool:
    return segment_distance_to_point(ax, az, bx, bz, zone["x"], zone["z"]) <= zone["radius"] + extra


def zone_blocks_move(start: tuple[float, float], end: tuple[float, float],
                     zone: dict[str, Any]) -> bool:
    """禁止从圈外穿入；圈内只允许沿着离圆心更远的方向撤出。"""
    ox, oz = start[0] - zone["x"], start[1] - zone["z"]
    dx, dz = end[0] - start[0], end[1] - start[1]
    if math.hypot(ox, oz) <= zone["radius"]:
        return ox * dx + oz * dz < -1e-6
    return segment_enters_zone(*start, *end, zone)


def path_intersects_avoid_zone(map_id: int, points: list[tuple[float, float]],
                               start: tuple[float, float], *,
                               extra: float = 0.0) -> dict[str, Any] | None:
    zones = zones_for_map(map_id)
    if not zones:
        return None
    previous = start
    for point in points:
        current = (float(point[0]), float(point[1]))
        for zone in zones:
            if segment_enters_zone(previous[0], previous[1], current[0], current[1], zone, extra=extra):
                return zone
        previous = current
    return None
