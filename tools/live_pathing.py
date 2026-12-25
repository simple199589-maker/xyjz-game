# -*- coding: utf-8 -*-
"""共享寻路：客户端 A*（DPAStarPathSystem.FindPath）+ 沿路点移动。

正式面板「范围挂机」回挂机点、开发面板自动寻路打怪、后续 NPC 寻路共用。

- 地址按 (进程, 场景) 缓存，切图后自动重新解析。
- 移动使用 ``HeroMoveControlManager.StartMoveByPoint``：
  实测 ``UNavAgentComponentSystem.NavToTargetPosition`` 返回成功但不会起步。
- 调用方负责传入角色的**渲染坐标**（服务器寻路时 ``Unit.position`` 会滞后）。
"""

from __future__ import annotations

import json
import math
import struct
import threading
import time
from functools import lru_cache
from typing import Any, Callable

from tools.avoid_zones import zone_blocks_move, zones_for_map
from tools.mail_object_reader import _read_ptr
from tools.task_live_reader import _dictionary_entries, il2cpp_class_name

_lock = threading.RLock()
_static_cache: dict[tuple[int, str], int] = {}
_astar_cache: dict[tuple[int, int], int] = {}
_manager_cache: dict[tuple[int, int], int] = {}
# 客户端 A* 返回空路径时，最近一次“清缓存重试”的时间（按进程+场景）。
_empty_path_at: dict[tuple[int, int], float] = {}
_EMPTY_PATH_RECOVER_INTERVAL = 8.0


def _process_id(pm: Any) -> int:
    return int(getattr(pm, "process_id", 0) or 0)


def reset_scene_cache(pm: Any, scene_address: int) -> None:
    """清掉本场景的 A*/移动管理器缓存（换图后 A* 返回空路径时重试用）。"""
    key = (_process_id(pm), int(scene_address))
    with _lock:
        _astar_cache.pop(key, None)
        _manager_cache.pop(key, None)


def describe_path(pm: Any, bridge: Any, scene_address: int) -> dict[str, Any]:
    """读取当前地图 ``DPAStarPath`` 的网格信息（A* 失败时诊断用）。"""
    from tools.mail_object_reader import _read

    try:
        path = resolve_astar_path(pm, bridge, scene_address)
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
    info: dict[str, Any] = {"address": f"0x{path:X}"}
    for name, offset, kind in (
        ("Width", 36, "i"),
        ("Height", 40, "i"),
        ("OriginalW", 44, "i"),
        ("OriginalH", 48, "i"),
        ("OffsetX", 52, "i"),
        ("OffsetY", 56, "i"),
        ("EndX", 60, "i"),
        ("EndY", 64, "i"),
        ("MiniScale", 68, "f"),
    ):
        raw = _read(pm, path + offset, 4)
        if raw and len(raw) == 4:
            info[name] = struct.unpack("<f" if kind == "f" else "<i", raw)[0]
    return info


def _class_name(pm: Any, address: int) -> str:
    if address < 0x10000:
        return ""
    try:
        return il2cpp_class_name(pm, _read_ptr(pm, address))
    except Exception:  # noqa: BLE001
        return ""


def _static_instance_field(pm: Any, bridge: Any, class_name: str) -> int:
    """返回类里 ``_instance`` 静态字段的地址（缓存）。"""
    key = (_process_id(pm), class_name)
    with _lock:
        cached = _static_cache.get(key, 0)
    if cached:
        return cached
    data = json.loads(bridge.reflect_class(class_name))
    for field in data.get("fields", []):
        if field.get("name") == "_instance" and field.get("static"):
            address = int(str(field["static_address"]), 16)
            with _lock:
                _static_cache[key] = address
            return address
    return 0


def resolve_astar_path(pm: Any, bridge: Any, scene_address: int) -> int:
    """返回当前地图的 ``SceneAStarManager._instance.DPAStarPath``。"""
    key = (_process_id(pm), int(scene_address))
    with _lock:
        cached = _astar_cache.get(key, 0)
    if cached and _class_name(pm, cached) == "Sining.DPAStarPath":
        return cached
    static = _static_instance_field(pm, bridge, "SceneAStarManager")
    instance = _read_ptr(pm, static) if static else 0
    path = _read_ptr(pm, instance + 16) if instance else 0
    if path < 0x10000 or _class_name(pm, path) != "Sining.DPAStarPath":
        raise RuntimeError("未找到 SceneAStarManager.DPAStarPath")
    with _lock:
        _astar_cache[key] = path
    return path


def resolve_move_manager(pm: Any, bridge: Any, scene_address: int) -> int:
    """返回 ``HeroMoveControlManager._instance``。"""
    key = (_process_id(pm), int(scene_address))
    with _lock:
        cached = _manager_cache.get(key, 0)
    if cached and _class_name(pm, cached) == "Sining.HeroMoveControlManager":
        return cached
    static = _static_instance_field(pm, bridge, "HeroMoveControlManager")
    address = _read_ptr(pm, static) if static else 0
    if address < 0x10000 or _class_name(pm, address) != "Sining.HeroMoveControlManager":
        raise RuntimeError("未找到 HeroMoveControlManager._instance")
    with _lock:
        _manager_cache[key] = address
    return address


def resolve_nav_agent(pm: Any, hero: int) -> int:
    """返回英雄的 ``UNavAgentComponent``（A* 用它复用 List<Vector2> 泛型）。"""
    for _key, address in _dictionary_entries(pm, _read_ptr(pm, hero + 64)):
        if _class_name(pm, address) == "Sining.UNavAgentComponent":
            return address
    raise RuntimeError("未找到英雄 UNavAgentComponent")


def find_path(
    pm: Any,
    bridge: Any,
    scene_address: int,
    hero: int,
    start_xz: tuple[float, float],
    end_xz: tuple[float, float],
    *,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """客户端 A*：返回 ``{"count","floyd_count","points","floyd"}``。

    过图/复活后缓存里的 ``DPAStarPath`` 会被场景换成新对象，旧地址仍然
    长得像 ``DPAStarPath``，于是客户端 A* 一直返回空路径——调用方只能
    一路 unstick 直线朝目标硬挤，表现就是“在同一个点卡死、来回磨墙”。
    这里遇到空结果先清一次场景缓存并重试（每场景 8 秒最多重置一次），
    让寻路自己恢复，不用等人工重启。
    """
    key = (_process_id(pm), int(scene_address))

    def request() -> dict[str, Any]:
        astar = resolve_astar_path(pm, bridge, scene_address)
        nav = resolve_nav_agent(pm, hero)
        raw = bridge.pathfind(
            path_address=astar,
            nav_agent_address=nav,
            start_xz=(float(start_xz[0]), float(start_xz[1])),
            end_xz=(float(end_xz[0]), float(end_xz[1])),
            navigate=False,
            timeout=timeout,
        )
        return json.loads(raw)

    data = request()
    if data.get("points") or data.get("floyd"):
        with _lock:
            _empty_path_at.pop(key, None)
        return data
    now = time.monotonic()
    with _lock:
        last = _empty_path_at.get(key, 0.0)
        if now - last < _EMPTY_PATH_RECOVER_INTERVAL:
            return data
        _empty_path_at[key] = now
    reset_scene_cache(pm, scene_address)
    return request()


_CORRIDOR_TOLERANCE = 1.0


def _segment_distance(point: tuple[float, float], a: tuple[float, float],
                      b: tuple[float, float]) -> float:
    """点到线段 a-b 的距离。"""
    dx, dz = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dz * dz
    if length2 <= 1e-12:
        return math.dist(point, a)
    t = ((point[0] - a[0]) * dx + (point[1] - a[1]) * dz) / length2
    t = max(0.0, min(1.0, t))
    return math.dist(point, (a[0] + t * dx, a[1] + t * dz))


def _polyline_distance(point: tuple[float, float],
                       polyline: list[tuple[float, float]]) -> float:
    if len(polyline) == 1:
        return math.dist(point, polyline[0])
    return min(_segment_distance(point, a, b)
               for a, b in zip(polyline, polyline[1:]))


def _polyline_length(points: list[Any]) -> float:
    total = 0.0
    last = (float(points[0][0]), float(points[0][1]))
    for point in points[1:]:
        current = (float(point[0]), float(point[1]))
        total += math.dist(last, current)
        last = current
    return total


# 路点向道路中心偏移时，两侧横向探测的距离与最大修正量。
# 必须由近到远连续可走才算空地：先探 4m 会跳过薄墙/墙角，把路点挪进墙里。
_CENTER_PROBES = (1.0, 2.5, 4.0)
_CENTER_MAX_SHIFT = 2.5


def _side_open(pm: Any, bridge: Any, scene_address: int, hero: int,
               anchor: tuple[float, float],
               candidate: tuple[float, float]) -> bool:
    """客户端 A* 能否从 anchor 直线走到 candidate（用于判断墙/空地）。

    离线碰撞网格在落霞山这类多层地形上按单层统计（路面上方/下方都可能
    被标成不可走），不能拿来判定树木/石头，这里只信客户端 A*。
    """
    try:
        data = find_path(pm, bridge, scene_address, hero, anchor, candidate)
    except (OSError, RuntimeError, KeyError, ValueError, TypeError):
        return False
    points = data.get("points") or []
    if len(points) < 2:
        return False
    try:
        last = (float(points[-1][0]), float(points[-1][1]))
    except (TypeError, ValueError, IndexError):
        return False
    if math.dist(last, candidate) > 0.75:
        return False
    straight = math.dist(anchor, candidate)
    try:
        length = _polyline_length(points)
    except (TypeError, ValueError, IndexError):
        return False
    # “可以绕到”不代表能直接移动过去。旧的长度比会接受薄墙两侧的
    # 绕行，把居中路点/脱困点直接下发后仍然顶墙。允许网格吸附误差，
    # 但整条路径必须留在直线路段附近。
    try:
        return (length <= straight + 1.5
                and all(_segment_distance((float(p[0]), float(p[1])), anchor, candidate) <= 0.75
                        for p in points))
    except (TypeError, ValueError, IndexError):
        return False


def _center_waypoint(pm: Any, bridge: Any, scene_address: int, hero: int,
                     waypoint: tuple[float, float, float],
                     direction: tuple[float, float]) -> tuple[tuple[float, float, float], float]:
    """把路点横向移到道路中心：用客户端 A* 探测两侧空地宽度。

    探测源用路点自身（而不是角色位置），拐角处才不会把“绕过墙角的路线”
    算成空地。每侧从 1m 起由近到远连续可走才算宽度；一侧近处被挡就直接
    判定该侧堵死，避免跳过薄墙把路点平移到墙里。

    返回 ``(平移后的路点, 横向偏移量)``，偏移量供同一条路线的缓存路点沿用。
    """
    length = math.hypot(direction[0], direction[1])
    if length < 0.8:
        # 接近段太短（A* 网格锯齿）时方向不可靠，横向平移会把路点推离路线。
        return waypoint, 0.0
    px, pz = -direction[1] / length, direction[0] / length
    anchor = (waypoint[0], waypoint[2])

    def extent(side: int) -> float:
        reached = 0.0
        for offset in _CENTER_PROBES:
            candidate = (waypoint[0] + px * offset * side,
                         waypoint[2] + pz * offset * side)
            if not _side_open(pm, bridge, scene_address, hero, anchor, candidate):
                break
            reached = offset
        return reached

    right, left = extent(1), extent(-1)
    shift = max(-_CENTER_MAX_SHIFT, min(_CENTER_MAX_SHIFT, (right - left) / 2.0))
    if abs(shift) < 0.5:
        return waypoint, 0.0
    return ((waypoint[0] + px * shift, waypoint[1], waypoint[2] + pz * shift), shift)


def pick_escape_point(pm: Any, bridge: Any, scene_address: int, hero: int,
                      current: tuple[float, float], target: tuple[float, float],
                      attempt: int,
                      facing: float | None = None,
                      avoid: tuple[tuple[float, float], ...] = ()) -> tuple[float, float] | None:
    """受阻时选一个客户端 A* 直线可达的脱困点（怼墙/贴树时的纠偏）。

    按“原路后退 → 正侧方 → 斜前方 → 斜后方”顺序采样，每个候选都必须
    用客户端 A* 校验直线可达：直接朝侧前方平移容易把目标丢进灌木/栏杆
    另一侧，绕过去反而离目标更远。第一次先原路后退，角色多半是被贴身
    的碰撞体顶住，退回空地再重新规划最可靠；同一个位置再次卡住时换成
    侧方优先，避免反复选中同一个脱困点。

    传入 ``facing``（角色朝向，度）时额外优先尝试“角色正后方/斜后方”：
    卡在桥栏与岩石之间的缝隙里时，朝目标方向后退未必有空档，角色自己
    的背后反而经常是唯一能走的方向。

    ``avoid`` 是刚试过但没有产生位移的点：A* 认为可达、物理上却被碰撞体
    顶住的点必须跳过，否则每次都会回到同一个点原地不动。候选点会按
    “近→远、正后→侧后→斜前”扩散，给卡死的角色留出更多出口。

    @author by zb
    """
    dx, dz = target[0] - current[0], target[1] - current[1]
    length = math.hypot(dx, dz) or 1.0
    ux, uz = dx / length, dz / length
    first, second = (55, -55) if attempt % 2 else (-55, 55)
    if attempt <= 1:
        samples = [(2.5, 180), (3.5, 90), (3.5, -90),
                   (2.5, first), (2.5, second), (3.0, 125), (3.0, -125),
                   (5.0, 180), (5.0, 90), (5.0, -90), (7.0, 180)]
    elif attempt == 2:
        samples = [(3.5, 90), (3.5, -90), (2.5, 180),
                   (2.5, first), (2.5, second), (3.0, 125), (3.0, -125),
                   (5.0, 180), (5.0, 90), (5.0, -90), (7.0, 180)]
    else:
        samples = [(2.5, first), (2.5, second), (3.5, 90), (3.5, -90),
                   (3.0, 125), (3.0, -125), (5.0, 180), (7.0, 180),
                   (5.0, 90), (5.0, -90), (5.0, first), (5.0, second)]
    candidates: list[tuple[float, float]] = []
    try:
        yaw = float(facing) if facing is not None else None
    except (TypeError, ValueError):
        yaw = None
    if yaw is not None and math.isfinite(yaw):
        if attempt <= 1:
            facing_samples = [(2.5, 180), (3.5, 180), (5.0, 180), (7.0, 180),
                              (2.5, 135), (2.5, -135), (3.5, 135), (3.5, -135)]
        elif attempt == 2:
            facing_samples = [(3.5, 180), (5.0, 180), (2.5, 135), (2.5, -135),
                              (7.0, 180), (3.5, 135), (3.5, -135)]
        else:
            facing_samples = [(5.0, 180), (7.0, 180), (3.5, 135), (3.5, -135),
                              (2.5, 135), (2.5, -135), (5.0, 135), (5.0, -135)]
        for step, angle in facing_samples:
            rad = math.radians(yaw + angle)
            candidates.append((current[0] + math.sin(rad) * step,
                               current[1] + math.cos(rad) * step))
    for step, angle in samples:
        rad = math.radians(angle)
        c, s = math.cos(rad), math.sin(rad)
        candidates.append((current[0] + (ux * c - uz * s) * step,
                           current[1] + (uz * c + ux * s) * step))

    def avoided(point: tuple[float, float]) -> bool:
        return any(math.dist(point, old) <= 1.2 for old in avoid)

    for candidate in candidates:
        if avoid and avoided(candidate):
            continue
        try:
            if _side_open(pm, bridge, scene_address, hero, current, candidate):
                return candidate
        except Exception:  # noqa: BLE001 — 单个候选失败就换下一个
            continue
    return None


def _corridor_path(raw: list[Any], floyd: list[Any]) -> list[Any] | None:
    """校验 Floyd 捷径是否仍留在客户端原始 A* 走廊内。

    客户端 Floyd 平滑会把原始 A* 的小幅绕行（例如起点旁的石块）拉成
    一条直线，贴着它走就会撞墙。这里逐段采样：偏离原始路线超过
    ``_CORRIDOR_TOLERANCE`` 的捷径退回原始路点，其余路段保留拉直结果。
    """
    raw_pts = [(float(p[0]), float(p[1])) for p in raw
               if isinstance(p, (list, tuple)) and len(p) >= 2]
    floyd_pts = [(float(p[0]), float(p[1])) for p in floyd
                 if isinstance(p, (list, tuple)) and len(p) >= 2]
    if len(raw_pts) < 2 or len(floyd_pts) < 2:
        return None

    def fits(a: tuple[float, float], b: tuple[float, float],
             corridor: list[tuple[float, float]]) -> bool:
        samples = max(1, int(math.ceil(math.dist(a, b) / 0.5)))
        for step in range(1, samples):
            t = step / samples
            sample = (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
            if _polyline_distance(sample, corridor) > _CORRIDOR_TOLERANCE:
                return False
        return True

    # Floyd 顶点通常是原始路点的子集：能对齐就按子段校验并回填绕行点。
    indices: list[int] = []
    search_from = 0
    for point in floyd_pts:
        matched = -1
        for index in range(search_from, len(raw_pts)):
            if math.dist(point, raw_pts[index]) <= 0.05:
                matched = index
                search_from = index
                break
        if matched < 0:
            indices = []
            break
        indices.append(matched)
    if indices and indices[0] == 0 and indices[-1] == len(raw_pts) - 1:
        result: list[Any] = [floyd[0]]
        for k in range(len(floyd_pts) - 1):
            a, b = floyd_pts[k], floyd_pts[k + 1]
            ia, ib = indices[k], indices[k + 1]
            if fits(a, b, raw_pts[ia:ib + 1]):
                result.append(floyd[k + 1])
            else:
                result.extend(raw[ia + 1:ib + 1])
        return result
    # 顶点对不上时退回整条走廊校验，无法定位的捷径一律不用。
    if all(fits(floyd_pts[k], floyd_pts[k + 1], raw_pts)
           for k in range(len(floyd_pts) - 1)):
        return floyd
    return None


def _navigation_points(data: dict[str, Any], start: tuple[float, float],
                       endpoint: tuple[float, float]) -> list[Any]:
    """优先使用客户端 Floyd 平滑结果，避免逐格 A* 路点贴墙抖动。"""
    raw = data.get("points") or []
    floyd = data.get("floyd") or []
    if len(floyd) >= 2:
        try:
            first = (float(floyd[0][0]), float(floyd[0][1]))
            last = (float(floyd[-1][0]), float(floyd[-1][1]))
            if (math.isfinite(first[0]) and math.isfinite(first[1])
                    and math.isfinite(last[0]) and math.isfinite(last[1])
                    and math.dist(first, start) <= math.dist(last, start) + 0.5
                    and math.dist(last, endpoint) <= 1.5):
                safe = _corridor_path(raw, floyd)
                return safe if safe and len(safe) >= 2 else raw
        except (TypeError, ValueError, IndexError):
            pass
    return raw


def _merge_straight_points(points: list[Any], start: tuple[float, float]) -> list[Any]:
    """只合并共线且同方向的路段，保留障碍物附近的每个实际转角。"""
    result: list[Any] = []
    previous = start
    for index, point in enumerate(points):
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            return points
        try:
            current = (float(point[0]), float(point[1]))
            if not all(math.isfinite(value) for value in current):
                return points
            if math.dist(previous, current) < 1e-6:
                continue
            if index + 1 < len(points):
                following = (float(points[index + 1][0]), float(points[index + 1][1]))
                a = (current[0] - previous[0], current[1] - previous[1])
                b = (following[0] - current[0], following[1] - current[1])
                lengths = math.hypot(*a) * math.hypot(*b)
                # 只允许数值误差，不将近似直线当作障碍物可穿越的捷径。
                if lengths and abs(a[0] * b[1] - a[1] * b[0]) <= lengths * 1e-6 \
                        and a[0] * b[0] + a[1] * b[1] > 0:
                    continue
            result.append(point)
            previous = current
        except (TypeError, ValueError, IndexError):
            return points
    return result


def _limit_path(points: list[Any], start: tuple[float, float],
                limit: float) -> list[Any]:
    """截取路径前 ``limit`` 米；超长直线段在边界处插值一个点。"""
    result: list[Any] = []
    travelled = 0.0
    previous = start
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            break
        try:
            current = (float(point[0]), float(point[1]))
        except (TypeError, ValueError):
            break
        if not all(math.isfinite(value) for value in current):
            break
        step = math.dist(previous, current)
        if step < 1e-6:
            continue
        if travelled + step >= limit:
            ratio = (limit - travelled) / step
            result.append((previous[0] + (current[0] - previous[0]) * ratio,
                           previous[1] + (current[1] - previous[1]) * ratio))
            return result
        result.append(current)
        travelled += step
        previous = current
    return result


@lru_cache(maxsize=2)
def _dungeon_grid(resource: str, width: int, height: int, count: int,
                   origin: tuple[float, float]) -> tuple[float, float, set[int]] | None:
    # 仅用于校准过的副本资源：原点记录的是中心，索引列的是障碍格。
    try:
        from tools.map_walkable import load_collision
        grid = load_collision(resource)
        if (grid['width'], grid['height'], grid['cell'], grid['count']) != (width, height, 1.0, count):
            return None
        x0, z0 = grid['origin_x'] - width / 2, grid['origin_z'] - height / 2
        if not (abs(x0 - origin[0]) <= 0.01 and abs(z0 - origin[1]) <= 0.01):
            return None
        return x0, z0, grid['walkable']
    except (OSError, ValueError, KeyError, TypeError, ImportError, struct.error):
        return None


def _wuzhu_grid() -> tuple[float, float, set[int]] | None:
    return _dungeon_grid('fuben_lvdong2', 72, 55, 2141, (98.31, 106.39))


def wuzhu_clear(start: tuple[float, float], end: tuple[float, float], *, margin: float = 0.6) -> bool | None:
    return _grid_clear(_wuzhu_grid(), 72, 55, start, end, margin=margin)


def _grid_clear(grid: tuple[float, float, set[int]] | None, width: int, height: int,
                start: tuple[float, float], end: tuple[float, float], *, margin: float) -> bool | None:
    """检查整段及角色两侧。站位与网格不符时返回未知，保留客户端路线。"""
    if grid is None:
        return None
    x0, z0, walls = grid
    x, z = start[0] - x0, start[1] - z0
    if not (0 <= x < width and 0 <= z < height) or int(z) * width + int(x) in walls:
        return None
    dx, dz = end[0] - start[0], end[1] - start[1]
    distance = math.hypot(dx, dz)
    steps = max(1, math.ceil(distance / 0.2))
    for i in range(steps + 1):
        a, b = x + dx * i / steps, z + dz * i / steps
        # 贴边起步允许向空地走，不能因起点本身不足余量而封死所有出口。
        pad = min(margin, distance * i / (2 * steps))
        if not (pad <= a < width - pad and pad <= b < height - pad):
            return False
        if any(row * width + col in walls for row in range(int(b - pad), int(b + pad) + 1)
               for col in range(int(a - pad), int(a + pad) + 1)):
            return False
    return True


def _treasure_clear(start: tuple[float, float], end: tuple[float, float]) -> bool:
    """奇遇宝藏中央场地可直走，四周台阶、墙边及未校准区域仍交给客户端寻路。"""
    if not all(34 <= x <= 79 and 54 <= z <= 83 for x, z in (start, end)):
        return False
    # 实走 290 格均在障碍索引外。检查实际停步点，怪物本身可能站在墙边。
    grid = _dungeon_grid('fuben_suijifuben04', 150, 120, 1085, (-8.17, -23.26))
    return _grid_clear(grid, 150, 120, start, end, margin=0.9) is True


def _wuzhu_route(start: tuple[float, float], end: tuple[float, float], points: list[Any],
                 *, travel: bool) -> list[Any]:
    """只拉直客户端已经找到路径的段，不把 8m 网格中心当成必经拐角。"""
    if not points or not all(math.isfinite(v) for v in (*start, *end)):
        return points
    try:
        last = (float(points[-1][0]), float(points[-1][1]))
    except (TypeError, ValueError, IndexError):
        return points
    if not (math.dist(last, end) <= 2.5 and math.dist(last, start) >= 0.5):
        return points
    if math.dist(start, end) <= 12 and wuzhu_clear(start, end):
        return [end]
    if travel:
        # 两间房之间的窄通道，避免把靠北沿的粗网格中心当成拐点。
        if start[0] < 125.31 and end[0] > 138.31:
            lane = [(125.31, 131.39), (138.31, 131.39), end]
            if all(wuzhu_clear(a, b, margin=0.9) for a, b in zip([start, *lane], lane)):
                return lane
        if math.dist(start, end) <= 30 and wuzhu_clear(start, end, margin=0.9):
            return [end]
    return points


def _drop_backtrack_prefix(points: list[Any], start: tuple[float, float],
                           target: tuple[float, float], *,
                           can_skip: Callable[[tuple[float, float]], bool]) -> list[Any]:
    """直达后续点经验证后，去掉起点吸附造成的反向前缀。

    角色站位略偏离导航格时，客户端会把起点吸附到身后最近的可走格，
    路径因此从身后开始。跟随它会让角色先倒回去一段再往前走，表现为
    “走着走着往回走又走回去”。但桥头绕栏杆也可能先后退几米，不能只凭
    方向和距离裁剪；必须确认角色能直达前方点，否则保留原始绕行。
    """
    dx, dz = target[0] - start[0], target[1] - start[1]
    length = math.hypot(dx, dz)
    if length < 1e-6 or len(points) < 2:
        return points
    ux, uz = dx / length, dz / length
    index = 0
    # 先跳过与起点几乎重合的点（客户端 A* 路径通常以角色自身开头）。
    while index < len(points) - 1:
        point = points[index]
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            break
        try:
            px, pz = float(point[0]), float(point[1])
        except (TypeError, ValueError):
            break
        if math.dist(start, (px, pz)) > 0.3:
            break
        index += 1
    first = index
    # 身后 8m 以内的反向前缀只作为候选；下面还要检查能否直达。
    while index < len(points) - 1:
        point = points[index]
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            break
        try:
            px, pz = float(point[0]), float(point[1])
        except (TypeError, ValueError):
            break
        ahead = (px - start[0]) * ux + (pz - start[1]) * uz
        if ahead >= -0.5 or math.dist(start, (px, pz)) > 8.0:
            break
        index += 1
    if index > first:
        try:
            candidate = (float(points[index][0]), float(points[index][1]))
        except (TypeError, ValueError, IndexError):
            index = first
        else:
            if not can_skip(candidate):
                index = first
    return points[index:] if index else points


def straight_route_runway(current: tuple[float, float], waypoint: tuple[float, float],
                          following: Any, *, corners: Any = ()) -> float:
    """沿已规划路线计算前方直路长度，到方向明显改变时停止。"""
    dx, dz = waypoint[0] - current[0], waypoint[1] - current[1]
    length = math.hypot(dx, dz)
    if length < 0.15:
        return 0.0
    direction = (dx / length, dz / length)
    x, z = waypoint
    for i, point in enumerate(following):
        nx, nz = float(point[0]), float(point[2])
        dx, dz = nx - x, nz - z
        step = math.hypot(dx, dz)
        if step > 1e-6 and (direction[0] * dx + direction[1] * dz) < 0.97 * step:
            break
        length += step
        if i < len(corners) and corners[i]:
            break
        x, z = nx, nz
    return length


def straight_handoff_distance(
    current: tuple[float, float], waypoint: tuple[float, float], following: Any,
    *, arrival: float, speed: float | None, floor: float = 4.5, lead_seconds: float = 0.35,
) -> float:
    """提前接上已规划的直路；不能把前视距离用在下一个转角上。"""
    if following is None:
        return arrival
    incoming = (waypoint[0] - current[0], waypoint[1] - current[1])
    outgoing = (float(following[0]) - waypoint[0], float(following[2]) - waypoint[1])
    span = math.hypot(*outgoing)
    length = math.hypot(*incoming)
    if length <= 1e-6 or span <= 1e-6 or (
            sum(a * b for a, b in zip(incoming, outgoing)) < 0.97 * length * span):
        return arrival
    speed = float(speed or 0.0)
    lead = max(floor, min(7.0, speed * lead_seconds)) if math.isfinite(speed) else floor
    return max(arrival, min(lead, span))


def move_command_accepted(response: Any) -> bool:
    """兼容旧桥无回执；明确 active=0 时不把派发记为移动成功。"""
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except (ValueError, TypeError):
            return True
    return not (isinstance(response, dict) and response.get('active') in (0, False, '0'))


def _detour_around_zone(start: tuple[float, float], goal: tuple[float, float],
                        zone: dict[str, Any], *,
                        side: float | None = None) -> list[tuple[float, float]] | None:
    """从 start 到 goal 绕开圆形禁行区，返回绕行路点（不含 start，包含 goal）。"""
    cx, cz = float(zone["x"]), float(zone["z"])
    radius = float(zone["radius"])
    if radius <= 0:
        return None
    safe = radius + 0.35
    sx, sz = float(start[0]), float(start[1])
    gx, gz = float(goal[0]), float(goal[1])
    prefix: list[tuple[float, float]] = []
    d_start = math.hypot(sx - cx, sz - cz)
    if d_start <= safe:
        if d_start > 0.2:
            ux, uz = (sx - cx) / d_start, (sz - cz) / d_start
        else:
            gd = math.hypot(gx - cx, gz - cz)
            ux, uz = ((gx - cx) / gd, (gz - cz) / gd) if gd > 1e-6 else (1.0, 0.0)
        sx, sz = cx + ux * safe, cz + uz * safe
        prefix.append((sx, sz))
    if math.hypot(gx - cx, gz - cz) <= radius:
        return None
    # 已经不会穿过禁行区
    dx, dz = gx - sx, gz - sz
    seg_len = math.hypot(dx, dz)
    if seg_len > 1e-6:
        t = max(0.0, min(1.0, ((cx - sx) * dx + (cz - sz) * dz) / (seg_len * seg_len)))
        closest = math.hypot(sx + dx * t - cx, sz + dz * t - cz)
        if closest > radius:
            return prefix + [(gx, gz)]
    best: list[tuple[float, float]] | None = None
    best_len = float("inf")
    signs = (1.0 if side >= 0 else -1.0,) if side is not None else (1.0, -1.0)
    for sign in signs:
        d_s = math.hypot(sx - cx, sz - cz)
        d_g = math.hypot(gx - cx, gz - cz)
        if d_s <= radius + 1e-6 or d_g <= radius + 1e-6:
            continue
        a_s = math.atan2(sz - cz, sx - cx) + sign * math.acos(min(1.0, safe / d_s))
        a_g = math.atan2(gz - cz, gx - cx) - sign * math.acos(min(1.0, safe / d_g))
        t_s = (cx + safe * math.cos(a_s), cz + safe * math.sin(a_s))
        t_g = (cx + safe * math.cos(a_g), cz + safe * math.sin(a_g))
        delta = sign * ((sign * (a_g - a_s)) % math.tau)
        steps = max(1, int(math.ceil(abs(delta) / math.radians(20.0))))
        arc = [(cx + safe * math.cos(a_s + delta * k / steps),
                cz + safe * math.sin(a_s + delta * k / steps)) for k in range(1, steps + 1)]
        candidate = [t_s, *arc]
        if math.dist(candidate[-1], (gx, gz)) > 1e-6:
            candidate.append((gx, gz))
        else:
            candidate[-1] = (gx, gz)
        total = (math.dist((sx, sz), t_s) + abs(delta) * safe
                 + math.dist(t_g, (gx, gz)))
        if total < best_len:
            best_len = total
            best = candidate
    if best is None:
        return None
    return prefix + best


def step_move_toward(
    pm: Any,
    bridge: Any,
    scene_address: int,
    hero: int,
    start_position: tuple[float, float, float],
    target_xz: tuple[float, float],
    *,
    stop_distance: float = 1.5,
    max_chunk: float = 30.0,
    waypoint_min: float = 1.5,
    bounds_center: tuple[float, float] | None = None,
    bounds_radius: float | None = None,
    require_path: bool = False,
    preserve_turns: bool = False,
    detour_side: int = 0,
    move_speed: float | None = None,
    continuous: bool = False,
    cache_turns: bool = False,
    route_to_goal: bool = False,
    recovery_search: bool = False,
    wall_clearance_map: int | None = None,
    avoid_map_id: int | None = None,
    strict_avoid: bool = False,
    unstick: float = 0.0,
    center_waypoint: bool = False,
    reached_waypoint: tuple[float, float] | None = None,
    escape_to: tuple[float, float] | None = None,
    dungeon_route: bool = False,
    may_dispatch: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """A* 到目标附近，并用 ``StartMoveByPoint`` 走下一个路点。

    ``start_position`` 必须是渲染坐标（``Transform.get_position``）。
    远距离只走 ``max_chunk`` 米，避免一次下发过长路径；返回后由调用方
    下一 tick 重新计算，形成分段行走。
    """
    sx, sy, sz = (float(value) for value in start_position)
    tx, tz = (float(target_xz[0]), float(target_xz[1]))
    avoid_zones = zones_for_map(int(avoid_map_id)) if avoid_map_id else []

    def blocked(start: tuple[float, float], end: tuple[float, float]) -> bool:
        return any(zone_blocks_move(start, end, zone) for zone in avoid_zones)
    if avoid_zones and any(math.hypot(tx - z["x"], tz - z["z"]) <= z["radius"] for z in avoid_zones):
        return {"moved": False, "reason": "avoid-zone", "count": 0, "floyd": 0}
    dx, dz = tx - sx, tz - sz
    length = math.hypot(dx, dz)
    if not math.isfinite(length) or length <= stop_distance or length < 0.1:
        return {"moved": False, "reason": "already-there", "count": 0, "floyd": 0}
    chunk = min(length - stop_distance, max_chunk)
    chunk = min(length - stop_distance, max(1.0, chunk))
    endpoint = (sx + dx / length * chunk, sz + dz / length * chunk)
    escape_mode = False
    if escape_to is not None:
        ex, ez = float(escape_to[0]), float(escape_to[1])
        if math.isfinite(ex) and math.isfinite(ez) and math.dist((sx, sz), (ex, ez)) >= 0.8:
            # 脱困点由 pick_escape_point 预校验过；先朝它走出碰撞体，
            # 下一 tick 再重新规划回目标，避免一路顶着墙。
            endpoint = (ex, ez)
            escape_mode = True
    if detour_side and not escape_mode:
        side = 1 if detour_side > 0 else -1
        endpoint = (sx + dx / length * 0.5 - dz / length * 2.0 * side,
                    sz + dz / length * 0.5 + dx / length * 2.0 * side)
        if bounds_center is not None and bounds_radius is not None and math.dist(endpoint, bounds_center) > bounds_radius:
            return {"moved": False, "reason": "outside-bounds"}

    def unstick_move() -> dict[str, Any] | None:
        """A* 完全不可用时，朝目标走一小段；碰撞由游戏自身处理。"""
        step = min(float(unstick), max(0.0, length - stop_distance), max_chunk)
        point = (sx + dx / length * step, sy, sz + dz / length * step)
        if step < 0.3:
            return None
        if (bounds_center is not None and bounds_radius is not None
                and math.hypot(point[0] - bounds_center[0],
                               point[2] - bounds_center[1]) > bounds_radius):
            return None
        if blocked((sx, sz), (point[0], point[2])):
            return None
        manager = resolve_move_manager(pm, bridge, scene_address)
        if may_dispatch is not None and not may_dispatch():
            return {"moved": False, "reason": "cancelled"}
        response = bridge.hero_start_move_by_point(manager_address=manager, target=point, timeout=8.0)
        if not move_command_accepted(response):
            return {"moved": False, "reason": "move-inactive", "waypoint": point}
        return {"moved": True, "count": 0, "floyd": 0, "waypoint": point,
                "remaining_waypoints": [], "unstick": True}

    points = []
    data: dict[str, Any] = {}
    planned_to_goal = False
    goal_attempted = False
    normal_route = not detour_side and not escape_mode and not avoid_zones
    wuzhu = normal_route and dungeon_route and wall_clearance_map == 1121 and bounds_center is None
    # 奇遇中央先按实际移动段直走，避免 A* 将左右两侧的网格中心塞进短路线。
    # 复用下面的范围、取消及移动回执检查；其他地图仍以客户端 A* 为准。
    treasure = wall_clearance_map == 1631 and (continuous or dungeon_route)
    direct = treasure and normal_route and _treasure_clear((sx, sz), endpoint)
    # 圈边拾取站位可能只有几十厘米余量；短直线通过客户端校验后，
    # 使用精确终点，避免最后一个导航格被吸附到禁行圈内或拾取范围外。
    if (strict_avoid and avoid_zones and length <= 4.0 and not blocked((sx, sz), endpoint)
            and _side_open(pm, bridge, scene_address, hero, (sx, sz), endpoint)):
        direct = True
    if direct:
        points = [endpoint]
        planned_to_goal = route_to_goal
    elif route_to_goal and not escape_mode and not detour_side:
        # 巡图目的地固定，按最终目的地选走廊，再沿路径长度分段。
        # 朝目标方向截取的临时端点可能落在路边凹处；先绕进去再返回
        # 主路，会在每段末尾多一次掉头。终点不可达时仍回退原有探路。
        goal_attempted = True
        full_data = find_path(pm, bridge, scene_address, hero, (sx, sz), (tx, tz))
        full_points = _navigation_points(full_data, (sx, sz), (tx, tz))
        if full_points and math.dist(full_points[-1][:2], (tx, tz)) <= 1.5:
            if wuzhu:
                full_points = _wuzhu_route((sx, sz), (tx, tz), full_points, travel=True)
            route_length = _polyline_length([(sx, sz), *full_points])
            budget = min(max_chunk, max(0.0, route_length - stop_distance))
            points = _limit_path(full_points, (sx, sz), budget) if budget > 0.5 else []
            if points:
                data = full_data
                endpoint = (float(points[-1][0]), float(points[-1][1]))
                planned_to_goal = True
    if not points:
        data = find_path(pm, bridge, scene_address, hero, (sx, sz), endpoint)
        points = _navigation_points(data, (sx, sz), endpoint)
        if wuzhu:
            points = _wuzhu_route((sx, sz), endpoint, points, travel=False)
    if escape_mode:
        try:
            reached_escape = bool(points) and math.dist(
                (float(points[-1][0]), float(points[-1][1])), endpoint) <= 1.5
        except (TypeError, ValueError, IndexError):
            reached_escape = False
        if not reached_escape:
            # 脱困点临时不可达：退回朝目标正常规划，别让追击直接放弃。
            escape_mode = False
            endpoint = (sx + dx / length * chunk, sz + dz / length * chunk)
            data = find_path(pm, bridge, scene_address, hero, (sx, sz), endpoint)
            points = _navigation_points(data, (sx, sz), endpoint)
    if (not points and not detour_side and not goal_attempted
            and (bounds_center is None or chunk + 1e-6 < length - stop_distance)
            and length > stop_distance + 0.5):
        # 30m 前瞻点或近目标直线停止点可能落在桥/墙角另一侧，客户端 A*
        # 对这段会返回空。直接规划到最终目标，只截取前段，先离开卡住的位置。
        goal_attempted = True
        full_data = find_path(pm, bridge, scene_address, hero, (sx, sz), (tx, tz))
        full_points = _navigation_points(full_data, (sx, sz), (tx, tz))
        budget = min(max_chunk, max(0.0, length - stop_distance))
        full_points = _limit_path(full_points, (sx, sz), budget) if budget > 0.5 else []
        try:
            reached = bool(full_points) and math.dist(
                (sx, sz), (float(full_points[-1][0]), float(full_points[-1][1]))) > 0.5
        except (TypeError, ValueError, IndexError):
            reached = False
        if reached:
            data, points = full_data, full_points
    if detour_side:
        try:
            if not points or math.dist((float(points[-1][0]), float(points[-1][1])), endpoint) > 1.5:
                return {"moved": False, "reason": "no-path"}
        except (TypeError, ValueError, IndexError):
            return {"moved": False, "reason": "invalid-path"}
    if not points and bounds_center is not None and bounds_radius is not None and length <= max_chunk + stop_distance and stop_distance > 2:
        # 直线方向的停止点可能恰好落在障碍里；在目标攻击距离内换两个
        # 端点重新寻路，仍只接受完整的 A* 路径和范围内的路点。
        radius = max(1.0, stop_distance - 0.5)
        for angle in (math.pi / 4, -math.pi / 4):
            c, s = math.cos(angle), math.sin(angle)
            candidate = (tx - radius * (dx / length * c - dz / length * s),
                         tz - radius * (dx / length * s + dz / length * c))
            if math.hypot(candidate[0] - bounds_center[0], candidate[1] - bounds_center[1]) > bounds_radius:
                continue
            candidate_data = find_path(pm, bridge, scene_address, hero, (sx, sz), candidate)
            if candidate_data.get("points"):
                endpoint, data = candidate, candidate_data
                points = _navigation_points(data, (sx, sz), endpoint)
                break
    if not points and continuous and not detour_side and bounds_center is not None and bounds_radius is not None:
        # 攻击停止点不可达时，尝试更近的中间点；每段仍由 A* 验证，
        # 实际靠近后下一轮再重新规划，不直接穿越障碍或放弃目标。
        for fraction in (0.5, 0.25):
            step = chunk * fraction
            if step < 0.8:
                continue
            candidate = (sx + dx / length * step, sz + dz / length * step)
            if math.dist(candidate, bounds_center) > bounds_radius:
                continue
            candidate_data = find_path(pm, bridge, scene_address, hero, (sx, sz), candidate)
            candidate_points = _navigation_points(candidate_data, (sx, sz), candidate)
            try:
                last = candidate_points[-1]
                if math.dist((float(last[0]), float(last[1])), candidate) > 1.0:
                    continue
            except (IndexError, TypeError, ValueError):
                continue
            endpoint, data, points = candidate, candidate_data, candidate_points
            break
    if not points and recovery_search and not detour_side and bounds_center is None:
        # 回程远端不可达时，预检较长的前方或侧前方路径，避免反复 2 米侧移。
        # 每个候选必须由 A* 到达，不能退化成穿障碍的直走。
        for fraction, angle in ((0.5, 0), (0.75, math.pi / 4),
                                (0.75, -math.pi / 4)):
            step = chunk * fraction
            if step < 2.0:
                continue
            c, s = math.cos(angle), math.sin(angle)
            candidate = (sx + step * (dx / length * c - dz / length * s),
                         sz + step * (dx / length * s + dz / length * c))
            candidate_data = find_path(pm, bridge, scene_address, hero, (sx, sz), candidate)
            candidate_points = _navigation_points(candidate_data, (sx, sz), candidate)
            try:
                last = candidate_points[-1]
                if math.dist((float(last[0]), float(last[1])), candidate) > 1.0:
                    continue
            except (IndexError, TypeError, ValueError):
                continue
            endpoint, data, points = candidate, candidate_data, candidate_points
            break
    if (not points and not detour_side and not escape_mode and bounds_center is None
            and length > stop_distance + 0.05):
        # 目标点本身不可走（落在障碍/凹角）时，围绕目标在停止距离内采样候选，
        # 优先从角色这一侧接近；候选同样必须由 A* 到达，且终点仍在停止距离内。
        # 距离只比 stop_distance 大一点时也要采样：否则会卡在 1.5~2.0m 反复无路。
        radius = max(0.5, stop_distance - 0.5)
        base_angle = math.atan2(-dz, -dx)
        for offset in (0.0, math.pi / 4, -math.pi / 4, math.pi / 2, -math.pi / 2,
                       3 * math.pi / 4, -3 * math.pi / 4, math.pi):
            angle = base_angle + offset
            candidate = (tx + radius * math.cos(angle), tz + radius * math.sin(angle))
            if math.dist((sx, sz), candidate) <= 0.5:
                continue
            if avoid_zones and any(math.hypot(candidate[0] - zone["x"], candidate[1] - zone["z"])
                                   <= zone["radius"] for zone in avoid_zones):
                continue
            candidate_data = find_path(pm, bridge, scene_address, hero, (sx, sz), candidate)
            candidate_points = _navigation_points(candidate_data, (sx, sz), candidate)
            try:
                last = (float(candidate_points[-1][0]), float(candidate_points[-1][1]))
                if (math.dist(last, candidate) > 1.0
                        or math.dist(last, (tx, tz)) > stop_distance + 0.1):
                    continue
                route_length = _polyline_length([(sx, sz), *candidate_points])
            except (IndexError, TypeError, ValueError):
                continue
            if route_length > max_chunk:
                candidate_points = _limit_path(candidate_points, (sx, sz), max_chunk)
                if not candidate_points:
                    continue
            endpoint, data, points = candidate, candidate_data, candidate_points
            break
    if points and not detour_side and not direct:
        # 角色站在导航格边缘时，客户端 A* 可能只返回角色自身所在格子。
        # 这种原地路径会选出“原地路点”，调用方反复判定已到达并重规划，
        # 角色永远不动；等价于无路，交给脱困逻辑。
        try:
            farthest = max(math.dist((sx, sz), (float(p[0]), float(p[1])))
                           for p in points)
        except (TypeError, ValueError, IndexError):
            farthest = 0.0
        if farthest < 0.5:
            points = []
    if not points and treasure:
        # 四周无可行路线时不能退化为直走顶墙，留给调用方换路或脱困。
        return {"moved": False, "reason": "no-path"}
    if not points and unstick > 0 and not detour_side:
        # A* 完全不可用（典型是桥面/悬空层与导航网格不连通）：走一小段
        # 直线脱困，碰撞仍由游戏处理；由容易卡桥/卡墙的调用方启用。
        nudged = unstick_move()
        if nudged:
            return nudged
    if not points and (require_path or (bounds_center is not None and bounds_radius is not None)):
        return {"moved": False, "reason": "no-path"}
    if bounds_center is not None and bounds_radius is not None:
        def inside(x: float, z: float) -> bool:
            return math.isfinite(x) and math.isfinite(z) and math.hypot(
                x - bounds_center[0], z - bounds_center[1]) <= bounds_radius
        if not inside(sx, sz) or not inside(*endpoint):
            return {"moved": False, "reason": "outside-bounds"}
        # 无有效路径时不能退化成直线移动，否则可能绕开边界检查或穿过障碍。
        try:
            if any(len(point) < 2 or not inside(float(point[0]), float(point[1])) for point in points):
                return {"moved": False, "reason": "outside-bounds"}
        except (TypeError, ValueError, IndexError):
            return {"moved": False, "reason": "invalid-path"}
    if not detour_side and points:
        # 角色站位略偏离导航格时，客户端 A* 会把起点吸附到身后最近的可走格，
        # 路径开头因此是身后的点；仅在可以直达后续点时去掉，避免把桥头
        # 必须先后退的绕行裁掉。正常前向路径不增加探路调用。
        points = _drop_backtrack_prefix(
            points, (sx, sz), (tx, tz),
            can_skip=lambda candidate: _side_open(
                pm, bridge, scene_address, hero, (sx, sz), candidate))
    if continuous and points:
        # 调用方已到达的上一转角不能再被网格吸附选中。只移除路径
        # 开头的该点，后面的实际拐角仍逐个保留。
        if reached_waypoint is not None:
            for index, point in enumerate(points):
                if math.dist((sx, sz), point[:2]) > 1.0:
                    break
                if math.dist(reached_waypoint, point[:2]) <= 0.1:
                    points = points[index + 1:]
                    break
            if not points:
                return {"moved": False, "reason": "no-path"}
        points = _merge_straight_points(points, (sx, sz))
    zone_detour = False
    zone_fallback = False
    if avoid_zones and points:
        crossed = None
        cross_index = -1
        previous = (sx, sz)
        for index, point in enumerate(points):
            current = (float(point[0]), float(point[1]))
            for zone in avoid_zones:
                if zone_blocks_move(previous, current, zone):
                    crossed = zone
                    break
            if crossed is not None:
                cross_index = index
                break
            previous = current
        if crossed is not None:
            # 只在穿越禁行圈的局部拼接绕行，保留原 A* 路径前缀和后缀。
            # 整条路线替换成起点到终点的合成切线时，远距离切线几乎必然
            # 无法通过 _side_open，导致返回挂机点一直 avoid-zone-no-path。
            cx, cz = float(crossed["x"]), float(crossed["z"])
            safe = float(crossed["radius"]) + 0.35
            anchor_index = cross_index - 1
            anchor = ((float(points[anchor_index][0]), float(points[anchor_index][1]))
                      if anchor_index >= 0 else (sx, sz))
            rejoin: tuple[float, float] | None = None
            suffix: list[Any] = []
            seg_prev = anchor
            for seg_index in range(cross_index, len(points)):
                cur = (float(points[seg_index][0]), float(points[seg_index][1]))
                seg_dx, seg_dz = cur[0] - seg_prev[0], cur[1] - seg_prev[1]
                seg_sq = seg_dx * seg_dx + seg_dz * seg_dz
                if seg_sq > 1e-9:
                    rx, rz = seg_prev[0] - cx, seg_prev[1] - cz
                    b = 2.0 * (rx * seg_dx + rz * seg_dz)
                    c = rx * rx + rz * rz - safe * safe
                    disc = b * b - 4.0 * seg_sq * c
                    if disc >= 0.0:
                        root = math.sqrt(disc)
                        t_exit = (-b + root) / (2.0 * seg_sq)
                        t_enter = (-b - root) / (2.0 * seg_sq)
                        if (0.0 < t_exit <= 1.0 + 1e-9
                                and t_enter < t_exit - 1e-6):
                            t_exit = min(1.0, t_exit)
                            rejoin = (seg_prev[0] + seg_dx * t_exit,
                                      seg_prev[1] + seg_dz * t_exit)
                            suffix = (list(points[seg_index:]) if t_exit < 1.0 - 1e-6
                                      else list(points[seg_index + 1:]))
                            break
                seg_prev = cur
            chosen = None
            if rejoin is not None:
                for side in (1.0, -1.0):
                    detour = _detour_around_zone(anchor, rejoin, crossed, side=side)
                    if not detour:
                        continue
                    prev_point = anchor
                    valid = True
                    for cur_point in detour:
                        if blocked(prev_point, cur_point):
                            valid = False
                            break
                        if (bounds_center is not None and bounds_radius is not None
                                and math.dist(cur_point, bounds_center) > bounds_radius):
                            valid = False
                            break
                        if (math.dist(prev_point, cur_point) >= 0.8
                                and not _side_open(pm, bridge, scene_address, hero,
                                                   prev_point, cur_point)):
                            valid = False
                            break
                        prev_point = cur_point
                    if valid:
                        chosen = detour
                        break
            if chosen is not None:
                prefix = points[:max(0, anchor_index)]
                points = [*prefix, *chosen, *suffix]
                data = {}
                planned_to_goal = False
                zone_detour = True
            else:
                zone_fallback = True
            # 两侧都不可绕时保留原 A* 路线继续走，避免原地退避发呆。
    # 高速移动（坐骑/加速）时路点太短会造成“走一顿、重新规划一顿”。
    # 仍保留调用方给出的拐角约束，但让直线路段一次走得更远。
    effective_waypoint_min = float(waypoint_min)
    try:
        speed = float(move_speed or 0.0)
    except (TypeError, ValueError):
        speed = 0.0
    if math.isfinite(speed) and speed > 0:
        # 骑马后移速更高：路点间隔要跟着放大，否则每 1~2 米重新下发
        # 一次，画面上就是一卡一卡地走。
        effective_waypoint_min = max(effective_waypoint_min, min(6.0, speed * 0.55))
    queue_min_gap = max(1.5, min(5.0, speed * 0.35)) if math.isfinite(speed) and speed > 0 else 1.5
    if zone_detour:
        # 绕行段贴近禁行圈，缩小路点间隔，避免抽稀后弦切进禁行圈。
        effective_waypoint_min = min(effective_waypoint_min, 0.8)
        queue_min_gap = min(queue_min_gap, 0.8)
    waypoint: tuple[float, float, float] | None = None
    selected_index = -1
    # 保留路径中的第一个有效路点。过大的最小路点距离会跳过拐角，
    # StartMoveByPoint 直接朝后续点移动时容易撞上墙角。
    previous = (sx, sz)
    incoming: tuple[float, float] | None = None
    for index, point in enumerate(points):
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            continue
        px, pz = float(point[0]), float(point[1])
        segment = (px - previous[0], pz - previous[1])
        segment_len = math.hypot(*segment)
        if preserve_turns and incoming and segment_len > 0.01:
            cosine = (incoming[0] * segment[0] + incoming[1] * segment[1]) / (
                math.hypot(*incoming) * segment_len)
            turn_distance = math.hypot(previous[0] - sx, previous[1] - sz)
            # 接近桥头/墙角的急弯必须先在转角停一下；只按 0.4m 距离过滤
            # 会把贴身急弯跳过去，直接朝转角后的点走就会顶墙。
            # 转角点几乎就是角色脚下（<0.15m）时是网格吸附噪声，不能选。
            if cosine < 0.95 and (turn_distance > 0.4
                                  or (cosine < 0.5 and turn_distance > 0.15)):
                waypoint = (previous[0], sy, previous[1])
                selected_index = max(0, index - 1)
                if turn_distance < 1.2:
                    # 转角太近时游戏会忽略移动指令（角色原地不动）：改为沿
                    # 拐弯后的方向越过转角约 1.2m，既不会原地卡死，也保留
                    # 转角轨迹不切角。
                    ahead = min(segment_len, 1.2)
                    ux, uz = segment[0] / segment_len, segment[1] / segment_len
                    waypoint = (previous[0] + ux * ahead, sy,
                                previous[1] + uz * ahead)
                    selected_index = index
                break
        if zone_detour and blocked((sx, sz), (px, pz)):
            if math.dist(previous, (sx, sz)) >= 0.2:
                waypoint = (previous[0], sy, previous[1])
                selected_index = max(0, index - 1)
            break
        if math.hypot(px - sx, pz - sz) >= effective_waypoint_min:
            waypoint = (px, sy, pz)
            selected_index = index
            break
        if segment_len > 0.01:
            incoming = segment
            previous = (px, pz)
    if waypoint is None and isinstance(points[-1] if points else None, (list, tuple)):
        point = points[-1]
        waypoint = (float(point[0]), sy, float(point[1]))
        selected_index = len(points) - 1
    if waypoint is None:
        if points or require_path:
            return {"moved": False, "reason": "invalid-path"}
        waypoint = (endpoint[0], sy, endpoint[1])

    def is_corner(index: int) -> bool:
        if index < 0 or index + 1 >= len(points):
            return False
        point = points[index]
        prior = points[index - 1] if index else (sx, sz)
        following = points[index + 1]
        incoming = (point[0] - prior[0], point[1] - prior[1])
        outgoing = (following[0] - point[0], following[1] - point[1])
        length = math.hypot(*incoming) * math.hypot(*outgoing)
        return length > 1e-6 and sum(a * b for a, b in zip(incoming, outgoing)) / length < 0.95

    waypoint_shift = 0.0
    if (center_waypoint and wall_clearance_map == 151 and not detour_side and not zone_detour
            and not is_corner(selected_index)):
        # 客户端路线本身是对的，但常贴墙沿走；按两侧空地探测把路点
        # 向道路中心平移，避免角色一路蹭墙。
        direction_point = (sx, sz)
        if 0 < selected_index < len(points):
            try:
                prior = points[selected_index - 1]
                direction_point = (float(prior[0]), float(prior[1]))
            except (TypeError, ValueError, IndexError):
                direction_point = (sx, sz)
        centered, shift = _center_waypoint(
            pm, bridge, scene_address, hero, waypoint,
            (waypoint[0] - direction_point[0], waypoint[2] - direction_point[1]))
        inside = (bounds_center is None or bounds_radius is None
                  or math.dist((centered[0], centered[2]), bounds_center) <= bounds_radius)
        if blocked((sx, sz), (centered[0], centered[2])):
            inside = False
        if (shift and inside and _side_open(pm, bridge, scene_address, hero,
                                           (sx, sz), (centered[0], centered[2]))):
            waypoint, waypoint_shift = centered, shift
    # 同一次 A* 的后续路点已经过路径及范围检查，提前保留以便行进中衔接：
    # 1) 直线抽稀到 >=1.5m；开启 cache_turns 后保留必要的短拐点；
    # 2) cache_turns 保留过弯线路和标记；居中偏移后的急弯仍交给下一轮重规划；
    # 3) 居中后的近段逐段复核，不能凭同一偏移量推断后续也可走。
    remaining = []
    remaining_corners = []
    previous_move = (waypoint[0], waypoint[2])
    if (((strict_avoid or not zone_fallback) and blocked((sx, sz), previous_move))
            or (zone_detour and bounds_center is not None and bounds_radius is not None
                and math.dist(previous_move, bounds_center) > bounds_radius)):
        return {"moved": False, "reason": "avoid-zone-no-path", "count": 0, "floyd": 0}
    try:
        base = points[selected_index]
        prior_path = (float(base[0]), float(base[1]))
    except (TypeError, ValueError, IndexError):
        prior_path = (waypoint[0], waypoint[2])
    queue_dir: tuple[float, float] | None = None
    if 0 < selected_index < len(points):
        try:
            anchor = points[selected_index - 1]
            queue_dir = (prior_path[0] - float(anchor[0]),
                         prior_path[1] - float(anchor[1]))
        except (TypeError, ValueError, IndexError):
            queue_dir = None
    if queue_dir is None or math.hypot(*queue_dir) <= 1e-6:
        # 第一个路点没有前置路径点，用当前位置到路点的方向作为初始航向。
        queue_dir = (prior_path[0] - sx, prior_path[1] - sz)
        if math.hypot(*queue_dir) <= 1e-6:
            queue_dir = None
    for point_index in range(selected_index + 1, len(points)):
        point = points[point_index]
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            continue
        try:
            current = (float(point[0]), float(point[1]))
        except (TypeError, ValueError):
            continue
        outgoing = (current[0] - prior_path[0], current[1] - prior_path[1])
        gap = math.hypot(*outgoing)
        if gap <= 0.05:
            continue
        if queue_dir is not None:
            queue_length = math.hypot(*queue_dir)
            if queue_length > 1e-6:
                cosine = (queue_dir[0] * outgoing[0]
                          + queue_dir[1] * outgoing[1]) / (queue_length * gap)
                if cosine < 0.85 and (not cache_turns or waypoint_shift):
                    break   # 明显拐弯：拐角处重新规划，让居中重新生效
        corner = cache_turns and is_corner(point_index)
        if gap < queue_min_gap and not corner:
            continue
        if waypoint_shift:
            if corner:
                # 转角必须保留客户端原始位置，不能沿上一段的横向偏移切墙。
                break
            reach = math.dist((sx, sz), current)
            if reach > 12.0:
                break   # 居中偏移只对近段可靠，远了交给下一轮重新探测
            if queue_dir is not None:
                # 同一段路沿用居中偏移，但随距离衰减：远端回到原始路线，
                # 避免偏移后的缓存路点落在导航格之外，下一轮 A* 找不到起点。
                factor = min(1.0, max(0.0, (12.0 - reach) / 8.0))
                if factor > 0.05:
                    opx, opz = -outgoing[1] / gap, outgoing[0] / gap
                    current = (current[0] + opx * waypoint_shift * factor,
                               current[1] + opz * waypoint_shift * factor)
            if (bounds_center is not None and bounds_radius is not None
                    and math.dist(current, bounds_center) > bounds_radius):
                break
            if not _side_open(pm, bridge, scene_address, hero, previous_move, current):
                break
        if blocked(previous_move, current) or (zone_detour and (
                bounds_center is not None and bounds_radius is not None
                and math.dist(current, bounds_center) > bounds_radius)):
            break
        remaining.append((current[0], sy, current[1]))
        remaining_corners.append(bool(corner))
        prior_path = (float(point[0]), float(point[1]))
        queue_dir = outgoing
        previous_move = current
    manager = resolve_move_manager(pm, bridge, scene_address)
    if may_dispatch is not None and not may_dispatch():
        return {"moved": False, "reason": "cancelled"}
    response = bridge.hero_start_move_by_point(
        manager_address=manager,
        target=waypoint,
        timeout=8.0,
    )
    result = {
        "moved": move_command_accepted(response),
        "count": int(data.get("count") or 0),
        "floyd": int(data.get("floyd_count") or 0),
        "waypoint": waypoint,
        "remaining_waypoints": remaining,
        "remaining_corners": remaining_corners,
        "waypoint_is_corner": bool(cache_turns and is_corner(selected_index)),
        "planned_to_goal": planned_to_goal,
    }
    if direct:
        result["direct"] = True
    if not result["moved"]:
        result["reason"] = "move-inactive"
    return result
