# -*- coding: utf-8 -*-
"""离线刷怪点查询：怪物配置 ID → 地图刷怪坐标。

数据源是 ``runtime/reports/monster_points_all_offline.json``，由
``tools/rebuild_boss_table.py`` 从 ``raw_MonsterPointConfigData.bytes`` 解析。
点位 ID 的高位编码地图 ID（``id // 10^k`` 命中 MapConfig），这里用
``map_names.json`` 的键校验。
"""
from __future__ import annotations

import json
import math
import threading
import time
from pathlib import Path
from typing import Any

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[1]
REPORT_DIR = local_root(ROOT) / "runtime" / "reports"
NAME_MAP_PATH = REPORT_DIR / "monster_name_configs.json"
# 运行时看到的怪物位置：离线表没记录的怪（如某些活动怪）靠它固化刷怪点。
LEARNED_POINTS_PATH = REPORT_DIR / "learned_monster_points.json"
EXCLUSIONS_PATH = REPORT_DIR / "learned_monster_exclusions.json"

_CACHE: dict[str, dict[int, list[dict[str, Any]]]] = {}
_NAME_MAP_LOCK = threading.Lock()
_LEARNED_NAMES: dict[int, str] | None = None
_LEARNED_POINTS: list[dict[str, Any]] | None = None
_LEARNED_POINTS_LOCK = threading.Lock()
_EXCLUSIONS_CACHE: tuple[float, list[dict[str, Any]]] | None = None


def load_point_exclusions() -> list[dict[str, Any]]:
    """用户手动排除的刷怪区域，不参与游走轮巡和大地图标注。"""
    global _EXCLUSIONS_CACHE
    try:
        mtime = EXCLUSIONS_PATH.stat().st_mtime
    except OSError:
        return []
    if _EXCLUSIONS_CACHE is not None and _EXCLUSIONS_CACHE[0] == mtime:
        return _EXCLUSIONS_CACHE[1]
    try:
        data = json.loads(EXCLUSIONS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    raw = data.get("areas") if isinstance(data, dict) else None
    areas: list[dict[str, Any]] = []
    for row in raw or []:
        if not isinstance(row, dict):
            continue
        center = row.get("center") or ()
        try:
            if len(center) != 2:
                continue
            areas.append({
                "map_id": int(row.get("map_id") or 0),
                "config_id": int(row.get("config_id") or 0),
                "x": float(center[0]),
                "z": float(center[1]),
                "radius": float(row.get("radius") or 0.0),
            })
        except (TypeError, ValueError):
            continue
    _EXCLUSIONS_CACHE = (mtime, areas)
    return areas


def is_point_excluded(map_id: int, config_id: int, x: float, z: float) -> bool:
    for area in load_point_exclusions():
        if area["map_id"] and int(area["map_id"]) != int(map_id):
            continue
        if area["config_id"] and int(area["config_id"]) != int(config_id):
            continue
        if area["radius"] > 0 and math.hypot(x - area["x"], z - area["z"]) <= area["radius"]:
            return True
    return False


def _map_ids() -> set[int]:
    try:
        data = json.loads((REPORT_DIR / "map_names.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {int(key) for key in data if str(key).isdigit()}


def resolve_map_id(point_id: int, map_ids: set[int]) -> int:
    """刷怪点 ID 高位就是地图 ID；按 4/5/6 位逐级匹配。"""
    for digits in (4, 5, 6):
        candidate = int(point_id) // (10 ** digits)
        if candidate in map_ids:
            return candidate
    return 0


def load_monster_points() -> dict[int, list[dict[str, Any]]]:
    """返回 ``config_id -> [{point_id, map_id, position, is_boss}]``（带缓存）。"""
    path = REPORT_DIR / "monster_points_all_offline.json"
    key = str(path.resolve())
    cached = _CACHE.get(key)
    if cached is not None:
        return cached
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        # First install: learned points can be used without an offline table.
        return {}
    map_ids = _map_ids()
    result: dict[int, list[dict[str, Any]]] = {}
    for row in data.get("rows") or []:
        if not isinstance(row, dict):
            continue
        config_id = int(row.get("config_id") or 0)
        position = tuple(float(value) for value in row.get("pos") or ())
        if not config_id or len(position) != 3:
            continue
        point_id = int(row.get("id") or 0)
        result.setdefault(config_id, []).append(
            {
                "point_id": point_id,
                "map_id": resolve_map_id(point_id, map_ids),
                "position": position,
                "is_boss": int(row.get("is_boss") or 0),
            }
        )
    _CACHE[key] = result
    return result


def points_for(config_id: int, map_id: int | None = None) -> list[dict[str, Any]]:
    """按怪物配置 ID 查刷怪点；给了 ``map_id`` 就只返回该地图的点。"""
    points = load_monster_points().get(int(config_id), [])
    if map_id is None:
        return list(points)
    return [point for point in points if int(point["map_id"]) == int(map_id)]


def _read_name_map(path: Path) -> dict[int, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    result: dict[int, str] = {}
    for key, value in data.items():
        try:
            config_id = int(key)
        except (TypeError, ValueError):
            continue
        name = str(value or "").strip()
        if config_id and name:
            result[config_id] = name
    return result


def learned_config_names() -> dict[int, str]:
    """运行时从场景快照学到的 ``config_id → 名称``（带缓存）。"""
    global _LEARNED_NAMES
    with _NAME_MAP_LOCK:
        if _LEARNED_NAMES is None:
            _LEARNED_NAMES = _read_name_map(NAME_MAP_PATH)
        return dict(_LEARNED_NAMES)


def load_config_names() -> dict[int, str]:
    """合并离线单位名表与运行时学到的映射，供「只打名称」映射到刷怪点。"""
    merged = _read_name_map(REPORT_DIR / "unit_config_names.json")
    merged.update(learned_config_names())
    return merged


def remember_config_names(pairs: Any) -> list[tuple[int, str]]:
    """记录场景里看到的 名称→config_id，返回本次新增的映射。

    离线刷怪点只有 config_id、没有名称：先把游戏里实际看到的名字记下来，
    下次游走就能按名称筛出对应刷怪点。只有出现新映射时才写文件。
    """
    global _LEARNED_NAMES
    fresh: dict[int, str] = {}
    with _NAME_MAP_LOCK:
        if _LEARNED_NAMES is None:
            _LEARNED_NAMES = _read_name_map(NAME_MAP_PATH)
        for config_id, name in pairs:
            try:
                config_id = int(config_id)
            except (TypeError, ValueError):
                continue
            text = str(name or "").strip()
            # 真实怪物配置 ID 都是 6 位以上；过滤测试/脏数据写入。
            if config_id < 100_000 or not text or len(text) > 40:
                continue
            if _LEARNED_NAMES.get(config_id) == text:
                continue
            _LEARNED_NAMES[config_id] = text
            fresh[config_id] = text
        if not fresh:
            return []
        payload = {str(key): _LEARNED_NAMES[key] for key in sorted(_LEARNED_NAMES)}
        try:
            NAME_MAP_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = NAME_MAP_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=0),
                           encoding="utf-8")
            tmp.replace(NAME_MAP_PATH)
        except OSError:
            pass
    return list(fresh.items())


def _read_learned_points() -> list[dict[str, Any]]:
    try:
        data = json.loads(LEARNED_POINTS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("rows") if isinstance(data, dict) else None
    return [row for row in rows or [] if isinstance(row, dict)]


def load_learned_points() -> list[dict[str, Any]]:
    """返回运行时记录下来的怪物位置（挂机/巡图/副本看到怪时自动写入）。

    已排除区域内的历史点仍在缓存里继续累积密度（避免重新记录出现重复行），
    但不会返回给游走轮巡和大地图标注。
    """
    global _LEARNED_POINTS
    with _LEARNED_POINTS_LOCK:
        if _LEARNED_POINTS is None:
            _LEARNED_POINTS = _read_learned_points()
        rows = [dict(row) for row in _LEARNED_POINTS]
    result = []
    for row in rows:
        position = row.get("position") or ()
        try:
            if len(position) >= 3 and is_point_excluded(
                    int(row.get("map_id") or 0), int(row.get("config_id") or 0),
                    float(position[0]), float(position[2])):
                continue
        except (TypeError, ValueError):
            pass
        result.append(row)
    return result


def remember_learned_point(map_id: int, config_id: int, name: str, position: Any,
                           *, min_gap: float = 15.0, observed: int = 1) -> bool:
    """把“运行时看到怪的位置”固化为该怪的刷怪点；附近已有点则累计密度。

    ``observed`` 是本次在同一片区域看到的怪数量：密集区每次采样累加得多，
    游走时 ``hits`` 高的簇优先，稀疏的单只怪点排在后面。返回是否新增了
    点位（命中已有点、只累加密度时返回 False）。
    """
    global _LEARNED_POINTS
    try:
        x, y, z = float(position[0]), float(position[1]), float(position[2])
    except (TypeError, ValueError, IndexError):
        return False
    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
        return False
    observed = max(1, int(observed))
    with _LEARNED_POINTS_LOCK:
        if _LEARNED_POINTS is None:
            _LEARNED_POINTS = _read_learned_points()
        now = int(time.time())
        added = False
        for row in _LEARNED_POINTS:
            if int(row.get("config_id") or 0) != int(config_id):
                continue
            if int(row.get("map_id") or 0) != int(map_id):
                continue
            old_pos = row.get("position") or ()
            try:
                if math.hypot(float(old_pos[0]) - x, float(old_pos[2]) - z) > min_gap:
                    continue
                old_hits = int(row.get("hits") or 0)
                total = old_hits + observed
                # 中心按看到过的怪数量加权，单次采样不会把点带偏。
                row["position"] = [
                    float(old_pos[0]) + (x - float(old_pos[0])) * observed / total,
                    float(old_pos[1]) + (y - float(old_pos[1])) * observed / total,
                    float(old_pos[2]) + (z - float(old_pos[2])) * observed / total,
                ]
            except (TypeError, ValueError, IndexError):
                continue
            row["hits"] = total
            row["updated_at"] = now
            break
        else:
            _LEARNED_POINTS.append({
                "map_id": int(map_id),
                "config_id": int(config_id),
                "name": str(name or ""),
                "position": [x, y, z],
                "hits": observed,
                "updated_at": now,
            })
            added = True
        payload = {"version": 1,
                   "source": "运行时看到的怪物位置（挂机/巡图/副本自动记录）",
                   "rows": _LEARNED_POINTS}
        try:
            LEARNED_POINTS_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = LEARNED_POINTS_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=0),
                           encoding="utf-8")
            tmp.replace(LEARNED_POINTS_PATH)
        except OSError:
            pass
        _CLUSTER_CACHE.clear()
        return added


def name_tokens(name_filter: str) -> list[str]:
    """解析「只打名称」为名称片段：``~`` 分组，逗号/分号/空格同级。"""
    raw = str(name_filter or "").replace("～", "~")
    tokens: list[str] = []
    for group in raw.split("~"):
        for separator in ("，", ";", "；", "、", " "):
            group = group.replace(separator, ",")
        tokens.extend(token.strip().lower() for token in group.split(",") if token.strip())
    return tokens


def config_ids_for_names(name_filter: str) -> frozenset[int]:
    """「只打名称」→ 刷怪配置 ID 并集；填两种怪就是两组刷怪点的并集。"""
    tokens = name_tokens(name_filter)
    if not tokens:
        return frozenset()
    names = load_config_names()
    return frozenset(config_id for config_id, name in names.items()
                     if any(token in name.lower() for token in tokens))


def wander_approach_point(map_id: int, center: tuple[float, float]) -> tuple[float, float]:
    """返回巡图的落脚点；怪簇中心继续用于找怪和活动范围。"""
    # 落霞山·青石岭。07:57 / 08:39 两次走到 (344,384) 的池塘贴石处卡住，
    # 之前都走过南侧岸上的 (342,389)。只匹配这个簇，允许学习点位的小幅漂移。
    if map_id == 151 and math.dist(center, (338.25, 380.86)) <= 2.0:
        return (342.1, 389.6)
    return center


_CLUSTER_CACHE: dict[tuple[int, float, tuple[int, ...]], list[dict[str, Any]]] = {}


def wander_clusters(map_id: int, radius: float = 20.0,
                    config_ids: Any = None) -> list[dict[str, Any]]:
    """把一张图的普通怪刷怪点按 ``radius`` 邻接聚类，供游走轮巡使用。

    静态配置只有离散刷怪点（没有刷怪半径/巡逻路径），同一片区域往往有
    几十个点，直接逐点巡回会在同一个怪区反复打转。按距离并查集合并成
    簇，返回每簇的中心和点数；BOSS 点不参与（走精英/BOSS 策略）。

    ``config_ids`` 给定时只聚这些怪的点：游走按「只打名称」筛出的怪去
    它自己的刷怪点，不用满地图轮巡。
    """
    from tools.avoid_zones import zones_for_map
    allowed = frozenset(int(value) for value in config_ids) if config_ids else None
    avoid_zones = zones_for_map(int(map_id))
    key = (int(map_id), float(radius), tuple(sorted(allowed or ())),
           tuple((z["x"], z["z"], z["radius"]) for z in avoid_zones))
    cached = _CLUSTER_CACHE.get(key)
    if cached is not None:
        return [dict(row) for row in cached]
    points: list[tuple[float, float]] = []
    weights: list[int] = []
    for config_id, rows in load_monster_points().items():
        if allowed is not None and int(config_id) not in allowed:
            continue
        for point in rows:
            if int(point["map_id"]) != int(map_id) or int(point["is_boss"]):
                continue
            position = point["position"]
            if is_point_excluded(int(map_id), int(config_id),
                                 float(position[0]), float(position[2])):
                continue
            if any(math.hypot(float(position[0]) - z["x"], float(position[2]) - z["z"]) <= z["radius"]
                   for z in avoid_zones):
                continue
            points.append((float(position[0]), float(position[2])))
            weights.append(1)
    # 运行时记录的点位与离线表合并：离线没有的怪（活动怪/新怪）也能按名称巡图。
    # 权重取「这一片看到过多少只怪」（hits），密集区权重高，游走时优先。
    for row in load_learned_points():
        if int(row.get("map_id") or 0) != int(map_id):
            continue
        if allowed is not None and int(row.get("config_id") or 0) not in allowed:
            continue
        position = row.get("position") or ()
        if len(position) >= 3:
            if any(math.hypot(float(position[0]) - z["x"], float(position[2]) - z["z"]) <= z["radius"]
                   for z in avoid_zones):
                continue
            points.append((float(position[0]), float(position[2])))
            weights.append(max(1, int(row.get("hits") or 1)))

    parent = list(range(len(points)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    limit = float(radius) ** 2
    for i in range(len(points)):
        xi, zi = points[i]
        for j in range(i + 1, len(points)):
            xj, zj = points[j]
            if (xi - xj) ** 2 + (zi - zj) ** 2 <= limit:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri
    groups: dict[int, list[int]] = {}
    for index in range(len(points)):
        groups.setdefault(find(index), []).append(index)
    result = []
    for members in groups.values():
        center = (sum(points[i][0] for i in members) / len(members),
                  sum(points[i][1] for i in members) / len(members))
        if any(math.hypot(center[0] - z["x"], center[1] - z["z"]) <= z["radius"] for z in avoid_zones):
            center = min((points[i] for i in members), key=lambda point: math.dist(point, center))
        result.append({
            "center": center,
            "count": len(members),
            "hits": sum(weights[i] for i in members),
            "positions": tuple(points[i] for i in members),
        })
    _CLUSTER_CACHE[key] = result
    return [dict(row) for row in result]
