# -*- coding: utf-8 -*-
"""User-defined teleport/flight points stored separately from NPC exports.

The authoritative ``all_map_npcs.json`` file is an extracted game dataset and
must remain immutable.  This module stores user-created points in the extension
file ``runtime/reports/custom_flight_points.json`` and groups them by the live
business ``MapConfig.Id``.
"""

from __future__ import annotations

import json
import math
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from common.paths import local_root


ROOT = Path(__file__).resolve().parents[1]
FLIGHT_POINTS_PATH = local_root(ROOT) / "runtime" / "reports" / "custom_flight_points.json"


def _empty_catalog() -> dict[str, Any]:
    return {
        "version": 1,
        "source": "user-defined flight points; extension of map NPC points",
        "coordinate_frame": "local",
        "maps": {},
    }


def load_flight_points(path: Path = FLIGHT_POINTS_PATH) -> dict[str, Any]:
    """Load the extension catalog without touching ``all_map_npcs.json``."""
    target = Path(path)
    if not target.is_file():
        return _empty_catalog()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法解析飞行点扩展文件 {target}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"飞行点扩展文件根节点不是对象: {target}")
    maps = data.get("maps")
    if not isinstance(maps, dict):
        data["maps"] = {}
    data.setdefault("version", 1)
    data.setdefault("coordinate_frame", "local")
    return data


def save_flight_points(data: dict[str, Any], path: Path = FLIGHT_POINTS_PATH) -> None:
    """Atomically save the extension catalog using tmp + replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)


def _validated_name(name: str) -> str:
    value = str(name or "").strip()
    if not value:
        raise ValueError("飞行点名称不能为空")
    if len(value) > 64:
        raise ValueError("飞行点名称不能超过 64 个字符")
    if any(ord(char) < 0x20 for char in value):
        raise ValueError("飞行点名称不能包含控制字符")
    return value


def _validated_position(position: Any) -> list[float]:
    try:
        values = [round(float(value), 4) for value in position]
    except (TypeError, ValueError) as exc:
        raise ValueError("飞行点坐标必须是三个数字") from exc
    if len(values) != 3 or not all(
        math.isfinite(value) and abs(value) <= 1_000_000 for value in values
    ):
        raise ValueError("飞行点坐标必须是三个有限且合理的数字")
    return values


def upsert_flight_point(
    catalog: dict[str, Any],
    *,
    map_id: int,
    map_name: str,
    scene_name: str,
    resource_name: str,
    line: int,
    name: str,
    position: Any,
) -> dict[str, Any]:
    """Add or update a named point under one business map.

    A repeated name on the same map updates that point's location.  The same
    name may be used independently on another map.
    """
    resolved_map_id = int(map_id)
    if not 0 < resolved_map_id <= 99_999:
        raise ValueError("缺少有效的业务地图 ID")
    resolved_name = _validated_name(name)
    resolved_position = _validated_position(position)
    maps = catalog.setdefault("maps", {})
    if not isinstance(maps, dict):
        maps = {}
        catalog["maps"] = maps
    key = str(resolved_map_id)
    map_entry = maps.get(key)
    if not isinstance(map_entry, dict):
        map_entry = {"map_id": resolved_map_id, "points": []}
        maps[key] = map_entry
    map_entry.update(
        {
            "map_id": resolved_map_id,
            "map_name": str(map_name or f"地图{resolved_map_id}"),
            "scene_name": str(scene_name or ""),
            "resource_name": str(resource_name or ""),
        }
    )
    points = map_entry.get("points")
    if not isinstance(points, list):
        points = []
        map_entry["points"] = points
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    existing = next(
        (
            point
            for point in points
            if isinstance(point, dict)
            and str(point.get("name") or "").strip().casefold()
            == resolved_name.casefold()
        ),
        None,
    )
    action = "updated" if existing is not None else "added"
    if existing is None:
        existing = {
            "point_id": f"fp_{uuid.uuid4().hex}",
            "created_at": now,
        }
        points.append(existing)
    existing.update(
        {
            "name": resolved_name,
            "position": resolved_position,
            "coordinate_frame": "local",
            "line_at_capture": int(line or 0),
            "updated_at": now,
        }
    )
    catalog["updated_at"] = now
    return {
        "operation": "add_flight_point",
        "action": action,
        "map_id": resolved_map_id,
        "map_name": map_entry["map_name"],
        "scene_name": map_entry["scene_name"],
        "resource_name": map_entry["resource_name"],
        "line": int(line or 0),
        "point_id": existing["point_id"],
        "name": resolved_name,
        "position": resolved_position,
        "map_point_count": len(points),
    }


def capture_and_save_flight_point(
    pm: object,
    bridge: object,
    name: str,
    *,
    scene_address: int = 0,
    path: Path = FLIGHT_POINTS_PATH,
) -> dict[str, Any]:
    """Capture live map + the model's current Transform and persist a point.

    ``HeroUnit.position`` can lag behind the rendered/physical character after
    direct movement.  Resolve the live movement manager and read its bound
    ``UnityEngine.Transform.position`` as the final operation immediately
    before saving.
    """
    from tools.map_init_capture import capture_current_map
    from tools.live_movement import resolve_hero_move_binding

    captured = capture_current_map(
        pm,
        bridge,
        # Force a current GameScene resolution instead of trusting the panel's
        # last scan cache.  The Transform read below is also performed anew.
        scene_address=0,
        report={},
    )
    movement = resolve_hero_move_binding(pm, bridge)
    current_position = [round(float(value), 4) for value in movement.position]
    catalog = load_flight_points(path)
    result = upsert_flight_point(
        catalog,
        map_id=int(captured["map_id"]),
        map_name=str(captured.get("map_name") or ""),
        scene_name=str(captured.get("scene_name") or ""),
        resource_name=str(captured.get("resource_name") or ""),
        line=int(captured.get("line") or 0),
        name=name,
        position=current_position,
    )
    save_flight_points(catalog, path)
    result["output"] = str(Path(path))
    result["position_source"] = "HeroMoveControlManager.Transform.get_position"
    result["transform_address"] = f"0x{movement.transform:X}"
    return result


def delete_flight_point(
    point_id: str,
    *,
    map_id: int | None = None,
    path: Path = FLIGHT_POINTS_PATH,
) -> dict[str, Any]:
    """Delete one user-defined point; never touches the NPC export."""
    resolved_id = str(point_id or "").strip()
    if not resolved_id:
        raise ValueError("缺少飞行点 ID")
    catalog = load_flight_points(path)
    maps = catalog.get("maps")
    if not isinstance(maps, dict):
        raise KeyError(f"未找到飞行点 {resolved_id}")
    keys = [str(int(map_id))] if map_id else list(maps)
    for key in keys:
        map_entry = maps.get(key)
        if not isinstance(map_entry, dict):
            continue
        points = map_entry.get("points")
        if not isinstance(points, list):
            continue
        for index, point in enumerate(points):
            if not isinstance(point, dict) or str(point.get("point_id") or "") != resolved_id:
                continue
            removed = points.pop(index)
            result = {
                "operation": "delete_flight_point",
                "map_id": int(map_entry.get("map_id") or key),
                "map_name": str(map_entry.get("map_name") or f"地图{key}"),
                "point_id": resolved_id,
                "name": str(removed.get("name") or ""),
                "position": list(removed.get("position") or []),
                "map_point_count": len(points),
                "output": str(Path(path)),
            }
            if not points:
                maps.pop(key, None)
            catalog["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
            save_flight_points(catalog, path)
            return result
    raise KeyError(f"未找到飞行点 {resolved_id}")


def iter_flight_points(
    catalog: dict[str, Any] | None = None,
    *,
    path: Path = FLIGHT_POINTS_PATH,
) -> list[dict[str, Any]]:
    """Flatten grouped extension points for the panel's NPC/point list."""
    data = catalog if catalog is not None else load_flight_points(path)
    maps = data.get("maps") if isinstance(data, dict) else None
    if not isinstance(maps, dict):
        return []
    rows: list[dict[str, Any]] = []
    for key, map_entry in maps.items():
        if not isinstance(map_entry, dict):
            continue
        try:
            map_id = int(map_entry.get("map_id") or key)
        except (TypeError, ValueError):
            continue
        map_name = str(map_entry.get("map_name") or f"地图{map_id}")
        points = map_entry.get("points")
        if not isinstance(points, list):
            continue
        for point in points:
            if not isinstance(point, dict):
                continue
            try:
                position = _validated_position(point.get("position"))
            except ValueError:
                continue
            rows.append(
                {
                    "point_id": str(point.get("point_id") or ""),
                    "name": str(point.get("name") or "(未命名飞行点)"),
                    "map_id": map_id,
                    "map_name": map_name,
                    "scene_name": str(map_entry.get("scene_name") or ""),
                    "resource_name": str(map_entry.get("resource_name") or ""),
                    "position": position,
                    "coordinate_frame": "local",
                    "line_at_capture": int(point.get("line_at_capture") or 0),
                    "created_at": str(point.get("created_at") or ""),
                    "updated_at": str(point.get("updated_at") or ""),
                }
            )
    return sorted(rows, key=lambda row: (row["map_id"], row["name"].casefold()))


__all__ = [
    "FLIGHT_POINTS_PATH",
    "capture_and_save_flight_point",
    "delete_flight_point",
    "iter_flight_points",
    "load_flight_points",
    "save_flight_points",
    "upsert_flight_point",
]
