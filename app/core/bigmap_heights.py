# -*- coding: utf-8 -*-
"""Conservative height references from the paired offline map export."""
from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path

from common.paths import local_root

REPORTS = local_root(Path(__file__).resolve().parents[2]) / "runtime" / "reports"


@lru_cache(maxsize=2)
def _load_index(map_path: str, points_path: str, map_stamp: int, points_stamp: int):
    maps = json.loads(Path(map_path).read_text(encoding="utf-8"))
    rows = json.loads(Path(points_path).read_text(encoding="utf-8"))["rows"]
    ids = {int(key) for key in maps if str(key).isdigit()}
    index = {}
    for row in rows:
        try:
            point_id = int(row["id"])
            possible = {point_id // (10 ** n) for n in (4, 5, 6)} & ids
            if len(possible) != 1:
                continue
            map_id = possible.pop()
            pos = tuple(float(v) for v in row["pos"])
            if len(pos) != 3 or not all(math.isfinite(v) and abs(v) <= 100_000 for v in pos):
                continue
            index.setdefault(map_id, []).append(pos)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return maps, index


def offline_height(x: float, z: float, map_id: int, resource: str):
    """Return a nearby spawn height only when the map resource matches exactly."""
    resource = str(resource or "").strip().casefold()
    if not resource:
        return None
    maps_path = REPORTS / "map_names.json"
    points_path = REPORTS / "monster_points_all_offline.json"
    try:
        maps, index = _load_index(str(maps_path), str(points_path),
                                  maps_path.stat().st_mtime_ns, points_path.stat().st_mtime_ns)
        entry = maps.get(str(map_id)) or {}
        if str(entry.get("resource") or "").strip().casefold() != resource:
            return None
        candidates = sorted((math.hypot(pos[0] - x, pos[2] - z), pos[1])
                            for pos in index.get(map_id, ()))
        candidates = [item for item in candidates if item[0] <= 8.0]
        if not candidates or any(abs(item[1] - candidates[0][1]) > 3.0 for item in candidates[1:]):
            return None
        return candidates[0][1], f"离线怪物刷新点（距目标 {candidates[0][0]:.1f} 米）"
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
