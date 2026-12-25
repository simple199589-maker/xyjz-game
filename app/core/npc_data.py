# -*- coding: utf-8 -*-
"""正式 NPC 静态数据：受版本管理的 data/npc_points.json 加载与校验。

数据由 tools/publish_npc_data.py 从游戏内直读导出（UTF-16 名字）发布。
异常条目（乱码、缺字段、非有限坐标、非 local 帧）直接跳过，不进入下拉框。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_NPC_DATA_PATH = ROOT / "data" / "npc_points.json"
_MAX_COORD = 1_000_000


@dataclass(frozen=True)
class NpcPoint:
    point_id: int
    config_id: int
    name: str
    map_id: int
    map_name: str
    position: tuple[float, float, float]


@dataclass(frozen=True)
class NpcCatalog:
    version: int
    coordinate_frame: str
    points: tuple[NpcPoint, ...]
    skipped: int
    source: str
    error: str | None = None
    maps: frozenset[int] = field(default=frozenset())

    def __post_init__(self) -> None:
        object.__setattr__(self, "maps", frozenset(point.map_id for point in self.points))

    def points_for(self, map_id: int) -> list[NpcPoint]:
        """当前地图 NPC，按名称排序（重名按点位ID二次排序）。"""
        return sorted(
            (point for point in self.points if point.map_id == int(map_id)),
            key=lambda point: (point.name, point.point_id),
        )

    def find(self, map_id: int, point_id: int) -> NpcPoint | None:
        for point in self.points:
            if point.map_id == int(map_id) and point.point_id == int(point_id):
                return point
        return None

    @staticmethod
    def label(point: NpcPoint, same_map_points: list[NpcPoint]) -> str:
        """重名 NPC 显示“名称 · 点位ID”以区分。"""
        duplicates = sum(1 for other in same_map_points if other.name == point.name)
        return f"{point.name} · {point.point_id}" if duplicates > 1 else point.name


def _is_valid_name(name: str) -> bool:
    text = str(name).strip()
    if not text or "\ufffd" in text:
        return False
    return all(ord(char) >= 0x20 for char in text)


def _valid_point(raw: Any) -> NpcPoint | None:
    if not isinstance(raw, dict):
        return None
    try:
        point_id = int(raw.get("point_id") or 0)
        config_id = int(raw.get("config_id") or 0)
        map_id = int(raw.get("map_id") or 0)
    except (TypeError, ValueError):
        return None
    name = str(raw.get("name") or "")
    if point_id <= 0 or map_id <= 0 or not _is_valid_name(name):
        return None
    if str(raw.get("coordinate_frame") or "local") != "local":
        return None
    position = raw.get("position")
    if not isinstance(position, (list, tuple)) or len(position) != 3:
        return None
    try:
        coords = tuple(float(value) for value in position)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(value) and abs(value) <= _MAX_COORD for value in coords):
        return None
    return NpcPoint(
        point_id=point_id,
        config_id=config_id,
        name=name,
        map_id=map_id,
        map_name=str(raw.get("map_name") or ""),
        position=coords,
    )


def load_npc_catalog(path: Path | None = None) -> NpcCatalog:
    """加载并校验正式 NPC 静态表；异常条目跳过并计数。

    缺失文件或损坏 JSON 不抛异常：返回空目录并附 error 文案，
    让面板显示“当前地图暂无 NPC 数据”而不是让整个助手崩溃。
    """
    target = Path(path or DEFAULT_NPC_DATA_PATH)
    source = str(target)
    if not target.is_file():
        return NpcCatalog(0, "", (), 0, source, error="NPC 数据文件缺失")
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return NpcCatalog(0, "", (), 0, source, error=f"NPC 数据文件读取失败：{exc}")
    raw_points = data.get("points") if isinstance(data, dict) else None
    if not isinstance(raw_points, list):
        return NpcCatalog(0, "", (), 0, source, error="NPC 数据缺少 points 列表")
    valid: list[NpcPoint] = []
    skipped = 0
    for raw in raw_points:
        point = _valid_point(raw)
        if point is None:
            skipped += 1
        else:
            valid.append(point)
    return NpcCatalog(
        version=int(data.get("version") or 0) if isinstance(data, dict) else 0,
        coordinate_frame=str(data.get("coordinate_frame") or "") if isinstance(data, dict) else "",
        points=tuple(valid),
        skipped=skipped,
        source=source,
        error=None,
    )
