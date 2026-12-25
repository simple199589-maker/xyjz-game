# -*- coding: utf-8 -*-
"""正式面板的统一预设点位：当前地图 NPC + 用户自定义飞行点。

NPC 来自受版本管理的 ``data/npc_points.json``；自定义飞行点来自
``runtime/reports/custom_flight_points.json``。两者都使用本地坐标帧，
这里只做合并、去重标签与排序，不写任何游戏内存或数据文件。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.npc_data import NpcCatalog, load_npc_catalog
from tools.custom_flight_points import FLIGHT_POINTS_PATH, iter_flight_points

from common.paths import local_root

_ROOT = Path(__file__).resolve().parents[2]
BOSS_BY_MAP_PATH = local_root(_ROOT) / "runtime" / "reports" / "boss_by_map.json"
UNIT_NAMES_PATH = local_root(_ROOT) / "runtime" / "reports" / "unit_config_names.json"


@dataclass(frozen=True)
class PresetPoint:
    """面板下拉框中的一个可选点。"""

    label: str
    name: str
    source: str  # "npc" | "flight" | "boss"
    point_id: str
    position: tuple[float, float, float]
    map_id: int
    map_name: str


@dataclass(frozen=True)
class PresetPointSet:
    """当前地图可选点集合；自定义文件损坏时仍保留 NPC 点。"""

    points: tuple[PresetPoint, ...]
    error: str | None = None


def _unique_label(label: str, used: set[str]) -> str:
    base = label.strip() or "(未命名点)"
    candidate = base
    index = 2
    while candidate in used:
        candidate = f"{base} ({index})"
        index += 1
    used.add(candidate)
    return candidate


def _load_boss_points(
    map_id: int,
    boss_path: Path,
    names_path: Path,
    map_resource: str = "",
) -> list[tuple[int, str, tuple[float, float, float]]]:
    """读取当前地图 Boss 点位（本地静态表），名字来自 UnitConfig 名称缓存。

    ``boss_by_map.json`` 是离线表，地图改版后同一个 map_id 可能对应旧资源
    （例如 151 已从五道州改成落霞山）。已知当前资源名时只保留资源一致的
    Boss 行，避免把旧地图坐标当成当前地图预设。
    """
    import json

    try:
        rows = json.loads(Path(boss_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    try:
        names = json.loads(Path(names_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        names = {}
    expected = str(map_resource or "").strip().lower()
    out: list[tuple[int, str, tuple[float, float, float]]] = []
    for row in rows:
        if not isinstance(row, dict) or int(row.get("map_id") or 0) != int(map_id):
            continue
        row_resource = str(row.get("map_resource") or "").strip().lower()
        if expected and row_resource and row_resource != expected:
            continue
        try:
            values = tuple(float(value) for value in row.get("pos") or ())
        except (TypeError, ValueError):
            continue
        if len(values) != 3:
            continue
        config_id = int(row.get("config_id") or 0)
        if not config_id:
            continue
        name = str(names.get(str(config_id)) or f"Boss {config_id}")
        out.append((config_id, name, values))
    return out


def load_preset_points(
    map_id: int,
    *,
    catalog: NpcCatalog | None = None,
    flight_path: Path | None = None,
    boss_path: Path | None = None,
    names_path: Path | None = None,
    map_resource: str = "",
) -> PresetPointSet:
    """合并当前地图 NPC 与自定义飞行点，按自定义优先、名称排序。"""
    try:
        resolved_map = int(map_id)
    except (TypeError, ValueError):
        return PresetPointSet((), "当前地图 ID 无效")
    if resolved_map <= 0:
        return PresetPointSet((), "当前地图未识别")
    npc_catalog = catalog if catalog is not None else load_npc_catalog()
    npc_points = npc_catalog.points_for(resolved_map)
    used: set[str] = set()
    rows: list[PresetPoint] = []
    for point in npc_points:
        label = _unique_label(NpcCatalog.label(point, npc_points), used)
        rows.append(
            PresetPoint(
                label=label,
                name=point.name,
                source="npc",
                point_id=str(point.point_id),
                position=tuple(float(value) for value in point.position),
                map_id=resolved_map,
                map_name=point.map_name,
            )
        )

    error: str | None = None
    try:
        flight_rows = iter_flight_points(
            path=Path(flight_path) if flight_path is not None else FLIGHT_POINTS_PATH
        )
    except ValueError as exc:
        flight_rows = []
        error = f"自定义飞行点读取失败：{exc}"
    for row in flight_rows:
        if int(row.get("map_id") or 0) != resolved_map:
            continue
        position = row.get("position")
        try:
            values = tuple(float(value) for value in position)
        except (TypeError, ValueError):
            continue
        if len(values) != 3:
            continue
        name = str(row.get("name") or "(未命名飞行点)")
        label = _unique_label(f"★ {name}", used)
        rows.append(
            PresetPoint(
                label=label,
                name=name,
                source="flight",
                point_id=str(row.get("point_id") or ""),
                position=values,
                map_id=resolved_map,
                map_name=str(row.get("map_name") or ""),
            )
        )
    for config_id, name, values in _load_boss_points(
        resolved_map,
        Path(boss_path) if boss_path is not None else BOSS_BY_MAP_PATH,
        Path(names_path) if names_path is not None else UNIT_NAMES_PATH,
        map_resource,
    ):
        label = _unique_label(f"⚔ {name}", used)
        rows.append(
            PresetPoint(
                label=label,
                name=name,
                source="boss",
                point_id=str(config_id),
                position=values,
                map_id=resolved_map,
                map_name="",
            )
        )
    rows.sort(
        key=lambda item: (
            0 if item.source == "flight" else 1 if item.source == "npc" else 2,
            item.name.casefold(),
        )
    )
    return PresetPointSet(tuple(rows), error)


def find_preset(points: tuple[PresetPoint, ...], label: str) -> PresetPoint | None:
    """按下拉框标签查找点位。"""
    target = str(label or "")
    return next((point for point in points if point.label == target), None)


__all__ = ["PresetPoint", "PresetPointSet", "find_preset", "load_preset_points"]
