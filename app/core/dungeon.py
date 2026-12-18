"""副本目录、飞行点编排与逐点清怪流程（由正式会话线程推进）。"""
from __future__ import annotations

import json
import math
import re
import struct
import threading
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from tools.scene_search import SceneSearch

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[2]
ROUTES_PATH = local_root(ROOT) / "runtime" / "reports" / "dungeon_routes.json"
GATE_POSITIONS_PATH = local_root(ROOT) / "runtime" / "reports" / "gate_positions.json"
CATALOG_PATH = ROOT / "data" / "dungeons.json"
# 自动进门默认只认附近 60 米内的传送门；勾选「地图找门」后不再限制距离。
# 固定入口使用客户端配置坐标；随机入口把运行中见到的刷新候选点记入
# gate_positions.json，下次找门优先检查这些点，再退化为按碰撞网格扫图。
GATE_NEARBY_DISTANCE = 60.0
GATE_SEARCH_STEP = 40.0          # 全图找门的扫描网格步长（米）
GATE_SEARCH_ARRIVED = 5.0        # 距搜索点这么近就换下一个搜索点
GATE_SEARCH_MOVE_INTERVAL = 0.25  # 队列推进的轮询间隔（秒）；只在下发新路点时用
GATE_SEARCH_CHUNK = 60.0         # 全图赶路一次 A* 前瞻距离（米），别只走一小段
GATE_SEARCH_STALL_SECONDS = 5.0  # 搜索点这么久没有位移就换下一个
GATE_ROUTE_RETRY_SECONDS = 8.0   # 远门路线失败后，先让其他候选或搜索路线接手
GATE_SEARCH_MAX_ROUTE = 400      # 搜索点上限，避免大图生成过长路线
GATE_SEARCH_RESCAN_SECONDS = 30.0  # 走完一轮仍没门，隔这么久重新铺路线再找
GATE_POSITION_DEDUPE_DISTANCE = 8.0  # 同一刷新点多次观测时合并
GATE_FIXED_MATCH_DISTANCE = 18.0  # 共享门型按客户端固定入口坐标识别目的地
_GATE_POSITIONS_LOCK = threading.RLock()
# 对话已发出去却一直读不到「进入」按钮：多半是没门票或条件不够。
# 不能无限重试，等这么久就停下来告诉用户原因。
ENTER_OPTION_TIMEOUT = 20.0
DOOR_SNAPSHOT_GRACE = 4.0     # 已确认的门短暂卸载时保留路线的时间（秒）
# 退本回到大地图后的冷却：场景就绪后等这么久再开始下一次进本。
EXIT_COOLDOWN_SECONDS = 6.0


def dungeon_catalog() -> list[dict[str, Any]]:
    """发布目录保证离线可用；客户端更新时补入新的副本和活动地图。"""
    rows = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))["dungeons"]
    result = {int(row["map_id"]): dict(row) for row in rows}
    rush_map_ids: set[int] = set()
    try:
        from tools.npc_dialog_config import _resolve_config
        from tools.collection_points import _decode_msg, _entries
        path = _resolve_config(None, "MapConfigData.bytes")
        for entry in _entries(path.read_bytes()) if path else ():
            fields = {f: v for f, w, v in _decode_msg(entry, 0, len(entry))}
            scene = fields.get(3, b"").decode("utf-8")
            code = fields.get(26, b"").decode("utf-8")
            name = fields.get(2, b"").decode("utf-8", errors="replace")
            if code == "CrazyFight" and "血色巢穴" in name:
                rush_map_ids.add(int(fields[1]))
                continue
            if not (scene.startswith("Single") or (code == "LanDong" and scene.startswith("LvDong"))):
                continue
            map_id = int(fields[1])
            result[map_id] = {
                **result.get(map_id, {}),
                "map_id": map_id, "name": fields[2].decode("utf-8"),
                "scene": scene, "resource": fields[4].decode("utf-8"),
            }
    except (OSError, ValueError, KeyError, TypeError, UnicodeError):
        pass
    if rush_map_ids:
        profile = result.get(3011, {"map_id": 3011, "name": "血色巢穴•混战",
                                    "scene": "CrazyFight", "resource": "C02_3"})
        profile["map_ids"] = sorted(set(profile.get("map_ids", ())) | rush_map_ids)
        profile["rush_entry"] = True
        result[3011] = profile
    return sorted(result.values(), key=lambda row: (row["map_id"] != 1121, row["map_id"]))


def load_routes(path: Path = ROUTES_PATH) -> dict[str, Any]:
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("副本编排文件必须是对象")
    return data


def save_route(map_id: int, point_ids: list[str], *, auto_enter: bool,
               radius: float, auto_exit: bool = False, path: Path = ROUTES_PATH,
               display_order: list[str] | None = None,
               mapwide_gate: bool = False) -> None:
    if not math.isfinite(radius) or not 5 <= radius <= 100:
        raise ValueError("清怪范围必须在 5 到 100 米之间")
    data = load_routes(path)
    data[str(map_id)] = {"point_ids": list(point_ids), "auto_enter": bool(auto_enter),
                         "auto_exit": bool(auto_exit), "radius": radius,
                         "mapwide_gate": bool(mapwide_gate)}
    if display_order is not None:
        data[str(map_id)]["display_order"] = list(display_order)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def load_gate_positions(path: Path = GATE_POSITIONS_PATH) -> dict[str, dict[str, dict[str, list[list[float]]]]]:
    """读取随机入口的实见位置池：{入口地图: {目标地图: {门配置 ID: [[x,y,z], ...]}}}。

    兼容旧版每种门只保存一个坐标的格式；旧记录暂放在目标地图 ``*`` 下，
    仅当门配置本身只对应一个目的地图时复用，避免共享门型串到别的副本。
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    maps = data.get("maps") if isinstance(data, dict) else None
    if not isinstance(maps, dict):
        return {}
    result: dict[str, dict[str, dict[str, list[list[float]]]]] = {}
    for map_key, gates in maps.items():
        if not isinstance(gates, dict):
            continue
        rows: dict[str, dict[str, list[list[float]]]] = {}
        for key, value in gates.items():
            # v2: destination -> UnitConfig id -> list of positions.
            if isinstance(value, dict):
                dest_rows: dict[str, list[list[float]]] = {}
                for config_key, positions in value.items():
                    if not isinstance(positions, (list, tuple)):
                        continue
                    valid: list[list[float]] = []
                    candidates = positions if positions and isinstance(positions[0], (list, tuple)) else [positions]
                    for pos in candidates:
                        if not isinstance(pos, (list, tuple)) or len(pos) != 3:
                            continue
                        try:
                            coords = [float(item) for item in pos]
                        except (TypeError, ValueError):
                            continue
                        if all(math.isfinite(item) for item in coords):
                            valid.append(coords)
                    if valid:
                        dest_rows[str(config_key)] = valid
                if dest_rows:
                    rows[str(key)] = dest_rows
                continue
            # v1: config id -> one position, destination was not stored.
            if isinstance(value, (list, tuple)) and len(value) == 3:
                try:
                    coords = [float(item) for item in value]
                except (TypeError, ValueError):
                    continue
                if all(math.isfinite(item) for item in coords):
                    rows.setdefault("*", {})[str(key)] = [coords]
        if rows:
            result[str(map_key)] = rows
    return result


def save_gate_positions(data: dict[str, dict[str, dict[str, list[list[float]]]]],
                        path: Path = GATE_POSITIONS_PATH) -> None:
    """保存运行中实际见到的随机门刷新点池。"""
    payload = {"version": 2, "source": "运行时观察到的副本入口刷新候选点",
               "maps": data}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def flight_points(map_id: int) -> list[dict[str, Any]]:
    from tools.custom_flight_points import iter_flight_points
    return [row for row in iter_flight_points() if row["map_id"] == int(map_id)]


def resolve_route(map_id: int, point_ids: list[str]) -> list[dict[str, Any]]:
    by_id = {str(row["point_id"]): row for row in flight_points(map_id)}
    if not point_ids:
        raise ValueError("请先从飞行点加入小怪或 BOSS 点并编排顺序")
    if len(set(point_ids)) != len(point_ids):
        raise ValueError("副本流程不能重复加入同一个点位")
    result = []
    for point_id in point_ids:
        row = by_id.get(str(point_id))
        if row is None:
            raise ValueError(f"飞行点已被删除或不属于所选副本：{point_id}，请刷新并重新编排")
        pos = tuple(float(v) for v in row["position"])
        if len(pos) != 3 or not all(math.isfinite(v) and abs(v) <= 100_000 for v in pos):
            raise ValueError(f"飞行点坐标无效：{row['name']}")
        result.append({"point_id": point_id, "name": str(row["name"]), "position": pos,
                       "boss": is_boss_point(row)})
    return result


def is_boss_point(point: dict[str, Any]) -> bool:
    return bool(point.get("boss") or re.search(r"boss|首领", str(point.get("name", "")), re.I))


def default_point_ids(points: list[dict[str, Any]]) -> list[str]:
    """首次使用按小怪序号预填，再追加 BOSS；之后可任意编排。"""
    matches = [(int(m.group(1)), str(p["point_id"])) for p in points
               if not is_boss_point(p)
               and (m := re.fullmatch(r"(?:小怪|怪点)\s*(\d+)", str(p.get("name", ""))))]
    return [point_id for _, point_id in sorted(matches)] + [
        str(p["point_id"]) for p in points if is_boss_point(p)]


def transfer_units() -> dict[int, set[int]]:
    """传送门 UnitConfig ID -> 目的地图，来自当前客户端配置。"""
    from tools.npc_dialog_config import _resolve_config
    from tools.collection_points import _decode_msg, _entries
    result: dict[int, set[int]] = {}
    path = _resolve_config(None, "TransferPointConfigData.bytes")
    if path:
        for entry in _entries(path.read_bytes()):
            fields = {f: v for f, w, v in _decode_msg(entry, 0, len(entry)) if w == 0}
            if fields.get(2) and fields.get(10):
                result.setdefault(int(fields[2]), set()).add(int(fields[10]))
    return result


@lru_cache(maxsize=1)
def transfer_gate_catalog() -> dict[tuple[int, int], list[dict[str, Any]]]:
    """读取入口地图 + 门 UnitConfig -> 目标和可选的固定起点坐标。

    MapConfig 的 transfer group 关联 TransferPointConfig；StartPoint 为空的
    绿洞/蓝洞入口不在这里伪造坐标，由运行时观察逐步学习其随机候选点。
    """
    from tools.npc_dialog_config import _resolve_config
    from tools.collection_points import _decode_msg, _entries

    maps_path = _resolve_config(None, "MapConfigData.bytes")
    groups_path = _resolve_config(None, "TransferGroupConfigData.bytes")
    points_path = _resolve_config(None, "TransferPointConfigData.bytes")
    if not (maps_path and groups_path and points_path):
        return {}

    map_groups: dict[int, set[int]] = {}
    for entry in _entries(maps_path.read_bytes()):
        fields = _decode_msg(entry, 0, len(entry))
        map_id = next((value for field, wire, value in fields if field == 1 and wire == 0), 0)
        if map_id:
            map_groups[int(map_id)] = {int(value) for field, wire, value in fields
                                       if field == 11 and wire == 0}
    group_points: dict[int, set[int]] = {}
    for entry in _entries(groups_path.read_bytes()):
        fields = _decode_msg(entry, 0, len(entry))
        values = {field: value for field, wire, value in fields if wire == 0}
        if values.get(1) and values.get(2):
            group_points[int(values[1])] = {int(value) for field, wire, value in fields
                                           if field == 2 and wire == 0}
    origins: dict[int, set[int]] = {}
    for map_id, group_ids in map_groups.items():
        for group_id in group_ids:
            for point_id in group_points.get(group_id, ()):
                origins.setdefault(point_id, set()).add(map_id)

    result: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for entry in _entries(points_path.read_bytes()):
        fields = _decode_msg(entry, 0, len(entry))
        ids = {field: int(value) for field, wire, value in fields
               if wire == 0 and field in (1, 2, 10)}
        point_id, unit_id, destination = ids.get(1, 0), ids.get(2, 0), ids.get(10, 0)
        coords = [float(struct.unpack("<f", value)[0])
                  for field, wire, value in fields if field == 9 and wire == 5]
        if not (point_id and unit_id and destination):
            continue
        position = (tuple(coords) if len(coords) == 3
                    and all(math.isfinite(value) for value in coords) else None)
        for origin in origins.get(point_id, ()):
            result.setdefault((origin, unit_id), []).append(
                {"point_id": point_id, "destination": destination,
                 "position": position})
    return result


@lru_cache(maxsize=1)
def transfer_gate_points() -> dict[tuple[int, int], list[dict[str, Any]]]:
    """只返回有明确 StartPoint 的固定入口；随机门保留在 catalog 中。"""
    return {key: fixed for key, rows in transfer_gate_catalog().items()
            if (fixed := [row for row in rows if row["position"] is not None])}


def resolve_gate_destinations(map_id: int, config_id: int, position: Any,
                              destinations: set[int]) -> set[int]:
    """为共享 UnitConfig 门型按入口地图上的固定坐标消歧。"""
    if len(destinations) <= 1:
        return set(destinations)
    # 顶级绿洞共用门型，但分别出现在不同外部地图；无 StartPoint 也能
    # 根据地图的 transfer group 确认目的地，不能把它当成无法识别的门。
    local = {int(row["destination"]) for row in
             transfer_gate_catalog().get((int(map_id), int(config_id)), ())} & destinations
    if local:
        destinations = local
        if len(destinations) == 1:
            return set(destinations)
    try:
        x, z = float(position[0]), float(position[2])
    except (TypeError, ValueError, IndexError):
        return set()
    points = [row for row in transfer_gate_points().get((int(map_id), int(config_id)), ())
              if int(row["destination"]) in destinations]
    candidates = [(int(row["destination"]), row["position"][0], row["position"][2])
                  for row in points]
    # 随机门没有客户端 StartPoint；用已学习的目标地图候选点消歧。
    try:
        learned = load_gate_positions().get(str(int(map_id)), {})
        for destination_key, config_rows in learned.items():
            if destination_key == "*" or int(destination_key) not in destinations:
                continue
            for pos in config_rows.get(str(int(config_id)), ()):
                candidates.append((int(destination_key), float(pos[0]), float(pos[2])))
    except (OSError, ValueError, TypeError):
        pass
    if not candidates:
        return set()
    nearest = min(candidates, key=lambda row: math.hypot(x - row[1], z - row[2]))
    distance = math.hypot(x - nearest[1], z - nearest[2])
    if distance > GATE_FIXED_MATCH_DISTANCE:
        return set()
    # If multiple destinations share effectively the same start, it is still ambiguous.
    tied = {destination for destination, px, pz in candidates
            if math.hypot(x - px, z - pz) <= distance + 1.0}
    return tied if len(tied) == 1 else set()


def remember_gate_positions(map_id: int, fields_rows: Any, gates: dict[int, set[int]],
                            *, map_ids: frozenset[int] | None = None) -> bool:
    """共用的门点采集：按真实目的地保存所有实见随机入口，不依赖所选副本。

    map_ids 仅用于限制需要采集的目的地；识别共享门型仍使用完整目的地集合。
    多个会话合并缓存时串行写入，防止各自的观察互相覆盖。
    """
    if not map_id:
        return False
    with _GATE_POSITIONS_LOCK:
        rows: dict[str, dict[str, list[list[float]]]] = {}
        for fields in fields_rows:
            try:
                if (fields.get("config_type") != 7 or fields.get("is_dead")
                        or fields.get("is_disposed")):
                    continue
                config_id = int(fields.get("config_id") or 0)
                pos = fields.get("position")
                if not config_id or not isinstance(pos, (list, tuple)) or len(pos) != 3:
                    continue
                values = [float(value) for value in pos]
                if not all(math.isfinite(value) for value in values):
                    continue
            except (TypeError, ValueError):
                continue
            destinations = resolve_gate_destinations(
                map_id, config_id, values, gates.get(config_id, set()))
            if map_ids is not None:
                destinations &= map_ids
            if not destinations:
                continue
            fixed = any(
                int(row["destination"]) in destinations
                and math.hypot(values[0] - row["position"][0],
                               values[2] - row["position"][2]) <= GATE_FIXED_MATCH_DISTANCE
                for row in transfer_gate_points().get((map_id, config_id), ()))
            if fixed:
                continue
            for destination in destinations:
                rows.setdefault(str(destination), {}).setdefault(str(config_id), []).append(values)
        if not rows:
            return False
        data = load_gate_positions()
        map_rows = data.setdefault(str(map_id), {})
        changed = False
        for destination, config_rows in rows.items():
            target = map_rows.setdefault(destination, {})
            for config_id, positions in config_rows.items():
                existing = target.setdefault(config_id, [])
                for pos in positions:
                    if not any(math.dist(pos, old) <= GATE_POSITION_DEDUPE_DISTANCE for old in existing):
                        existing.append(pos)
                        changed = True
        if changed:
            save_gate_positions(data)
        return changed


def boss_config_ids() -> set[int]:
    from tools.npc_dialog_config import _resolve_config
    from tools.collection_points import _decode_msg, _entries
    result = set()
    path = _resolve_config(None, "UnitConfigData.bytes")
    if path:
        for entry in _entries(path.read_bytes()):
            fields = {f: v for f, w, v in _decode_msg(entry, 0, len(entry))}
            editor = fields.get(16, b"").decode("utf-8", errors="replace").lower()
            if "boss" in editor or "首领" in editor:
                result.add(int(fields[1]))
    return result


_ticket_catalog_cache: tuple[str, int, tuple[dict[str, Any], ...]] | None = None


def ticket_items(profile: dict[str, Any]) -> dict[int, str]:
    """根据道具描述中的副本名称识别门票；保留每种门票的名称。

    只看「所需要/所需」之前的正文本体。获取途径里也会写到别的副本名
    （黑风令的获取途径就写着「【梧竹幽居】」），按整段描述匹配会把别的
    副本门票算进来，没票时还以为有票、在门口一直等进入选项。
    """
    global _ticket_catalog_cache
    ids = {int(v): f"道具 {v}" for v in profile.get("ticket_ids", ()) if str(v).isdigit()}
    names = {str(v).strip() for v in profile.get("ticket_names", ()) if str(v).strip()}
    keywords = {str(v).strip() for v in profile.get("ticket_description_keywords", ()) if str(v).strip()}
    name = str(profile.get("name") or "").strip()
    if name:
        keywords.add(name)
    try:
        from tools.guaji_items import _decode_records
        from tools.npc_dialog_config import _resolve_config
        path = _resolve_config(None, "ItemConfigData.bytes")
        if path is None:
            return ids
        key, modified = str(path), path.stat().st_mtime_ns
        if _ticket_catalog_cache is None or _ticket_catalog_cache[:2] != (key, modified):
            records = tuple(_decode_records(path))
            _ticket_catalog_cache = (key, modified, records)
        for record in _ticket_catalog_cache[2]:
            item_id = record["ints"].get(1)
            item_name = record["strs"].get(5, "").strip()
            description = record["strs"].get(6, "")
            requirement = description.split("所需要")[0]
            if item_id and (int(item_id) in ids or item_name in names or
                            ("门票" in description and any(k in requirement for k in keywords))):
                ids[int(item_id)] = item_name or f"道具 {item_id}"
    except (FileNotFoundError, OSError, ValueError, TypeError):
        pass
    return ids


def ticket_item_ids(profile: dict[str, Any]) -> tuple[int, ...]:
    return tuple(sorted(ticket_items(profile)))


def read_ticket_counts(host: Any, item_ids: tuple[int, ...]) -> dict[int, int] | None:
    if not item_ids or not getattr(host, "_pm", None) or not getattr(host, "_scene_address", 0):
        return None
    try:
        from tools.guaji_items import bag_item_counts_strict
        counts = bag_item_counts_strict(host._pm, host._scene_address)
        return {item_id: counts.get(item_id, 0) for item_id in item_ids}
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, AttributeError, IndexError):
        return None


def read_ticket_count(host: Any, profile: dict[str, Any], item_ids: tuple[int, ...]) -> int | None:
    counts = read_ticket_counts(host, item_ids)
    return sum(counts.values()) if counts is not None else None


def live_monsters(snapshot: Any, anchor: tuple[float, float, float], radius: float,
                  bosses: set[int], *, include_boss: bool = False,
                  parsed: list[tuple[dict[str, Any], dict[str, Any]]] | None = None
                  ) -> list[dict[str, Any]]:
    """坏数据抛错，不能把读失败当成清空；小怪阶段排除 BOSS。"""
    if parsed is None:
        from tools.live_combat import parsed_entities
        parsed = parsed_entities(snapshot.entities)
    result = []
    for row, fields in parsed:
        # IsActive 在当前客户端连玩家、可交互门和存活怪物也为 false，不能作存活判据。
        if fields.get("config_type") != 3 or fields.get("is_dead") or fields.get("is_disposed"):
            continue
        if not include_boss and int(fields.get("config_id") or 0) in bosses:
            continue
        pos = fields.get("position")
        if not pos or len(pos) != 3 or not all(math.isfinite(float(v)) for v in pos):
            raise RuntimeError("怪物位置读取不完整，等待重读")
        if math.hypot(float(pos[0]) - anchor[0], float(pos[2]) - anchor[2]) <= radius:
            result.append(row)
    return result


@dataclass
class DungeonRun:
    profile: dict[str, Any]
    points: list[dict[str, Any]]
    radius: float
    auto_enter: bool
    stage: str = "waiting"
    index: int = 0
    active: bool = True
    stage_at: float = 0.0
    ready_at: float = 0.0
    scene: int = 0
    empty_at: float | None = None
    empty_samples: int = 0
    point_at: float = 0.0
    move_at: float = 0.0
    move_attempt: int = 0
    move_start: tuple[float, float, float] | None = None
    move_progress_position: tuple[float, float, float] | None = None
    move_progress_at: float = 0.0
    pull_dispatch_at: float = 0.0
    # 牵引成立：瞬移后确认真身真的走了一下，再等 1 秒恢复攻击。
    pull_confirmed_at: float | None = None
    door: dict[str, Any] | None = None
    door_scene: int = 0
    door_missing_since: float | None = None
    door_opened: bool = False
    # 对话发出后开始计时：等「进入」按钮出现的时间上限。
    enter_wait_at: float = 0.0
    entry_origin_map: int | None = None
    door_path: list[tuple[float, float]] = field(default_factory=list)
    door_path_index: int = 0
    door_plan_attempt: int = 0
    door_progress_position: tuple[float, float] | None = None
    door_progress_at: float = 0.0
    door_waypoint_issued: int = -1
    # 连续卡住的次数：每次都从门中心重算会得到同一条走不动的路线。
    door_stall_count: int = 0
    # 卡住时选好的脱困点：下一次规划优先走它，走完再重新规划回门。
    door_escape: tuple[float, float] | None = None
    # 当前 door_path 是脱困段（终点不是门）：进门逻辑不能按“门被移动”清掉它。
    door_path_escape: bool = False
    door_move_reject_at: float = 0.0
    last_failed_door: tuple[int, int] | None = None
    gate_route_retry: dict[tuple[int, int, int], float] = field(default_factory=dict)
    # 全图找门/远距离进门的后续路点队列：同一次 A* 的结果在 tick 间连续
    # 下发，避免每秒重规划、每次只走 6 米导致骑马一顿一顿。
    gate_queue: list[tuple[float, float, float]] = field(default_factory=list)
    gate_queue_corners: list[bool] = field(default_factory=list)
    gate_queue_goal: tuple[float, float] | None = None
    gate_queue_scene: int = 0
    gate_queue_issued: tuple[float, float, float] | None = None
    gate_queue_issued_corner: bool = False
    gate_queue_issued_at: float = 0.0
    gate_queue_progress: tuple[float, float] | None = None
    gate_queue_progress_at: float = 0.0
    gate_queue_stalls: int = 0
    gate_queue_arrival: float = 2.0
    gate_recovery_origin: tuple[float, float] | None = None
    gate_recovery_tried: list[tuple[float, float]] = field(default_factory=list)
    gate_observations: dict[tuple[float, float], SceneSearch] = field(default_factory=dict)
    gate_search_areas: dict = field(default_factory=dict)
    gate_search_known: set[tuple[float, float]] = field(default_factory=set)
    entry_origin_samples: int = 0
    entry_origin_check_at: float = 0.0
    status: str = "等待进入副本并初始化"
    seen_monsters: set[int] = field(default_factory=set)
    dead_monsters: set[int] = field(default_factory=set)
    monster_objects: dict[int, tuple[int, int]] = field(default_factory=dict)
    last_health: dict[int, int] = field(default_factory=dict)
    attack_confirmed: bool = False
    combat_confirmed: bool = False
    feedback_at: float = 0.0
    clear_recovery_at: float = 0.0
    clear_recovery_attempt: int = 0
    dodge: Any = None
    boss_seen: bool = False
    retry_at: float = 0.0
    resume_stage: str = "waiting"
    interrupted: bool = False
    auto_exit: bool = False
    runtime_reader: Any = None
    exit_check_at: float = 0.0
    exit_zero_at: float | None = None
    exit_zero_samples: int = 0
    exit_total: int = 0
    exit_ui: int = 0
    exit_requested_at: float | None = None
    exit_cooldown_started: float | None = None
    clear_zero_at: float | None = None
    clear_zero_samples: int = 0
    clear_zero_ui: int = 0
    clear_zero_total: int = 0
    clear_zero_check_at: float = 0.0
    clear_remaining_bosses: frozenset[int] = field(default_factory=frozenset)
    point_counter_started: bool = False
    point_counter_baseline: tuple[int, int, int, int] | None = None
    point_counter_outside: dict[int, tuple[int, int]] = field(default_factory=dict)
    point_counter_valid: bool = False
    point_counter_samples: int = 0
    point_counter_at: float | None = None
    point_counter_check_at: float = 0.0
    dodge_pull_origin: tuple[float, float, float] | None = None
    dodge_landing_target: tuple[float, float, float] | None = None
    dodge_pull_circle_center: tuple[float, float, float] | None = None
    dodge_pull_tried: set[tuple[float, float, float]] = field(default_factory=set)
    dodge_rectangle_sources: tuple = ()
    ticket_ids: tuple[int, ...] = ()
    hero_dead_logged: bool = False
    entry_only: bool = False
    # 地图找门：附近没有通往所选副本的传送门时，按当前地图碰撞网格
    # 走遍全图寻找。只在进门前生效，进本后的清怪流程完全不变。
    mapwide_gate: bool = False
    gate_search_scene: int = 0
    gate_search_map: int = 0
    gate_search_targets: list[tuple[float, float]] = field(default_factory=list)
    gate_search_index: int = 0
    gate_search_move_at: float = 0.0
    gate_search_progress: tuple[float, float] | None = None
    gate_search_progress_at: float = 0.0
    gate_search_exhausted_at: float = 0.0
    # 牵引确认真身走动的最小前进位移（米）；客户端距目标 0.25m 就停，
    # 取 0.25 并要求沿牵引方向，避免把瞬移回读抖动当成牵引成立。
    PULL_CONFIRM_DISTANCE = 0.25
    # 确认真身走动后，留一个短复查窗口给坐标回弹和新的预警。
    PULL_ATTACK_DELAY = 0.15

    def __post_init__(self) -> None:
        self.stage_at = time.monotonic()
        self.bosses = boss_config_ids()
        self.gates: dict[int, set[int]] | None = None
        self.ticket_ids = ticket_item_ids(self.profile)

    @property
    def point(self) -> dict[str, Any]:
        return self.points[self.index]

    @property
    def boss_fight(self) -> bool:
        # 抢进模式没有点位（points 为空），不能直接访问 point。
        return bool(self.points) and is_boss_point(self.point)

    @property
    def map_ids(self) -> frozenset[int]:
        return frozenset(int(value) for value in self.profile.get(
            "map_ids", (self.profile["map_id"],)))

    def matches_map(self, map_id: int) -> bool:
        return int(map_id or 0) in self.map_ids

    def publish(self, host: Any, message: str) -> None:
        self.status = message
        host._emit("dungeon", {"active": self.active, "stage": self.stage, "message": message,
                               "index": self.index, "map_id": self.profile["map_id"]})
        host._log("副本", message)

    def finish(self, host: Any, message: str) -> None:
        from common import nav_lock
        self.active = False
        self.stage = "finished"
        nav_lock.release(f"dungeon:{host.pid}", game_pid=host.pid)
        try:
            host._bridge.pause_auto_attack(scene_address=host._scene_address)
        except Exception as exc:
            host._log("副本", f"停止攻击失败：{exc}")
        self.publish(host, message)

    def transition(self, host: Any, stage: str, now: float, message: str) -> None:
        self.stage = stage
        self.stage_at = now
        self.publish(host, message)

    @staticmethod
    def door_key(door: dict[str, Any]) -> tuple[int, int]:
        return int(door.get("unit_id") or 0), int(str(door.get("unit_address") or "0"), 0)

    def reset_door(self, now: float, *, skip: bool = False) -> None:
        self.gate_observations.clear()
        self.gate_search_progress = None
        self.gate_search_move_at = 0.0
        self._clear_gate_queue()
        if skip and self.door is not None:
            self.last_failed_door = self.door_key(self.door)
        self.door = None
        self.door_scene = 0
        self.door_missing_since = None
        self.door_opened = False
        self.enter_wait_at = 0.0
        self.door_path.clear()
        self.door_path_index = self.door_plan_attempt = 0
        self.door_progress_position = None
        self.door_waypoint_issued = -1
        self.door_stall_count = 0
        self.door_escape = None
        self.door_path_escape = False
        self.move_at = 0

    def hold(self, host: Any, message: str, now: float, delay: float | None = None) -> None:
        """运行异常只暂停动作并重试；开关由用户手动关闭。"""
        if self.stage != "retry":
            self.resume_stage = self.stage
        if delay is None:
            # 瞬移失败/落点仍被覆盖要赶在技能命中前重试，不能按普通异常等 3 秒。
            delay = 0.5 if "躲技能瞬移" in message else 3.0
        self.retry_at = now + max(0.1, float(delay))
        self.empty_at = None
        self.empty_samples = 0
        self.exit_zero_at = None
        self.exit_zero_samples = 0
        self.clear_zero_at = None
        self.clear_zero_samples = 0
        try:
            host._bridge.pause_auto_attack(scene_address=host._scene_address)
        finally:
            self.transition(host, "retry", now, f"副本保持开启，等待重试：{message}")

    def teleport_pull(self, host: Any, target: tuple, pull: tuple, now: float, *,
                      rectangle_sources: tuple = (), circle_center: tuple | None = None) -> None:
        started = time.monotonic()
        with host._position_lock:
            result = host._do_teleport_target(target)
        status = str(result.get("status") or "")
        if status == "check_position":
            # 瞬移已下发，只是回读落点偏差 >=2m。按实际位置重新判断：
            # 仍在所有技能范围外就以实际位置继续牵引，不无谓暂停 3 秒。
            host._tick_position()
            actual = host._position
            dodge = self.get_dodge(host)
            if (actual is not None and math.dist(tuple(actual), target) <= 6.0
                    and dodge.safe(tuple(actual))):
                host._log("副本躲避", f"瞬移落点偏差 {math.dist(tuple(actual), target):.2f}m，"
                                      f"按实际位置继续牵引")
                target = tuple(float(value) for value in actual)
            else:
                raise RuntimeError(f"躲技能瞬移未成功：{status}")
        elif status != "success":
            raise RuntimeError(f"躲技能瞬移未成功：{status}")
        # 下发成功后即进入待牵引状态；即使本轮位置回读失败，重试也不能直接攻击。
        self.move_start = None
        self.pull_confirmed_at = None
        self.dodge_landing_target = target
        self.dodge_pull_origin = None
        self.dodge_pull_circle_center = circle_center
        self.dodge_pull_tried.clear()
        self.dodge_rectangle_sources = rectangle_sources
        self.step_out_target = pull
        self.move_attempt = 0
        self.move_at = 0
        self.transition(host, "dodge_pull", now, f"{self.point['name']}：已瞬移避开技能，短走牵引真身")
        host._tick_position()
        if host._position is None or math.dist(host._position, target) > 2:
            raise RuntimeError("躲技能瞬移落点回读未到位")
        dodge = self.get_dodge(host)
        if not dodge.safe(tuple(host._position)):
            reason = dodge.unsafe_reason(tuple(host._position)) or "落点复核未通过"
            raise RuntimeError(f"躲技能瞬移{reason}：{tuple(round(float(v), 2) for v in host._position)}")
        self.move_start = tuple(host._position)
        self.dodge_pull_origin = self.move_start
        if (math.dist(self.move_start, target) > 0.15 or not self.dodge.pull_path_safe(self.move_start, pull)
                or (circle_center is not None
                    and not self.dodge.circle_pull_near_landing(pull, self.move_start, circle_center))):
            pull_options = (dict(circle_center=circle_center, check_navigation=True)
                            if circle_center is not None or self.dodge.verify_pull_navigation is True else {})
            pull = self.dodge.pull_target(self.move_start, landing=self.move_start,
                                          rectangle_sources=rectangle_sources, **pull_options)
        self.step_out_target = pull
        self.dodge_pull_tried = {tuple(pull)}
        self.move_progress_position = self.move_start
        host._dungeon_walk(pull)
        issued = now + max(0.0, time.monotonic() - started)
        self.move_progress_at = issued
        self.move_at = issued
        self.pull_dispatch_at = issued

    def get_dodge(self, host: Any) -> Any:
        if self.dodge is None:
            from app.core.dungeon_dodge import DungeonDodge
            from tools.skill_catalog import SkillCatalog
            self.dodge = DungeonDodge(SkillCatalog.load(), self, host)
        return self.dodge

    def tick_dodge(self, host: Any, snapshot: Any, now: float) -> bool:
        if not self.active or self.entry_only:
            return False
        from tools.mail_object_reader import _read_ptr
        self.get_dodge(host)
        hero = _read_ptr(host._pm, self.scene + 104)
        collect = getattr(host, "_combat_sample", None)
        if callable(collect):
            collect(snapshot, hero, now, dungeon=self)
        self.dodge.update_context(host._pm, host._bridge, tuple(host._position), snapshot.entities,
                                  scene_address=self.scene, hero=hero)
        result = self.dodge.tick(host._pm, host._bridge, tuple(host._position), snapshot.entities,
                                 now=now, scene_address=self.scene, hero=hero)
        if result.get("handled"):
            note = getattr(host, "_combat_event", None)
            if callable(note):
                note("dodge_state", stage=self.stage, result=result)
        # 出圈后只依据实时覆盖判断；残留施法计时不能阻止牵引完成后立刻攻击。
        return bool(result.get("handled"))

    def nearby_boss(self, host: Any, snapshot: Any, *, distance: float = 20.0) -> bool:
        """小怪点也观察接近的 BOSS，不因此提前攻击它。"""
        for row in snapshot.entities:
            fields = json.loads(row["fields"])
            if (fields.get("config_type") != 3 or fields.get("is_dead") or fields.get("is_disposed")
                    or int(fields.get("config_id") or 0) not in self.bosses):
                continue
            pos = fields.get("position")
            if pos and len(pos) == 3 and math.hypot(float(pos[0]) - host._position[0],
                                                     float(pos[2]) - host._position[2]) <= distance:
                return True
        return False

    def tick_auto_exit(self, host: Any, now: float) -> None:
        if now < self.exit_check_at:
            return
        self.exit_check_at = now + 1
        if self.exit_requested_at is not None:
            if now - self.exit_requested_at < 15:
                # An exit confirmation can cover the counter panel.
                host._bridge.dungeon_exit(scene_address=self.scene, ui_address=self.exit_ui, confirm=True)
                return
            self.exit_requested_at = None
            self.exit_zero_at = None
            self.exit_zero_samples = 0
        try:
            if self.runtime_reader is None:
                from tools.dungeon_runtime import DungeonRuntime
                self.runtime_reader = DungeonRuntime(host._pm, host._bridge)
            state = self.runtime_reader.read(self.scene, host.current_map_id())
        except Exception as exc:
            self.exit_zero_at = None
            self.exit_zero_samples = 0
            message = f"本轮编排已清完；剩余数量未确认，暂不退本：{exc}"
            if message != self.status:
                self.publish(host, message)
            return
        remaining, total = state["remaining"], state["total"]
        # 整本面板的剩余数才是退本依据，不用本地见过/击杀的数量替代。
        if remaining != 0 or total <= 0 or state.get("killed") not in (None, total):
            self.exit_zero_at = None
            self.exit_zero_samples = 0
            message = f"本轮编排已清完；游戏剩余怪物 {remaining}/{total}，等待清零，不退本"
            if message != self.status:
                self.publish(host, message)
            return
        if self.exit_total != total or self.exit_ui != state["ui_address"]:
            self.exit_zero_at = None
            self.exit_zero_samples = 0
        self.exit_total = total
        self.exit_ui = state["ui_address"]
        if self.exit_zero_at is None:
            self.exit_zero_at = now
        self.exit_zero_samples += 1
        if now - self.exit_zero_at < 2 or self.exit_zero_samples < 3:
            self.publish(host, f"本轮编排已清完；游戏剩余怪物 0/{total}，连续确认后退本")
            return
        response = json.loads(host._bridge.dungeon_exit(scene_address=self.scene,
                                                        ui_address=state["ui_address"]))
        if response.get("dispatched") is not True:
            raise RuntimeError("客户端未确认退本请求，保持开启等待重试")
        self.exit_requested_at = now
        self.publish(host, f"游戏剩余怪物 0/{total}，已请求退本，等待地图切换；副本保持开启")

    def tick(self, host: Any, now: float) -> None:
        from common import nav_lock
        if not self.active:
            return
        lock = nav_lock.active()
        owner = f"dungeon:{host.pid}"
        if lock and lock.get("owner") != owner:
            locked_game = int(lock.get("game_pid") or 0)
            # 只避让同一个游戏号的导航锁；别的号在寻路不该停住这个号的副本。
            if not locked_game or locked_game == int(host.pid):
                self.entry_origin_samples = 0
                self.entry_origin_check_at = 0.0
                self.empty_at = None
                self.empty_samples = 0
                self.exit_zero_at = None
                self.exit_zero_samples = 0
                self.clear_zero_at = None
                self.clear_zero_samples = 0
                return
        nav_lock.refresh(owner, ttl=15, game_pid=host.pid)
        ready = host._ready_for_hold() and host._position is not None
        if ready and host._pm is not None:
            from tools.mail_object_reader import _read, _read_ptr
            hero = _read_ptr(host._pm, host._scene_address + 104)
            if hero and _read(host._pm, hero + 127, 1) == b"\x01":
                if not self.hero_dead_logged:
                    self.hero_dead_logged = True
                    self.publish(host, "角色已死亡，暂停副本动作，等待复活或场景恢复")
                ready = False
            elif self.hero_dead_logged:
                self.hero_dead_logged = False
        current_map = host.current_map_id()
        target_map = self.matches_map(current_map)
        if self.stage == "retry":
            if now < self.retry_at:
                return
            self.stage = self.resume_stage
            self.stage_at = self.point_at = now
            self.feedback_at = 0
            self.move_at = 0
            if self.stage == "dodge_pull":
                # 一轮牵引方向用尽或预警变化后重新选择；仍需确认真实位移，
                # 不把旧的失败方向永久带入后续每一轮。
                self.move_attempt = 0
                self.dodge_pull_tried.clear()
        if self.stage not in ("waiting", "entering", "cooldown", "wrong_map") and (not target_map or (ready and host._scene_address != self.scene)):
            host._bridge.pause_auto_attack(scene_address=host._scene_address)
            self.index = 0
            self.scene = 0
            self.ready_at = 0
            self.door = None
            self.door_scene = 0
            self.door_missing_since = None
            self.door_opened = False
            self.entry_origin_map = None
            self.door_path.clear()
            self.door_path_index = self.door_plan_attempt = 0
            self.door_progress_position = None
            self.door_waypoint_issued = -1
            self.door_stall_count = 0
            self.move_at = 0
            self.dodge = None
            self.interrupted = False
            # 退本/换场景后必须重铺找门路线，否则上一轮的搜索进度会让
            # 下一次进门直接判定“已走遍全图”，角色站在原地不动。
            self.gate_search_scene = 0
            self.gate_search_map = 0
            self.gate_search_targets = []
            self.gate_observations.clear()
            self.gate_search_areas.clear()
            self.gate_search_known.clear()
            self.gate_search_index = 0
            self.gate_search_move_at = 0.0
            self.gate_search_progress = None
            self.gate_search_progress_at = 0.0
            self.gate_search_exhausted_at = 0.0
            self.exit_zero_at = None
            self.exit_zero_samples = 0
            self.exit_total = 0
            self.exit_ui = 0
            self.exit_requested_at = None
            self.exit_check_at = 0
            self.exit_cooldown_started = None
            self.transition(host, "cooldown" if not target_map else "waiting", now,
                            f"已离开副本，等待场景就绪后冷却 {EXIT_COOLDOWN_SECONDS:g} 秒"
                            if not target_map else "副本场景已变化，等待初始化")
        if self.stage == "cooldown":
            if not ready:
                self.exit_cooldown_started = None
                return
            if self.exit_cooldown_started is None:
                self.exit_cooldown_started = now
            if now - self.exit_cooldown_started < EXIT_COOLDOWN_SECONDS:
                return
            self.transition(host, "waiting", now, "退本冷却完成，等待下一次进本")
        if self.stage == "wrong_map":
            if not ready:
                return
            if target_map:
                self.scene = 0
                self.ready_at = 0
                self.transition(host, "waiting", now, "已进入所选副本，等待初始化")
            elif host.current_map_id() == self.entry_origin_map:
                self.door = None
                self.door_scene = 0
                self.door_missing_since = None
                self.door_opened = False
                self.door_path.clear()
                self.door_path_index = self.door_plan_attempt = 0
                self.door_progress_position = None
                self.door_waypoint_issued = -1
                self.door_stall_count = 0
                self.entry_origin_map = None
                self.transition(host, "waiting", now, "已返回入口地图，重新寻找所选副本的门")
            else:
                return
        if self.stage in ("waiting", "entering"):
            # 过渡期只并行计时；任何动作仍需会话 READY。
            observable = ready or (target_map and host._dungeon_transition_observable(current_map))
            if observable and target_map:
                if self.entry_only:
                    self.finish(host, f"已进入{self.profile['name']}，抢进结束，交由手动操作")
                    return
                self.entry_origin_samples = 0
                self.entry_origin_check_at = 0.0
                if self.scene != host._scene_address:
                    self.scene = host._scene_address
                    self.ready_at = now
                if not self.ready_at:
                    self.ready_at = now
                if ready and now - self.ready_at >= 3:
                    self.transition(host, "teleport", now, "初始化稳定，准备第一个点位")
                return
            if (self.stage == "entering" and ready and self.entry_origin_map is not None
                    and host.current_map_id() != self.entry_origin_map):
                self.transition(host, "wrong_map", now,
                                f"进入了非所选副本（当前地图 {host.current_map_id()}，"
                                f"目标 {self.profile['name']} {sorted(self.map_ids)}），请返回入口或手动进入目标副本")
                return
            if self.stage == "entering":
                if (not ready or self.entry_origin_map is None
                        or host.current_map_id() != self.entry_origin_map
                        or host._scene_address != self.door_scene):
                    self.entry_origin_samples = 0
                    self.entry_origin_check_at = 0.0
                elif now - self.stage_at >= 1.0 and now >= self.entry_origin_check_at:
                    self.entry_origin_check_at = now + 0.25
                    if self.entry_map_still_valid(host):
                        self.entry_origin_samples += 1
                    else:
                        self.entry_origin_samples = 0
                    if self.entry_origin_samples >= 3:
                        self.reset_door(now, skip=True)
                        self.entry_origin_map = None
                        self.entry_origin_samples = 0
                        self.transition(host, "waiting", now, "进入后连续确认仍在入口，重新扫描可用传送门")
                        return
            self.ready_at = 0
            if self.auto_enter and self.stage == "waiting" and ready and not target_map:
                self.enter_door(host, now)
            return
        if not ready:
            self.exit_zero_at = None
            self.exit_zero_samples = 0
            self.clear_zero_at = None
            self.clear_zero_samples = 0
            if not self.interrupted:
                host._bridge.pause_auto_attack(scene_address=host._scene_address)
                self.publish(host, "副本保持开启，等待角色和场景恢复")
            self.interrupted = True
            self.ready_at = 0
            return
        if self.interrupted:
            if not self.ready_at:
                self.ready_at = now
            if now - self.ready_at < 3:
                return
            self.interrupted = False
            self.stage_at = self.point_at = now
        if self.stage == "completed":
            nav_lock.release(owner, game_pid=host.pid)
            if self.auto_exit:
                self.tick_auto_exit(host, now)
            return
        if self.stage == "teleport":
            snapshot = host._read_farm_snapshot() if self.boss_fight else None
            if self.boss_fight and snapshot is None:
                # 单位列表暂不可用时不能推断 BOSS 位置，避免误跳固定点。
                return
            if snapshot is not None and snapshot.scene_address != self.scene:
                raise RuntimeError("进入 BOSS 点时场景发生变化")
            # BOSS 提前因仇恨走到角色身边也必须先回编排点：留在小怪点或
            # 走廊会游离在编排点之外，技能躲位和走位区域都不对。无条件
            # 瞬移一次，同时也把服务器位置同步到点位。
            with host._position_lock:
                result = host._do_teleport_target(self.point["position"])
            if result.get("status") != "success":
                raise RuntimeError(f"瞬移未成功：{result.get('status')}")
            host._tick_position()
            if math.dist(host._position, self.point["position"]) > 2:
                raise RuntimeError("瞬移坐标回读未到达点位")
            self.point_at = now
            self.move_at = 0
            self.move_attempt = 0
            self.move_start = None
            self.move_progress_position = None
            self.empty_at = None
            self.empty_samples = 0
            self.seen_monsters.clear()
            self.dead_monsters.clear()
            self.monster_objects.clear()
            self.last_health.clear()
            self.clear_zero_at = None
            self.clear_zero_samples = 0
            self.clear_zero_ui = self.clear_zero_total = 0
            self.clear_zero_check_at = 0
            self.clear_remaining_bosses = frozenset()
            self.point_counter_started = False
            self.point_counter_baseline = None
            self.point_counter_outside.clear()
            self.point_counter_valid = False
            self.point_counter_samples = 0
            self.point_counter_at = None
            self.point_counter_check_at = 0.0
            self.attack_confirmed = False
            self.combat_confirmed = False
            self.feedback_at = 0.0
            self.clear_recovery_at = 0.0
            self.clear_recovery_attempt = 0
            if self.dodge is not None and self.boss_fight:
                self.dodge.origin = tuple(self.point["position"])
            elif not self.boss_fight:
                self.dodge = None
            self.boss_seen = False
            host._auto_farm_last_target = 0
            host._auto_farm_last_unit = 0
            host._range_farm_move = None
            host._range_farm_pursuit = None
            host._range_farm_next_move = 0.0
            self.transition(
                host, "step_out", now,
                f"{self.point['name']}：已到 BOSS 点，短走牵引真身" if self.boss_fight
                else f"{self.point['name']}：短距离寻路走动，等待真身迁移")
            return
        if self.stage in ("step_out", "dodge_pull"):
            pulling = self.stage == "dodge_pull"
            circle_center = self.dodge_pull_circle_center if pulling else None
            if pulling:
                snapshot = host._read_farm_snapshot()
                if snapshot is None:
                    return
                if snapshot.scene_address != self.scene:
                    raise RuntimeError("躲避牵引期间场景发生变化")
                if self.tick_dodge(host, snapshot, now):
                    return
                if self.dodge_pull_origin is None:
                    if math.dist(host._position, self.dodge_landing_target) > 2:
                        raise RuntimeError("躲技能瞬移落点回读未到位")
                    self.dodge_pull_origin = tuple(host._position)
                if circle_center is not None and self.move_at:
                    position = tuple(host._position)
                    if (not self.dodge.circle_pull_readback_ok(
                            self.move_start, position, self.dodge_pull_origin, circle_center)
                            or (self.pull_confirmed_at is not None and not self.dodge.circle_pull_near_landing(
                                position, self.dodge_pull_origin, circle_center))):
                        self.dodge.stop_pull(position)
                        self.pull_confirmed_at = None
                        self.move_at = 0
                        host._log("副本躲避", f"大圆牵引回读 {tuple(round(v, 2) for v in position)} "
                                  f"超出本段短走范围，已下发停步并结束牵引，避免连续纠偏")
                        self.transition(host, "clearing", now,
                                        f"{self.point['name']}：牵引偏离，停止纠偏并重新检查技能")
                        host._auto_farm_attack_at = 0.0
                        return
                if self.pull_confirmed_at is not None:
                    # 上面已重新检查覆盖；牵引确认后不再长时间空等。
                    if now - self.pull_confirmed_at < self.PULL_ATTACK_DELAY:
                        return
                    if circle_center is None:  # 大圆确认起步时已提前停步。
                        self.get_dodge(host).stop_pull(tuple(host._position))
                    else:
                        host._log("副本躲避", f"大圆牵引结束：距圈心 "
                                  f"{self.dodge.distance(host._position, circle_center):.2f}m，"
                                  f"距瞬移落点 {self.dodge.distance(host._position, self.dodge_pull_origin):.2f}m")
                    self.transition(host, "clearing", now, f"{self.point['name']}：牵引完成，恢复攻击")
                    # 牵引打断了上次攻击，不能再受同目标攻击间隔节流。
                    host._auto_farm_attack_at = 0.0
                    self.clear_point(host, now, snapshot=snapshot, dodge_checked=True)
                    return
            elif self.boss_fight:
                snapshot = host._read_farm_snapshot()
                if snapshot is None:
                    return
                if snapshot.scene_address != self.scene:
                    raise RuntimeError("BOSS 点牵引期间场景发生变化")
                if self.tick_dodge(host, snapshot, now):
                    return
            if now - self.stage_at > 20:
                raise RuntimeError("寻路走动超时，未确认角色实际走动；没有跳点")
            if self.move_start is None:
                self.move_start = tuple(host._position)
            if self.move_at:
                dx = host._position[0] - self.move_start[0]
                dz = host._position[2] - self.move_start[2]
                moved = math.hypot(dx, dz)
                if pulling and moved > 3.0:
                    # 复活/服务器拉回造成的坐标跳变不是牵引位移：
                    # 按新位置重新锚定，重新选牵引方向。
                    self.move_start = tuple(host._position)
                    self.move_progress_position = None
                    self.pull_confirmed_at = None
                    self.dodge_landing_target = tuple(host._position)
                    self.dodge_pull_origin = None
                    self.dodge_pull_tried.clear()
                    self.move_attempt = 0
                    self.move_at = 0
                    return
                tx = self.step_out_target[0] - self.move_start[0]
                tz = self.step_out_target[2] - self.move_start[2]
                norm = math.hypot(tx, tz)
                along = (dx * tx + dz * tz) / norm if norm > 0.1 else moved
                if (pulling and self.pull_confirmed_at is None
                        and along >= self.PULL_CONFIRM_DISTANCE
                        and moved >= self.PULL_CONFIRM_DISTANCE):
                    position = tuple(host._position)
                    if circle_center is None or self.dodge.circle_pull_near_landing(
                            position, self.dodge_pull_origin, circle_center):
                        # 瞬移后沿牵引方向真实前进，真身才算是被引过来了。
                        if circle_center is not None:
                            self.dodge.stop_pull(position)
                        self.pull_confirmed_at = now
                        self.publish(host, f"{self.point['name']}：牵引已成立（前进 {along:.2f}m），"
                                     f"{self.PULL_ATTACK_DELAY:.2f} 秒后复查并恢复攻击")
                        return
                    if self.dodge.distance(position, self.step_out_target) <= 0.30:
                        # 坐标跳变后分段收回；未回到原圈边时不能当成牵引完成。
                        self.dodge_pull_tried.discard(tuple(self.step_out_target))
                        self.move_at = 0
                        return
                if not pulling and moved >= 0.4:
                    # 普通 step_out 真身迁移仍按原逻辑，确认走动后立即开打。
                    self.get_dodge(host).stop_pull(tuple(host._position))
                    self.transition(host, "clearing", now, f"{self.point['name']}：寻路走动完成，开始范围攻击")
                    host._auto_farm_attack_at = 0.0
                    self.clear_point(host, now, snapshot=None, dodge_checked=False)
                    return
                if self.move_progress_position is None or math.dist(host._position, self.move_progress_position) >= 0.05:
                    self.move_progress_position = tuple(host._position)
                    self.move_progress_at = now
                path_blocked = pulling and not self.dodge.pull_path_safe(tuple(host._position), self.step_out_target)
                if not path_blocked and now - (max(self.move_at, self.move_progress_at) if pulling else self.move_at) < (0.8 if pulling else 3):
                    if (pulling and now - self.move_progress_at >= 0.25
                            and now - self.pull_dispatch_at >= 0.25):
                        # active=1 只表示命令已接收，不代表角色已起步。
                        # 未见进展时补发同一安全方向，不重置停滞计时。
                        host._dungeon_walk(self.step_out_target)
                        self.pull_dispatch_at = now
                    return
                self.move_attempt += 1
                self.publish(host, f"{self.point['name']}：走动尚未到位，换方向重试")
                if pulling and (circle_center is not None or path_blocked or self.move_attempt > 3):
                    self.get_dodge(host).stop_pull(tuple(host._position))
                if pulling and self.move_attempt > 3:
                    raise RuntimeError("躲避后的牵引方向已重试 3 次仍未确认移动，停止重复走动")
            # 从渲染坐标发起真实寻路；不要求往返，也不再次瞬移。
            check_navigation = pulling and (circle_center is not None or self.dodge.verify_pull_navigation is True)
            planning_started = time.monotonic() if check_navigation else None
            if pulling:
                # 只保留仍在生效的矩形施法者，避免已结束技能的旧来源
                # 永久阻止角色向安全方向牵引。
                active_zones = getattr(self.dodge, "_zones", {})
                active_zones = active_zones if isinstance(active_zones, dict) else {}
                active_sources = tuple(z.get("source_position") for z in active_zones.values()
                                       if z.get("shape") == "rect" and z.get("source_position") is not None)
                self.dodge_rectangle_sources = tuple(src for src in self.dodge_rectangle_sources
                                                     if src in active_sources)
                pull_options = (dict(circle_center=circle_center, check_navigation=True)
                                if check_navigation else {})
                self.step_out_target = self.dodge.pull_target(
                    tuple(host._position), self.move_attempt, landing=self.dodge_pull_origin,
                    tried=tuple(self.dodge_pull_tried),
                    rectangle_sources=self.dodge_rectangle_sources, **pull_options)
                if circle_center is not None:
                    host._log("副本躲避", f"大圆牵引换步：当前 {tuple(host._position)}，"
                              f"原落点 {self.dodge_pull_origin}，新目标 "
                              f"{tuple(round(v, 2) for v in self.step_out_target)}")
                self.dodge_pull_tried.add(tuple(self.step_out_target))
                self.move_start = tuple(host._position)
            else:
                self.step_out_target = host._dungeon_step_target(tuple(host._position), attempt=self.move_attempt)
            host._dungeon_walk(self.step_out_target)
            issued = now + (time.monotonic() - planning_started if planning_started is not None else 0)
            self.move_at = issued
            if pulling:
                self.pull_dispatch_at = issued
            self.move_progress_position = tuple(host._position)
            self.move_progress_at = issued
            return
        if self.stage == "clearing":
            self.clear_point(host, now)

    def clear_point(self, host: Any, now: float, *, snapshot: Any = None,
                    dodge_checked: bool = False) -> None:
        from tools.live_combat import parsed_entities, read_unit_health

        if now - self.point_at > 300:
            raise RuntimeError(f"{self.point['name']} 清理超时，未确认清理完成；没有跳点")
        if snapshot is None:
            started = time.monotonic()
            try:
                snapshot = host._read_farm_snapshot()
            finally:
                elapsed = time.monotonic() - started
                if elapsed >= 0.5:
                    host._log("性能", f"副本附近单位读取耗时 {elapsed:.2f}s")
        if snapshot is None:
            self.empty_at = None
            self.empty_samples = 0
            self.clear_zero_at = None
            self.clear_zero_samples = 0
            self.point_counter_samples = 0
            self.point_counter_at = None
            if self.point_counter_outside:
                self.point_counter_valid = False
            return
        if snapshot.scene_address != self.scene:
            raise RuntimeError("清怪读取期间场景发生变化")
        if (not dodge_checked and (self.boss_fight or self.dodge is not None
                                   or self.nearby_boss(host, snapshot))
                and self.tick_dodge(host, snapshot, now)):
            return
        parsed = parsed_entities(snapshot.entities)
        fields_by_row = {id(row): fields for row, fields in parsed}
        monsters = live_monsters(snapshot, self.point["position"], self.radius, self.bosses,
                                 include_boss=self.boss_fight, parsed=parsed)
        for row in monsters:
            fields = fields_by_row[id(row)]
            unit_id = int(fields["unit_id"])
            self.seen_monsters.add(unit_id)
            self.monster_objects[unit_id] = (int(str(fields["unit_address"]), 0), int(fields["config_id"]))
            if int(fields["config_id"]) in self.bosses:
                self.boss_seen = True
        self.observe_point_counter(host, snapshot)
        # 同时看已识别的怪：走出半径不等于死亡，血量下降/死亡才是战斗反馈。
        tracked_alive = False
        combat_progress = False
        for _row, fields in parsed:
            unit_id = int(fields.get("unit_id") or 0)
            if unit_id not in self.seen_monsters or fields.get("config_type") != 3:
                continue
            if fields.get("is_dead"):
                combat_progress |= unit_id not in self.dead_monsters
                self.dead_monsters.add(unit_id)
                self.combat_confirmed = True
                continue
            if fields.get("is_disposed"):
                # 回收状态本身不代表死亡；对象身份仍一致时可以读残留血量/死亡标记。
                if self.confirm_missing_death(host, unit_id):
                    combat_progress |= unit_id not in self.dead_monsters
                    self.dead_monsters.add(unit_id)
                    self.combat_confirmed = True
                continue
            health = read_unit_health(host._pm, int(str(fields["unit_address"]), 0))
            if health is not None:
                hp = health[0]
                previous = self.last_health.get(unit_id)
                if ((hp <= 0 and unit_id not in self.dead_monsters)
                        or (previous is not None and hp < previous)):
                    combat_progress = True
                    self.combat_confirmed = True
                self.last_health[unit_id] = hp
                if hp <= 0:
                    self.dead_monsters.add(unit_id)
                    continue
            self.dead_monsters.discard(unit_id)
            tracked_alive = True
        present_ids = {int(fields.get("unit_id") or 0) for _row, fields in parsed}
        for unit_id in self.seen_monsters - self.dead_monsters - present_ids:
            if self.confirm_missing_death(host, unit_id):
                combat_progress = True
                self.dead_monsters.add(unit_id)
                self.combat_confirmed = True
        monsters = [row for row in monsters
                    if self.last_health.get(
                        int(fields_by_row[id(row)].get("unit_id") or 0), 1) > 0]
        if monsters or tracked_alive:
            self.point_counter_at = None
            self.point_counter_samples = 0
            self.clear_zero_at = None
            self.clear_zero_samples = 0
            self.empty_at = None
            self.empty_samples = 0
            # “曾经打到过”只用于清点资格；停滞计时必须使用本轮新伤害/死亡。
            if combat_progress or not self.feedback_at:
                self.feedback_at = now
            if combat_progress:
                self.clear_recovery_attempt = 0
            if (not self.boss_fight
                    and now - max(self.feedback_at, self.clear_recovery_at) >= 8.0):
                # 副本追怪也可能反复选中吸附到身后的第一个路点。清掉旧路线，
                # 用已有的短走迁移状态机挪开，再对剩余活怪重规划，不跳过未清点位。
                self.clear_recovery_at = now
                self.clear_recovery_attempt += 1
                host._range_farm_move = None
                host._range_farm_pursuit = None
                host._range_farm_retry = None
                host._range_farm_retry_target = 0
                host._range_farm_next_move = 0.0
                host._auto_farm_last_target = 0
                host._auto_farm_last_unit = 0
                host._auto_farm_attack_at = 0.0
                host._bridge.pause_auto_attack(scene_address=self.scene)
                self.move_start = None
                self.move_at = 0.0
                self.move_attempt = self.clear_recovery_attempt - 1
                self.transition(host, "step_out", now,
                                f"{self.point['name']}：8 秒没有新伤害或击杀，短走脱困后重新追击剩余怪物")
                return
            started = time.monotonic()
            try:
                result = host._tick_auto_farm(patrol=True, allow_move=not self.boss_fight,
                                              dungeon=self, snapshot=snapshot)
            finally:
                elapsed = time.monotonic() - started
                if elapsed >= 0.5:
                    host._log("性能", f"副本目标选择及攻击耗时 {elapsed:.2f}s")
            if isinstance(result, dict) and result.get("attacked") and result.get("target_ok"):
                self.attack_confirmed = True
            if self.boss_fight and now - self.feedback_at >= 30:
                self.hold(host, f"{self.point['name']}：30 秒未确认伤害或死亡，没有跳点", now)
                return
            message = (f"{self.point['name']}：已确认死亡 {len(self.dead_monsters)}/{len(self.seen_monsters)}，"
                       f"范围内 {len(monsters)} 个目标，"
                       + ("已确认伤害/死亡" if self.combat_confirmed else
                          "已发出攻击，等待伤害反馈" if self.attack_confirmed else "正在接近或等待攻击确认"))
            if message != self.status:
                self.publish(host, message)
            return
        if not (self.seen_monsters and self.attack_confirmed and self.combat_confirmed
                and (not self.boss_fight or self.boss_seen)):
            self.empty_at = None
            self.empty_samples = 0
            reason = ("未识别到 BOSS" if self.boss_fight and not self.boss_seen else
                      "未识别到小怪" if not self.seen_monsters else "未确认攻击和伤害反馈")
            if now - self.stage_at >= 30:
                self.hold(host, f"{self.point['name']}：{reason}，没有跳点", now)
            elif reason not in self.status:
                self.publish(host, f"{self.point['name']}：{reason}，等待确认，不跳点")
            return
        unresolved = self.seen_monsters - self.dead_monsters
        if unresolved:
            bosses_only = self.remaining_boss_ids(host, snapshot) if not self.boss_fight else frozenset()
            if (self.confirm_point_counter(host, now)
                    or self.confirm_global_zero(host, now, bosses_only=bosses_only)):
                self.dead_monsters.update(unresolved)
                unresolved.clear()
                self.publish(host, f"{self.point['name']}：游戏面板连续确认击杀数量，确认本点清完")
        if unresolved:
            self.empty_at = None
            self.empty_samples = 0
            message = (f"{self.point['name']}：已确认死亡 {len(self.dead_monsters)}/{len(self.seen_monsters)}，"
                       f"还有 {len(unresolved)} 只未确认死亡，不跳点")
            if message != self.status:
                self.publish(host, message)
            return
        if now - self.stage_at < 3:
            return
        if self.empty_at is None:
            self.empty_at = now
        self.empty_samples += 1
        if now - self.empty_at >= 2.0 and self.empty_samples >= 2:
            host._bridge.pause_auto_attack(scene_address=self.scene)
            if self.index + 1 >= len(self.points):
                self.dodge = None
                self.transition(host, "completed", now, "本轮点位全部清理完成；副本保持开启，等待下一次进本，手动关闭才结束")
            else:
                self.index += 1
                self.transition(host, "teleport", now, f"前一点已清空，前往 {self.point['name']}")

    def observe_point_counter(self, host: Any, snapshot: Any) -> None:
        """首击前记录整本计数，并监视已加载的点外怪，避免将它们的死亡算到本点。"""
        if not self.point_counter_started:
            if not self.seen_monsters:
                return
            self.point_counter_started = True
            if host._pm is None or self.attack_confirmed:
                return
            try:
                if self.runtime_reader is None:
                    from tools.dungeon_runtime import DungeonRuntime
                    self.runtime_reader = DungeonRuntime(host._pm, host._bridge)
                state = self.runtime_reader.read(self.scene, host.current_map_id())
                total, remaining = int(state["total"]), int(state["remaining"])
                ui, info = int(state["ui_address"]), int(state.get("info_address") or 0)
                if (not ui or total <= 0 or not 0 <= remaining <= total
                        or state.get("killed") not in (None, total - remaining)):
                    return
                self.point_counter_baseline = (total, remaining, ui, info)
                self.point_counter_valid = True
            except Exception:
                return
        if not self.point_counter_valid:
            return
        try:
            outside = {}
            for row in snapshot.entities:
                fields = json.loads(row["fields"])
                if fields.get("config_type") != 3:
                    continue
                unit_id = int(fields.get("unit_id") or 0)
                if unit_id in self.seen_monsters:
                    continue
                identity = (int(str(fields["unit_address"]), 0), int(fields["config_id"]))
                if unit_id in self.point_counter_outside and (
                        fields.get("is_dead") or fields.get("is_disposed")
                        or identity != self.point_counter_outside[unit_id]):
                    self.point_counter_valid = False
                    return
                if unit_id and not fields.get("is_dead") and not fields.get("is_disposed"):
                    outside[unit_id] = identity
            if any(unit_id not in outside and unit_id not in self.seen_monsters
                   for unit_id in self.point_counter_outside):
                self.point_counter_valid = False
                return
            self.point_counter_outside = outside
        except (KeyError, TypeError, ValueError):
            self.point_counter_valid = False

    def confirm_point_counter(self, host: Any, now: float) -> bool:
        """仅在本点首击前有基线时，用连续稳定的整本击杀增量辅助确认。"""
        if not self.point_counter_valid or self.point_counter_baseline is None:
            return False
        if now < self.point_counter_check_at:
            return False
        self.point_counter_check_at = now + 1
        try:
            state = self.runtime_reader.read(self.scene, host.current_map_id())
            total, baseline, ui, info = self.point_counter_baseline
            remaining = int(state["remaining"])
            if (int(state["total"]) != total or int(state["ui_address"]) != ui
                    or int(state.get("info_address") or 0) != info
                    or not 0 <= remaining <= baseline
                    or state.get("killed") not in (None, total - remaining)
                    or baseline - remaining != len(self.seen_monsters)):
                raise ValueError("point counter mismatch")
            if self.point_counter_at is None:
                self.point_counter_at = now
            self.point_counter_samples += 1
            return self.point_counter_samples >= 3 and now - self.point_counter_at >= 2
        except Exception:
            self.point_counter_at = None
            self.point_counter_samples = 0
            return False

    def remaining_boss_ids(self, host: Any, snapshot: Any) -> frozenset[int]:
        """只在完整单位快照中确认仅有存活 BOSS 时，提供计数交叉验证。"""
        from tools.live_combat import read_unit_health
        bosses: set[int] = set()
        try:
            for row in snapshot.entities:
                fields = json.loads(row["fields"])
                if fields.get("config_type") != 3 or fields.get("is_dead") or fields.get("is_disposed"):
                    continue
                health = read_unit_health(host._pm, int(str(fields["unit_address"]), 0))
                if health is None:
                    return frozenset()
                if health[0] <= 0:
                    continue
                unit_id = int(fields["unit_id"])
                if not unit_id or int(fields["config_id"]) not in self.bosses or unit_id in bosses:
                    return frozenset()
                bosses.add(unit_id)
        except (KeyError, TypeError, ValueError):
            return frozenset()
        return frozenset(bosses)

    def confirm_global_zero(self, host: Any, now: float, *, bosses_only: frozenset[int] = frozenset()) -> bool:
        """连续核对整本剩余数；允许余数与已识别存活 BOSS 一致。"""
        if now < self.clear_zero_check_at or host._pm is None:
            return False
        self.clear_zero_check_at = now + 1
        try:
            if self.runtime_reader is None:
                from tools.dungeon_runtime import DungeonRuntime
                self.runtime_reader = DungeonRuntime(host._pm, host._bridge)
            state = self.runtime_reader.read(self.scene, host.current_map_id())
            total, ui = state["total"], state["ui_address"]
            remaining = state["remaining"]
            if (total <= 0 or remaining != len(bosses_only)
                    or state.get("killed") not in (None, total - remaining)):
                raise ValueError("remaining monsters")
            if (self.clear_zero_ui != ui or self.clear_zero_total != total
                    or self.clear_remaining_bosses != bosses_only):
                self.clear_zero_at = None
                self.clear_zero_samples = 0
            self.clear_zero_ui, self.clear_zero_total = ui, total
            self.clear_remaining_bosses = bosses_only
            if self.clear_zero_at is None:
                self.clear_zero_at = now
            self.clear_zero_samples += 1
            return self.clear_zero_samples >= 3 and now - self.clear_zero_at >= 2
        except Exception:
            self.clear_zero_at = None
            self.clear_zero_samples = 0
            return False

    def confirm_missing_death(self, host: Any, unit_id: int) -> bool:
        """单位移出列表后只回读原对象；回收、换场景或读取失败均不推断死亡。"""
        from tools.mail_object_reader import _read, _read_i32, _read_i64, _read_ptr
        from tools.live_combat import read_unit_health

        address, config_id = self.monster_objects[unit_id]
        layout = host._task_layout
        if layout is None or _read_ptr(host._pm, address) != layout.unit_class:
            return False
        if (_read_i64(host._pm, address + 16) != unit_id
                or _read_ptr(host._pm, address + 56) != self.scene
                or _read_i32(host._pm, address + 188) != config_id):
            return False
        if _read(host._pm, address + 127, 1) == b"\x01":
            return True
        health = read_unit_health(host._pm, address)
        return health is not None and health[0] <= 0

    def door_move(self, host: Any, target: tuple[float, float, float], now: float) -> dict:
        """下发一次进门走位；管理器不在移动态时先拨回再发。

        ``HeroMoveControlManager.MoveState`` 不是 1 时 ``StartMoveByPoint``
        实测完全不生效（和躲技能同一机制）：客户端会一直「已规划路点」，
        角色却原地不动。响应 ``active=0`` 说明没起步，短间隔强制移动态重发一次。
        """
        from tools.live_pathing import resolve_move_manager

        manager = resolve_move_manager(host._pm, host._bridge, host._scene_address)
        data: dict = {}
        forced = False
        for attempt in range(2):
            forced = self._force_door_move_state(host._pm, manager) or forced
            response = host._bridge.hero_start_move_by_point(
                manager_address=manager, target=target, timeout=8.0)
            if not isinstance(response, str):
                data = {}
                break
            try:
                data = json.loads(response)
            except (TypeError, ValueError):
                data = {}
                break
            if int(data.get("active") or 0) != 0 or attempt:
                break
            # 起步被拒：留一点时间让动作状态机响应，再强制一次。
            time.sleep(0.06)
        if data and int(data.get("active") or 0) == 0 and now - self.door_move_reject_at >= 2:
            self.door_move_reject_at = now
            self.publish(host, "自动进门：走位未起步，已强制移动态重发走位" if forced
                         else "自动进门：走位未起步，已重发走位")
        return data

    @staticmethod
    def _force_door_move_state(pm: Any, manager: int) -> bool:
        """把移动管理器拨回移动态（MoveState=1 + IsActiveState=1）。"""
        from tools.mail_object_reader import _read
        from tools.skill_dodge import MOVE_ACTIVE_OFFSET, MOVE_STATE_OFFSET

        if pm is None or not manager:
            return False
        try:
            raw = _read(pm, manager + MOVE_STATE_OFFSET, 4)
            if not raw or len(raw) != 4:
                return False
            state = int.from_bytes(raw, "little", signed=False)
            if state == 1:
                return False
            pm.write(manager + MOVE_STATE_OFFSET, (1).to_bytes(4, "little"),
                     reason="dungeon door: resume move state")
            pm.write(manager + MOVE_ACTIVE_OFFSET, b"\x01",
                     reason="dungeon door: keep move active")
            return True
        except Exception:  # noqa: BLE001
            return False

    def door_walk(self, host: Any, door_pos: Any, now: float) -> None:
        """规划到门的交互范围内，沿已验证的 A* 路点前进。"""
        from tools.live_pathing import find_path, pick_escape_point, reset_scene_cache
        from tools.mail_object_reader import _read_ptr

        sx, sy, sz = map(float, host._position)
        current = (sx, sz)
        goal = (float(door_pos[0]), float(door_pos[2]))
        if not all(math.isfinite(v) for v in (*current, *goal)):
            raise RuntimeError("传送门或角色坐标无效，等待重新读取")
        if self.door_progress_position is None or math.dist(current, self.door_progress_position) >= 0.3:
            self.door_progress_position, self.door_progress_at = current, now
            self.door_escape = None
        elif self.door_path and now - self.door_progress_at >= 3:
            self.door_stall_count += 1
            self.door_path.clear()
            self.door_path_index = 0
            self.door_waypoint_issued = -1
            self.door_progress_position, self.door_progress_at = current, now
            # 顶在障碍上走不动：先用 A* 校验过的脱困点离开碰撞体，走完
            # 这一段再重新规划回门；找不到脱困点才换门周围另一个交互点，
            # 从障碍物另一侧重新绕进去。
            hero = _read_ptr(host._pm, host._scene_address + 104)
            self.door_escape = pick_escape_point(
                host._pm, host._bridge, host._scene_address, hero, current, goal,
                self.door_stall_count)
            if self.door_escape is None:
                self.door_plan_attempt = (self.door_stall_count - 1) % 8 + 1
                self.publish(host, "自动进门：移动没有进展，换一侧重新规划绕障路径")
            else:
                self.publish(host, "自动进门：移动没有进展，先朝脱困点挪出障碍再重新规划")
        if not self.door_path:
            # 门中心可能处于障碍格；依次尝试中心和交互范围内的周边点。
            angle = math.atan2(sz - goal[1], sx - goal[0])
            attempt = self.door_plan_attempt
            if attempt == 0:
                endpoint = goal
            else:
                theta = angle + (attempt - 1) * math.tau / 8
                endpoint = (goal[0] + 1.2 * math.cos(theta), goal[1] + 1.2 * math.sin(theta))
            if self.door_escape is not None:
                # 上一轮卡住时选好的脱困点：先离开顶住的碰撞体，走完
                # 这一段再重新规划回门（脱困点已由 A* 校验直线可达）。
                endpoint = self.door_escape
                self.door_escape = None
                escape_segment = True
            else:
                escape_segment = False
            hero = _read_ptr(host._pm, host._scene_address + 104)
            data = find_path(host._pm, host._bridge, host._scene_address, hero, current, endpoint)
            points = []
            for point in data.get("points") or []:
                if isinstance(point, (list, tuple)) and len(point) >= 2:
                    x, z = float(point[0]), float(point[1])
                    if not math.isfinite(x) or not math.isfinite(z):
                        points = []
                        break
                    points.append((x, z))
            if points and math.dist(points[-1], current) < math.dist(points[0], current):
                points.reverse()
            if (not points or math.dist(points[0], current) > 3
                    or (math.dist(points[-1], endpoint) > 1.0
                        and math.dist(points[-1], goal) > 1.9)):
                self.door_plan_attempt += 1
                if self.door_plan_attempt >= 9:
                    self.door_plan_attempt = 0
                    reset_scene_cache(host._pm, host._scene_address)
                    raise RuntimeError("传送门附近没有可达路径，等待重试；不会直线穿过障碍")
                return
            self.door_path = points
            self.door_path_index = 0
            self.door_waypoint_issued = -1
            self.door_plan_attempt = 0
            self.door_path_escape = escape_segment
            self.door_progress_position, self.door_progress_at = current, now
            self.publish(host, f"自动进门：已规划 {len(points)} 个路点，绕障靠近传送门")
        # 角色可能已走过若干路点：先把索引推到路径上离角色最近的位置，
        # 再向前找一次下发更远的点（骑马时约 10m），避免每 0.7m 停一下。
        probe_end = min(len(self.door_path), self.door_path_index + 30)
        nearest = self.door_path_index
        nearest_dist = math.dist(current, self.door_path[nearest])
        for k in range(self.door_path_index, probe_end):
            dist = math.dist(current, self.door_path[k])
            if dist < nearest_dist - 0.05:
                nearest, nearest_dist = k, dist
        self.door_path_index = nearest
        while self.door_path_index < len(self.door_path) and math.dist(current, self.door_path[self.door_path_index]) <= 0.7:
            self.door_path_index += 1
        if self.door_path_index >= len(self.door_path):
            self.door_path.clear()
            self.door_path_escape = False
            self.door_path_index = 0
            return
        # 已下发的路点还没走到（2m 内）：不要重复下发，重复会打断移动插值。
        # 超过 1 秒无进展时仍继续往下走，保留下面的卡住重发机制。
        if (self.door_waypoint_issued == self.door_path_index
                and math.dist(current, self.door_path[self.door_path_index]) > 2.0
                and now - self.door_progress_at < 1.0):
            return
        # 沿路径向前看一段：只接受没有明显拐弯的点，拐角仍交给下一轮
        # 重新规划（保证绕障轨迹不被切掉）。
        speed = float(getattr(host, "_speed", 0) or 0)
        reach = 6.0 if speed < 6 else min(12.0, speed * 0.9)
        chosen = self.door_path_index
        travel = 0.0
        previous = current
        heading: tuple[float, float] | None = None
        for k in range(self.door_path_index, len(self.door_path)):
            px, pz = self.door_path[k]
            segment = (px - previous[0], pz - previous[1])
            segment_len = math.hypot(*segment)
            if segment_len > 0.05 and heading is not None:
                cosine = (heading[0] * segment[0] + heading[1] * segment[1]) / (
                    math.hypot(*heading) * segment_len)
                if cosine < 0.87:
                    break
            travel += segment_len
            chosen = k
            if travel >= reach:
                break
            if segment_len > 0.05:
                heading = segment
            previous = (px, pz)
        self.door_path_index = chosen
        waypoint = self.door_path[self.door_path_index]
        self.door_move(host, (waypoint[0], sy, waypoint[1]), now)
        self.door_waypoint_issued = self.door_path_index
        self.move_at = now

    def entry_map_still_valid(self, host: Any) -> bool:
        """每次独立读取地图组件，不能把缓存地图值重复当作三次确认。"""
        if host._pm is None or not self.door_scene or host._scene_address != self.door_scene:
            return False
        try:
            context = host._read_map_component_cheap(host._pm, self.door_scene)
            return bool(context and int(context.get("map_id") or 0) == self.entry_origin_map
                        and host._scene_address == self.door_scene and host._ready_for_hold())
        except Exception:
            return False

    def gate_search_route(self, host: Any) -> list[tuple[float, float]]:
        """地图找门的搜索路线：固定门和已学习刷新点优先，再按碰撞网格扫图。

        目标入口若有客户端固定坐标直接采用；随机入口则按运行时见过的
        候选刷新点优先搜索。其余区域用碰撞网格兜底。
        """
        fixed: list[tuple[float, float]] = []
        targets: list[tuple[float, float]] = []
        self.gate_search_areas.clear()
        self.gate_search_known.clear()
        # 有碰撞缓存时只走本图范围内的点：换地图后沿用的旧记录可能落在
        # 场地外，走过去必然失败，还会让角色反复抖动。
        grid = None
        resource = str(getattr(host, "_map_resource_name", "") or "")
        if resource:
            try:
                from tools.map_walkable import load_collision
                grid = load_collision(resource)
            except (OSError, KeyError, ValueError):
                grid = None
        inside_bounds = None
        if grid is not None:
            x0, z0 = float(grid["origin_x"]), float(grid["origin_z"])
            span_x, span_z = float(grid["width"]) * float(grid["cell"]), float(grid["height"]) * float(grid["cell"])
            inside_bounds = (x0, x0 + span_x, z0, z0 + span_z)

        def add(x: float, z: float, *, known: bool = False) -> None:
            if not (math.isfinite(x) and math.isfinite(z)):
                return
            if inside_bounds is not None:
                x_min, x_max, z_min, z_max = inside_bounds
                if not (x_min <= x <= x_max and z_min <= z <= z_max):
                    return
            (fixed if known else targets).append((x, z))
            if known:
                self.gate_search_known.add((x, z))
                self.gate_search_areas.setdefault((x, z), ((x, z),))

        map_id = int(host.current_map_id() or 0)
        gate_configs = {str(config_id) for config_id, dests in (self.gates or {}).items()
                        if self.map_ids & dests}
        if map_id and gate_configs:
            try:
                known = load_gate_positions().get(str(map_id), {})
            except (OSError, ValueError, TypeError):
                known = {}
            for destination_key, config_rows in known.items():
                if destination_key != "*" and destination_key not in {str(v) for v in self.map_ids}:
                    continue
                for config_key, positions in config_rows.items():
                    if config_key not in gate_configs:
                        continue
                    if (destination_key == "*"
                            and len((self.gates or {}).get(int(config_key), set())) != 1):
                        continue
                    for pos in positions:
                        add(float(pos[0]), float(pos[2]), known=True)
            # 客户端明确配置 StartPoint 的固定门直接加入优先路线，无需等运行时学习。
            for (origin, config_id), rows in transfer_gate_points().items():
                if origin != map_id or str(config_id) not in gate_configs:
                    continue
                for row in rows:
                    if int(row["destination"]) in self.map_ids:
                        x, _y, z = row["position"]
                        add(float(x), float(z), known=True)
        try:
            bounds = host._current_map_bounds()
        except Exception:  # noqa: BLE001 — 读不到范围就不生成扫描点
            bounds = None
        if bounds is not None:
            x_min, x_max, z_min, z_max = (float(value) for value in bounds)
            step = GATE_SEARCH_STEP
            rows = max(1, int(math.ceil((z_max - z_min) / step)) + 1)
            cols = max(1, int(math.ceil((x_max - x_min) / step)) + 1)
            walkable = None
            if grid is not None:
                from tools.map_walkable import is_walkable
                walkable = is_walkable
            for row in range(rows):
                z = min(z_min + row * step, z_max)
                line = [min(x_min + col * step, x_max) for col in range(cols)]
                if row % 2:
                    line.reverse()
                for x in line:
                    if walkable is not None and not walkable(grid, x, z):
                        # 扫描点落在墙里时走过去必然失败，直接跳过。
                        continue
                    add(x, z)
                    # 扫图点代表一片网格；只有整片已进入前视范围才算搜过。
                    # 已知门刷新点只查点本身，不能用相同规则漏扫网格四角。
                    self.gate_search_areas[(x, z)] = tuple(
                        (max(x_min, min(x_max, x + dx)), max(z_min, min(z_max, z + dz)))
                        for dx in (-step / 2, step / 2) for dz in (-step / 2, step / 2))
        position = host._position
        if position is None:
            return (fixed + targets)[:GATE_SEARCH_MAX_ROUTE]
        # 有记录的固定点按离角色由近到远走；剩余扫描点从最后一个固定点
        # （没有固定点时从角色位置）出发按最近邻排序，避免折返跑。
        ordered: list[tuple[float, float]] = []
        current = (float(position[0]), float(position[2]))
        remaining_fixed = list(dict.fromkeys(fixed))
        while remaining_fixed:
            nearest = min(range(len(remaining_fixed)),
                          key=lambda index: math.hypot(
                              remaining_fixed[index][0] - current[0],
                              remaining_fixed[index][1] - current[1]))
            point = remaining_fixed.pop(nearest)
            ordered.append(point)
            current = point
        remaining = list(dict.fromkeys(point for point in targets if point not in self.gate_search_known))
        while remaining and len(ordered) < GATE_SEARCH_MAX_ROUTE:
            nearest = min(range(len(remaining)),
                          key=lambda index: math.hypot(remaining[index][0] - current[0],
                                                       remaining[index][1] - current[1]))
            point = remaining.pop(nearest)
            ordered.append(point)
            current = point
        return ordered

    def note_gate_positions(self, host: Any, candidates: list[tuple[float, dict]]) -> None:
        """兼容直接进门调用；正式会话还会从共用快照采集同图的其他门。"""
        map_id = int(host.current_map_id() or 0)
        try:
            remember_gate_positions(map_id, ({"config_type": 7, **fields}
                                             for _distance, fields in candidates),
                                    self.gates or {}, map_ids=self.map_ids)
        except (OSError, ValueError, TypeError):
            pass

    def gate_journey_walk(self, host: Any, goal: tuple[float, float], now: float,
                          *, stop_distance: float) -> dict[str, Any]:
        """按 A* 分段走向目标：地图找门和远距离进门共用正常寻路（按需骑马）。

        一次 A* 规划 60m 前瞻，并把后续路点放进队列逐 tick 连续下发；
        队列走空才重新规划。骑马赶路时不会每 1~6 米停下来重算一次。
        """
        from tools.live_pathing import move_command_accepted, pick_escape_point, step_move_toward
        from tools.mail_object_reader import _read_ptr

        player = host._position
        if player is None:
            return {"moved": False, "reason": "no-position"}
        distance = math.hypot(float(player[0]) - goal[0], float(player[2]) - goal[1])
        if distance <= stop_distance:
            self._clear_gate_queue()
            return {"moved": True, "reason": "already-there"}
        scene = int(host._scene_address)
        if (self.gate_queue_scene != scene or self.gate_queue_goal is None
                or math.dist(goal, self.gate_queue_goal) > 3.0):
            # 搜索点换了：旧队列的后续路点不再适用。
            self._clear_gate_queue()
        if now - self.gate_search_move_at < GATE_SEARCH_MOVE_INTERVAL:
            return {"moved": True, "reason": "moving"}
        try:
            hero = _read_ptr(host._pm, scene + 104)
        except Exception:  # noqa: BLE001 — 角色读取失败等下一 tick 重试
            return {"moved": True, "reason": "waiting"}
        if hero:
            waiting = host._farm_mount_for_journey(
                scene, hero, ("dungeon-gate", scene, round(goal[0], 1), round(goal[1], 1)),
                distance, float(getattr(host, "_farm_remote_attack_range", 8.0)), now,
                attack_limited=False)
            if waiting:
                # 上马确认期内先别起步：边走边按 E 会导致坐骑一直不生效。
                self.gate_search_move_at = now
                self.gate_queue_progress_at = now
                self.gate_search_progress_at = now
                return {"moved": True, "reason": "mounting"}
        current = (float(player[0]), float(player[2]))
        if (self.gate_queue_progress is None
                or math.dist(current, self.gate_queue_progress) >= 0.4):
            self.gate_queue_progress = current
            self.gate_queue_progress_at = now
            # 脱困后退再撞回原处也有位移，不能因此清掉失败次数。
            # 真正离开受阻位置后，才允许重新累计下一段的受阻。
            if (self.gate_recovery_origin is None
                    or math.dist(current, self.gate_recovery_origin) >= 6.0):
                self.gate_queue_stalls = 0
                self.gate_recovery_origin = None
                self.gate_recovery_tried.clear()
        escape_to = None
        if self.gate_queue_issued is not None:
            issued = self.gate_queue_issued
            arrival = self.gate_queue_arrival
            if math.dist(current, (issued[0], issued[2])) > arrival:
                self.gate_search_move_at = now
                if now - self.gate_queue_progress_at < 2.0:
                    return {"moved": True, "reason": "moving"}
                # 缓存路点受阻不能一直等到搜索点超时才跳过，先尝试绕障脱困。
                stalls = self.gate_queue_stalls + 1
                self.gate_recovery_tried.append((issued[0], issued[2]))
                self._clear_gate_queue(keep_recovery=True)
                self.gate_queue_stalls = stalls
                if self.gate_recovery_origin is None:
                    self.gate_recovery_origin = current
                self.gate_queue_progress = current
                self.gate_queue_progress_at = now
                if stalls >= 3:
                    return {"moved": False, "reason": "stalled"}
                try:
                    facing = float(host._pm.read_float(hero + 100)) if hero else None
                except Exception:  # noqa: BLE001 — 朝向读取失败仍可按路线选脱困点
                    facing = None
                escape_to = pick_escape_point(host._pm, host._bridge, scene, hero,
                                              current, goal, stalls, facing=facing,
                                              avoid=tuple(self.gate_recovery_tried))
                if escape_to is not None:
                    self.gate_recovery_tried.append(escape_to)
                self.publish(host, f"地图找门：路点受阻，重新绕障（角色 {current[0]:.1f},{current[1]:.1f}；"
                                   f"目标 {goal[0]:.1f},{goal[1]:.1f}；第 {stalls}/3 次）")
        if self.gate_queue:
            # 转角不可按直线提前量跳过；即使距离很近也先把弯走完。
            while self.gate_queue:
                point = self.gate_queue[0]
                corner = bool(self.gate_queue_corners[0]) if self.gate_queue_corners else False
                if math.dist(current, (point[0], point[2])) > (0.15 if corner else 2.0):
                    break
                self.gate_queue.pop(0)
                if self.gate_queue_corners:
                    self.gate_queue_corners.pop(0)
            if self.gate_queue:
                waypoint = self.gate_queue[0]
                response = self.door_move(host, waypoint, now)
                self.gate_search_move_at = now
                if not move_command_accepted(response):
                    return {"moved": False, "reason": "move-inactive"}
                self.gate_queue.pop(0)
                self.gate_queue_issued_corner = (self.gate_queue_corners.pop(0)
                                                 if self.gate_queue_corners else False)
                self.gate_queue_issued = waypoint
                self.gate_queue_issued_at = now
                self.gate_queue_arrival = self._gate_arrival(current, waypoint, speed=getattr(host, "_speed", None))
                self._note_gate_move(host, "cached", goal, waypoint)
                return {"moved": True, "reason": "queue", "waypoint": waypoint}
        self.gate_search_move_at = now
        result = step_move_toward(
            host._pm, host._bridge, scene, hero, tuple(player), goal,
            stop_distance=max(1.0, stop_distance), unstick=1.5, continuous=True,
            preserve_turns=True, cache_turns=True, route_to_goal=True, escape_to=escape_to,
            reached_waypoint=((self.gate_queue_issued[0], self.gate_queue_issued[2])
                              if self.gate_queue_issued is not None else None),
            move_speed=getattr(host, "_speed", None),
            max_chunk=GATE_SEARCH_CHUNK) or {}
        if result.get("reason") == "move-inactive" and result.get("waypoint"):
            # 首段也沿用进门的移动态恢复；active=0 不能当作已开始移动。
            response = self.door_move(host, result["waypoint"], now)
            if move_command_accepted(response):
                result = {**result, "moved": True, "reason": "move-resumed"}
        if result.get("moved"):
            self.gate_queue = [
                (float(point[0]), float(point[1]), float(point[2]))
                for point in (result.get("remaining_waypoints") or [])
                if isinstance(point, (list, tuple)) and len(point) >= 3
            ]
            self.gate_queue_corners = list(result.get("remaining_corners") or
                                           [False] * len(self.gate_queue))
            self.gate_queue_goal = goal
            self.gate_queue_scene = scene
            waypoint = result.get("waypoint")
            self.gate_queue_issued = tuple(waypoint) if waypoint is not None else None
            self.gate_queue_issued_corner = bool(result.get("waypoint_is_corner"))
            self.gate_queue_issued_at = now
            if waypoint is not None:
                self.gate_queue_arrival = self._gate_arrival(
                    current, waypoint, speed=getattr(host, "_speed", None), escape=escape_to is not None)
            self._note_gate_move(host, "escape" if escape_to else "planned", goal, waypoint)
        return result

    def _gate_arrival(self, current: tuple[float, float], waypoint: Any,
                      *, speed: float | None = None, escape: bool = False) -> float:
        # 短路点不能刚下发就落在“到达半径”内；尤其 1.5m 直线脱困
        # 和 2.5m 后退必须实际走完，不能移动半米就折返重规划。
        issued = (float(waypoint[0]), float(waypoint[2]))
        radius = 0.45 if escape else 0.75 if self.gate_queue_issued_corner else 2.0
        if not escape and not self.gate_queue_issued_corner and self.gate_queue:
            from tools.live_pathing import straight_handoff_distance
            radius = straight_handoff_distance(current, issued, self.gate_queue[0],
                                               arrival=radius, speed=speed)
        length = math.dist(current, issued)
        return min(radius, max(0.3, length * 0.5))

    def _note_gate_move(self, host: Any, source: str, goal: Any, waypoint: Any) -> None:
        note = getattr(host, "_combat_event", None)
        if callable(note):
            note("dungeon_gate_path", source=source, goal=goal, target=waypoint,
                 corner=self.gate_queue_issued_corner, remaining=len(self.gate_queue),
                 arrival=self.gate_queue_arrival, stalls=self.gate_queue_stalls,
                 search_index=self.gate_search_index)

    def _clear_gate_queue(self, *, keep_recovery: bool = False) -> None:
        """清空全图赶路路点队列（换搜索点/换图/到达后调用）。"""
        self.gate_queue.clear()
        self.gate_queue_corners.clear()
        self.gate_queue_goal = None
        self.gate_queue_scene = 0
        self.gate_queue_issued = None
        self.gate_queue_issued_corner = False
        self.gate_queue_issued_at = 0.0
        self.gate_queue_progress = None
        self.gate_queue_progress_at = 0.0
        self.gate_queue_arrival = 2.0
        if not keep_recovery:
            self.gate_queue_stalls = 0
            self.gate_recovery_origin = None
            self.gate_recovery_tried.clear()

    def _complete_gate_search_points(self, points: set[tuple[float, float]],
                                     current: tuple[float, float]) -> bool:
        """批量收起已搜过的点；只有当前目标结束时才换路线。"""
        index = self.gate_search_index
        pending = self.gate_search_targets[index:]
        completed = [point for point in pending if point in points]
        if not completed:
            return False
        remaining = [point for point in pending if point not in points]
        changed = pending[0] in points
        if changed and remaining:
            # 角色已在途中，原先从起点排的顺序不再合适。已知门点仍优先，
            # 从当前位置选最近的未搜点，之后保持该目标直到确认或到达。
            target = min(remaining, key=lambda point: (
                point not in self.gate_search_known, math.dist(current, point)))
            remaining.remove(target)
            remaining.insert(0, target)
        self.gate_search_targets[index:] = completed + remaining
        self.gate_search_index += len(completed)
        for point in completed:
            self.gate_observations.pop(point, None)
        if changed:
            self.gate_search_progress = None
            self.gate_search_move_at = 0.0
            self._clear_gate_queue()
        return changed

    def search_gate(self, host: Any, now: float, *, snapshot: Any = None) -> None:
        """行进中持续复查搜索区域，发现门即交给进门逻辑接管。"""
        scene = int(host._scene_address)
        map_id = int(host.current_map_id() or 0)
        name = self.profile["name"]
        if (self.gate_search_scene != scene
                or self.gate_search_map not in (0, map_id)):
            self.gate_observations.clear()
            self.gate_search_scene = scene
            self.gate_search_targets = self.gate_search_route(host)
            self.gate_search_index = 0
            self.gate_search_move_at = 0.0
            self.gate_search_progress = None
            self.gate_search_progress_at = 0.0
            self.gate_search_exhausted_at = 0.0
            self._clear_gate_queue()
            self.publish(host, f"地图找门：附近没有通往 {name} 的传送门，"
                               f"开始寻找（共 {len(self.gate_search_targets)} 个搜索点，"
                               f"已知入口点优先）")
        self.gate_search_map = map_id
        if not self.gate_search_targets:
            raise RuntimeError(f"当前地图没有可用于找门的搜索点，找不到通往 {name} 的传送门")
        if self.gate_search_index >= len(self.gate_search_targets):
            if not self.gate_search_exhausted_at:
                self.gate_search_exhausted_at = now
            elif now - self.gate_search_exhausted_at >= GATE_SEARCH_RESCAN_SECONDS:
                # 门可能刚随场景加载出来：清空进度重铺路线再走一轮，避免永久站住。
                self.gate_search_exhausted_at = 0.0
                self.gate_search_scene = 0
                self.gate_search_index = 0
                self.gate_search_move_at = 0.0
                self.gate_search_progress = None
                self.publish(host, f"地图找门：已走完一轮，重新扫描 {name} 的传送门")
                return
            remaining = max(0.0, GATE_SEARCH_RESCAN_SECONDS
                            - (now - self.gate_search_exhausted_at))
            raise RuntimeError(f"已走遍当前地图，没有找到通往 {name} 的传送门"
                               f"（约 {remaining:.0f} 秒后重新扫描）")
        position = host._position
        if position is None:
            return
        current = (float(position[0]), float(position[2]))
        target = self.gate_search_targets[self.gate_search_index]
        # 每个候选点独立累计连续快照。一次剔除途中已覆盖的所有空点，
        # 避免每秒切换一个近处空点，反复清队列、退回同一个导航锚点。
        completed = set()
        for point in self.gate_search_targets[self.gate_search_index:]:
            probe = self.gate_observations.setdefault(point, SceneSearch())
            if probe.missing((map_id, point), self.gate_search_areas.get(point, (point,)),
                             current, snapshot, now):
                completed.add(point)
        # 客户端在终点附近会自行停步，留出读回误差，避免只差几厘米
        # 就不断规划厘米级路段，再被误判为卡住。
        if math.dist(current, target) <= GATE_SEARCH_ARRIVED + 0.3:
            completed.add(target)
        if completed:
            issued = self.gate_queue_issued
            self._complete_gate_search_points(completed, current)
            self.publish(host, f"地图找门：已确认 {self.gate_search_index}/"
                               f"{len(self.gate_search_targets)} 个搜索点，继续寻找")
            if self.gate_search_index >= len(self.gate_search_targets):
                self.gate_search_exhausted_at = now
                if issued is not None:
                    # 本轮已无待搜区域，停止客户端仍在执行的旧移动。
                    self.door_move(host, tuple(position), now)
                return
            target = self.gate_search_targets[self.gate_search_index]
            # 同一 tick 接着走新目标，不留一个调度周期继续执行旧方向。
        if (self.gate_search_progress is None
                or math.dist(current, self.gate_search_progress) >= 0.4):
            self.gate_search_progress = current
            self.gate_search_progress_at = now
        elif now - self.gate_search_progress_at >= GATE_SEARCH_STALL_SECONDS:
            self._complete_gate_search_points({target}, current)
            self.publish(host, f"地图找门：搜索点 {self.gate_search_index} 走不过去，换下一个搜索点")
            return
        result = self.gate_journey_walk(host, target, now,
                                        stop_distance=GATE_SEARCH_ARRIVED)
        if not result.get("moved") and result.get("reason") != "move-inactive":
            self._complete_gate_search_points({target}, current)
            self.publish(host, f"地图找门：搜索点 {self.gate_search_index} 没有可达路径，换下一个搜索点")

    def enter_door(self, host: Any, now: float) -> None:
        count = read_ticket_count(host, self.profile, self.ticket_ids)
        if count is not None and count <= 0:
            # 用识别出的门票名（如「梧竹令」）告诉用户缺什么，别只说「门票」。
            label = ("、".join(ticket_items(self.profile).values())
                     or "、".join(self.profile.get("ticket_names")
                                  or (f"{self.profile['name']}门票",)))
            self.finish(host, f"{self.profile['name']}：背包没有{label}，自动副本已停止")
            return
        if self.gates is None:
            from memory.xyjz_bridge import CAP_DUNGEON_DOOR
            host._bridge._require_capability(CAP_DUNGEON_DOOR, "副本自动进门（请更新 bridge 后重启游戏）")
            self.gates = transfer_units()
        snapshot = host._read_farm_snapshot()
        if snapshot is None:
            return
        if snapshot.scene_address != host._scene_address:
            raise RuntimeError("入口场景已变化，请重新开启")
        if self.door_scene and self.door_scene != snapshot.scene_address:
            self.reset_door(now)
        if self.door is None:
            candidates = []
            self.gate_route_retry = {key: until for key, until in self.gate_route_retry.items()
                                     if key[0] == snapshot.scene_address and now < until}
            for row in snapshot.entities:
                fields = json.loads(row["fields"])
                if fields.get("config_type") != 7 or fields.get("is_dead") or fields.get("is_disposed"):
                    continue
                config_id = int(fields.get("config_id") or 0)
                destinations = self.gates.get(config_id, set())
                pos = fields.get("position")
                if not isinstance(pos, (list, tuple)) or len(pos) != 3:
                    continue
                # 血色巢穴等同一副本的多个场景共用门型，所有目的地均属
                # 所选副本时无需分出具体场景；混有其他地图时才按位置消歧。
                if not destinations <= self.map_ids:
                    destinations = resolve_gate_destinations(
                        int(host.current_map_id() or 0), config_id, pos, destinations)
                if not (self.map_ids & destinations):
                    continue
                distance = math.hypot(pos[0] - host._position[0], pos[2] - host._position[2])
                # 勾选地图找门后不再限制 60 米：整张地图已加载的门都算候选。
                retry_key = (snapshot.scene_address, *self.door_key(fields))
                if ((distance <= GATE_NEARBY_DISTANCE or self.mapwide_gate)
                        and retry_key not in self.gate_route_retry):
                    candidates.append((distance, fields))
            if not candidates:
                if self.mapwide_gate:
                    self.search_gate(host, now, snapshot=snapshot)
                    return
                raise RuntimeError(f"附近 {GATE_NEARBY_DISTANCE:g} 米内没有通往 "
                                   f"{self.profile['name']} 的传送门，请靠近正确入口")
            # 每次实际发现都可学习随机刷新候选点；去重后只在新增时写盘。
            self.note_gate_positions(host, candidates)
            self.door = min(candidates, key=lambda item: (self.door_key(item[1]) == self.last_failed_door, item[0]))[1]
            self.door_scene = snapshot.scene_address
            self.door_missing_since = None
            # 保留本轮搜索进度；已确认的门短暂缺项时先按最后真实位置
            # 继续接近，超过宽限才清门换下一个候选。真正进本再退本时
            # 由场景切换逻辑重置整轮搜索。
            self.gate_observations.clear()
            self._clear_gate_queue()
            self.publish(host, f"自动进门：靠近最近传送门 {self.door.get('config_name', '')}")
        door = next((fields for row in snapshot.entities if
                     self.door_key(fields := json.loads(row["fields"])) == self.door_key(self.door)), None)
        door_live = door is not None and not door.get("is_dead") and not door.get("is_disposed")
        if not door_live:
            # 客户端按角色位置裁剪场景单位，绕障或短暂切页时，已确认的门
            # 会有一两帧不在快照中。立即 reset_door 会清掉当前路线和整轮
            # 找门搜索进度，导致找到门后再回头重扫。先按最后真实位置继续
            # 赶路，但不可见的门绝不发起对话或进入点击。
            if self.door_missing_since is None:
                self.door_missing_since = now
                # 门离开快照后，之前的对话界面不再可信；恢复为可交互后
                # 重新发起一次对话，不能拿旧提示直接点“进入”。
                self.door_opened = False
                self.publish(
                    host,
                    f"自动进门：入口暂不可见，保留当前路线等待快照恢复（最多 {DOOR_SNAPSHOT_GRACE:g} 秒）",
                )
            if now - self.door_missing_since > DOOR_SNAPSHOT_GRACE:
                self.reset_door(now, skip=True)
                self.publish(host, "自动进门：入口持续消失，重新扫描可用传送门")
                return
            door = self.door
        elif self.door_missing_since is not None:
            self.door_missing_since = None
            self.publish(host, "自动进门：入口重新可见，继续当前路线")
        pos = door["position"]
        if (self.door_path and not self.door_path_escape
                and math.dist(self.door_path[-1], (float(pos[0]), float(pos[2]))) > 1.9):
            self.door_path.clear()
            self.door_waypoint_issued = -1
        distance = math.hypot(pos[0] - host._position[0], pos[2] - host._position[2])
        if distance > 2:
            if self.mapwide_gate and distance > GATE_NEARBY_DISTANCE:
                # 全图找到的门可能很远：先按正常寻路分段走过去，进入 60 米内
                # 再交给进门专用绕障逻辑，避免一次规划超长路径失败。
                result = self.gate_journey_walk(host, (float(pos[0]), float(pos[2])), now,
                                                stop_distance=GATE_NEARBY_DISTANCE * 0.5)
                if result.get("reason") in ("no-path", "invalid-path", "stalled"):
                    self.gate_route_retry[(snapshot.scene_address, *self.door_key(door))] = now + GATE_ROUTE_RETRY_SECONDS
                    self.reset_door(now, skip=True)
                    self.publish(host, "地图找门：当前入口路线受阻，下一轮优先尝试其他入口")
                return
            # 找门赶路一律骑马：长路线按骑马速度才跑得连贯，步行会频繁
            # 重新规划。上马确认期内先不起步，否则走动会打断上马。
            from tools.mail_object_reader import _read_ptr
            hero = _read_ptr(host._pm, host._scene_address + 104)
            mounting = host._farm_mount_for_journey(
                host._scene_address, hero,
                ("dungeon-door", host._scene_address, self.door_key(door)),
                distance, float(getattr(host, "_farm_remote_attack_range", 8.0)), now,
                attack_limited=False)
            if mounting:
                self.move_at = now
                return
            self.door_walk(host, pos, now)
            return
        if not door_live:
            # 已到记忆中门的位置，但门尚未恢复可交互，原地等下一份快照。
            self.move_at = now
            return
        if not self.door_opened:
            host._bridge.dungeon_door(scene_address=host._scene_address,
                                     unit_address=int(door["unit_address"], 0), mode="dialog")
            self.door_opened = True
            self.move_at = now
            self.enter_wait_at = now
            self.publish(host, "自动进门：已对话，等待进入选项")
        elif now - self.move_at >= (0.05 if self.profile.get("rush_entry") else 0.25):
            self.entry_origin_map = host.current_map_id()
            self.entry_origin_samples = 0
            self.entry_origin_check_at = 0.0
            started = time.monotonic()
            try:
                host._bridge.dungeon_door(scene_address=host._scene_address,
                                         unit_address=int(door["unit_address"], 0), mode="enter")
            except Exception as exc:
                if "dungeon door: enter click result unknown" in str(exc):
                    self.transition(host, "entering", now + (time.monotonic() - started),
                                    "已尝试点击进入，等待地图状态确认")
                    return
                self.entry_origin_map = None
                error_text = str(exc)
                if any(marker in error_text for marker in (
                        "dungeon door: enter button not ready",
                        "dungeon door: enter button unavailable",
                        "dungeon door: ambiguous enter buttons")):
                    # 对话已经发给这扇门后，按钮可能还在异步创建，或界面树
                    # 暂时读不到唯一按钮。保留当前对话并继续重试 enter。
                    waited = now - self.enter_wait_at if self.enter_wait_at else 0.0
                    if waited >= ENTER_OPTION_TIMEOUT:
                        # 一直等不到只能说明进不去（没门票、等级/条件不够）。
                        # 继续重试只会站门口卡住，停下来把原因和门票数量告诉用户。
                        names = ticket_items(self.profile)
                        counts = read_ticket_counts(host, self.ticket_ids)
                        if counts is None:
                            ticket_text = "门票读取失败"
                        else:
                            detail = "、".join(f"{name} {counts.get(item_id, 0)} 张"
                                               for item_id, name in names.items())
                            ticket_text = f"门票 {detail}" if detail else "门票未识别"
                        self.finish(host, f"{self.profile['name']}：{waited:.0f} 秒没有出现进入选项"
                                          f"（{ticket_text}），自动副本已停止")
                        return
                    if "保留当前对话重试" not in self.status:
                        reason = ("进入选项不唯一，未点击" if "ambiguous enter buttons" in error_text
                                  else "等待进入选项出现或识别")
                        self.publish(host, f"自动进门：{reason}，保留当前对话重试")
                    return
                self.reset_door(now, skip=True)
                raise
            self.transition(host, "entering", now + (time.monotonic() - started), "已点击进入，等待副本初始化")
