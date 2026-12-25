# -*- coding: utf-8 -*-
"""把角色走到指定世界坐标（寻路驱动，按需上马）。

流程：
  1. 读渲染坐标（Transform）作为起点；
  2. 剩余距离超过攻击距离（默认 8m）时先确认坐骑状态并上马；上马失败
     或桥接版本不支持时按步行继续，不影响寻路（--mount-distance 0 关闭）；
  3. 客户端 A* 先算候选路线，能合理绕开窄道时优先走宽路，再按顺序推进路点；
  4. 路点由 ``HeroMoveControlManager.StartMoveByPoint`` 驱动；
  5. 全程占用 ``common.nav_lock``，正式面板的「范围挂机」在锁有效期内
     不会再驱动角色走回挂机点；
  6. 卡住几秒就放弃当前路线、从当前位置重新算路；同一位置反复卡住时
     带 A* 验证过的绕行点；没有可走的出口时停在安全落脚点或报告未到达。

用法：
  python tools/walk_to_point.py --pid 19948 --x 247.60 --z 453.38
"""
from __future__ import annotations

import argparse
from collections import deque
import json
import math
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if sys.stdout is not None:      # pythonw（无控制台）下 stdout 为 None
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from app.core import address_cache
from common.nav_lock import acquire, refresh, release
from memory.session import ProcessSession
from tools._bridge_compat import ensure_bridge_compat as ensure_bridge
from tools.live_movement import read_rendered_player_binding, resolve_hero_move_binding
from tools.live_pathing import (
    _center_waypoint,
    _polyline_length,
    _segment_distance,
    _side_open,
    find_path,
    move_command_accepted,
    pick_escape_point,
    reset_scene_cache,
    resolve_move_manager,
)

LOCK_OWNER = "npc_navigation"   # 与 dev_panel 自动任务一致：面板挂机会让路
LOCK_TTL = 60.0
STALL_SECONDS = 2.5             # 多久没位移算受阻（骑马原地掉头由朝向检测排除）
WAYPOINT_ARRIVAL = 0.8         # 拐角处要实际走到路点附近才换向
LOOKAHEAD_MAX = 8.0             # 一次下发最远 8m：路点太短会走走停停
PREFETCH_DISTANCE = 4.0         # 离当前目标 4m 就提前下发下一个路点
FINAL_APPROACH = 8.0            # 终点 8m 内直线可达就直接下发真实终点
MOUNT_DISTANCE = 8.0            # 剩余超过攻击距离（8m）就骑马赶路
LOCAL_STALL_RADIUS = 5.0
MAX_LOCAL_FAILURES = 6
PROGRESS_DISTANCE = 0.35
RETREAT_RANGE = (2.5, 6.0)
WIDE_ROUTE_MIN_LENGTH = 15.0
ROAD_HALF_WIDTH = 1.5
ROAD_DETOUR_OFFSETS = (6.0, -6.0, 10.0, -10.0)

# HeroMoveControlManager 字段（与 tools/skill_dodge.py 的实机验证一致）。
# 卡住时用来判断移动指令是否被攻击动作/攻击目标锁住，并做对应修复。
MOVE_ACTIVE_OFFSET = 16
MOVE_STATE_OFFSET = 20
MOVE_ATTACK_TARGET_OFFSET = 112


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="寻路走到指定世界坐标")
    parser.add_argument("--pid", type=int, required=True, help="游戏进程 PID")
    parser.add_argument("--x", type=float, required=True, help="目标世界 X")
    parser.add_argument("--z", type=float, required=True, help="目标世界 Z")
    parser.add_argument("--map", type=int, default=151,
                        help="当前地图 ID（仅保留参数兼容，路线统一信客户端 A*）")
    parser.add_argument("--stop-distance", type=float, default=1.2)
    parser.add_argument("--max-seconds", type=float, default=300.0)
    parser.add_argument("--mount-distance", type=float, default=MOUNT_DISTANCE,
                        help="剩余距离超过该值先上马（0 表示不骑马）")
    return parser.parse_args()


def read_player(pm, bridge, reflection, scene: int = 0, timeout: float = 30.0):
    """切图/加载时 GameScene 会短暂消失，重试等待。

    传入已知的 scene 地址可跳过全进程扫描（冷启动约 5 秒）；地址失效
    （切图/场景重建）时自动退回扫描重新定位。
    """
    deadline = time.monotonic() + timeout
    while True:
        if scene:
            try:
                return read_rendered_player_binding(
                    pm, bridge, reflection, scene_address=scene)
            except RuntimeError:
                scene = 0   # 旧场景失效：退回扫描兜底
        try:
            return read_rendered_player_binding(pm, bridge, reflection)
        except RuntimeError as exc:
            if "GameScene" not in str(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(1.5)


def describe_move_state(pm, manager: int, hero: int) -> str:
    """读取移动/动作状态，卡住时写日志定位原因（只读）。"""
    from tools.mail_object_reader import _read, _read_i32, _read_i64

    parts: list[str] = []
    try:
        raw = _read(pm, manager + MOVE_ACTIVE_OFFSET, 1)
        parts.append(f"active={raw[0] if raw else '?'}")
        parts.append(f"move_state={_read_i32(pm, manager + MOVE_STATE_OFFSET)}")
        parts.append(
            f"attack_target={_read_i64(pm, manager + MOVE_ATTACK_TARGET_OFFSET)}"
        )
    except Exception:  # noqa: BLE001 — 诊断失败不影响寻路
        pass
    try:
        from tools.skill_runtime import AnimationReader

        info = AnimationReader(pm).read(hero) or {}
        parts.append(f"anim={info.get('anim_name') or '-'}")
        parts.append(f"type_state={info.get('type_state')}")
    except Exception:  # noqa: BLE001
        pass
    return " ".join(parts)


def unstick_movement(pm, manager: int, hero: int, log=print) -> None:
    """移动指令无响应时修复状态：清攻击目标、快进攻击动作、拨回移动态。

    游戏在普攻/施法动作期间会直接丢弃 ``StartMoveByPoint``；挂机/打完怪
    后切换双击寻路时最容易碰上（表现为下发点很近却 1.8s 毫无位移）。
    这里复用技能躲避已验证的写法：只写枚举/计时字段，不解引用未知指针。
    """
    from tools.mail_object_reader import (
        _read_i32,
        _read_i64,
        _read_ptr,
    )

    actions: list[str] = []
    try:
        target = _read_i64(pm, manager + MOVE_ATTACK_TARGET_OFFSET)
        if target:
            pm.write(
                manager + MOVE_ATTACK_TARGET_OFFSET,
                b"\x00" * 8,
                reason="walk_to_point: clear attack target",
            )
            actions.append("清攻击目标")
    except Exception:  # noqa: BLE001
        pass
    try:
        from tools.skill_runtime import (
            ANIM_TYPE_STATE_OFFSET,
            ANIM_WAIT_INFO_OFFSET,
            ANIM_WAIT_START_OFFSET,
            AnimationReader,
        )

        reader = AnimationReader(pm)
        info = reader.read(hero) or {}
        anim_name = str(info.get("anim_name") or "")
        attacking = int(info.get("type_state") or 0) == 5 or "attack" in anim_name.lower()
        component = reader.component(hero) if attacking else 0
        if component:
            wait = int(_read_ptr(pm, component + ANIM_WAIT_INFO_OFFSET) or 0)
            start = int(_read_i64(pm, wait + ANIM_WAIT_START_OFFSET) or 0) if wait else 0
            if wait and 0 < start < 10**14:
                # 快进本次动作的等待计时，动作立即结束、恢复可移动。
                pm.write(
                    wait + ANIM_WAIT_START_OFFSET,
                    b"\x00" * 8,
                    reason="walk_to_point: finish attack animation",
                )
                actions.append(f"快进动作({anim_name or 'attack'})")
            else:
                pm.write(
                    component + ANIM_TYPE_STATE_OFFSET,
                    b"\x00" * 4,
                    reason="walk_to_point: clear AnimTypeState",
                )
                actions.append(f"清动作状态({anim_name or '-'})")
    except Exception:  # noqa: BLE001
        pass
    if not actions:
        # 单纯撞墙时不要把旧目标恢复为 active，免得重新朝碰撞体冲。
        return
    try:
        state = _read_i32(pm, manager + MOVE_STATE_OFFSET)
        if state is not None and int(state) != 1:
            pm.write(
                manager + MOVE_STATE_OFFSET,
                (1).to_bytes(4, "little"),
                reason="walk_to_point: resume move state",
            )
            pm.write(
                manager + MOVE_ACTIVE_OFFSET,
                b"\x01",
                reason="walk_to_point: keep move active",
            )
            actions.append(f"拨回移动态({int(state)})")
    except Exception:  # noqa: BLE001
        pass
    if actions:
        log("  解卡：" + "、".join(actions))


def _path_to(pm, bridge, scene, hero, start, goal) -> list[tuple[float, float]]:
    """返回客户端原始网格点；不把吸附到很远的路线当作可达。"""
    data = find_path(pm, bridge, scene, hero, start, goal)
    points = [(float(point[0]), float(point[1])) for point in data.get("points") or []
              if isinstance(point, (list, tuple)) and len(point) >= 2]
    return points if len(points) >= 2 and math.dist(points[-1], goal) <= 1.25 else []


def _road_stations(path):
    """沿路线均匀取横截面，跳过起终点附近的必经路段。"""
    length = _polyline_length(path)
    if length < WIDE_ROUTE_MIN_LENGTH:
        return []
    stations = iter(4.0 + (length - 8.0) * i / 3 for i in range(4))
    at = next(stations, None)
    distance = 0.0
    samples = []
    for a, b in zip(path, path[1:]):
        span = math.dist(a, b)
        if not span:
            continue
        ux, uz = (b[0] - a[0]) / span, (b[1] - a[1]) / span
        while at is not None and at <= distance + span:
            along = at - distance
            samples.append(((a[0] + ux * along, a[1] + uz * along), (-uz, ux)))
            at = next(stations, None)
        distance += span
    return samples


def _prefer_wide_route(pm, bridge, scene, hero, start, goal, shortest):
    """用客户端 A* 探测道路宽度；窄路仍允许作为唯一通道。"""
    if len(shortest) < 2 or _polyline_length(shortest) < WIDE_ROUTE_MIN_LENGTH:
        return shortest
    width_cache = {}

    def is_wide(station):
        center, normal = station
        key = tuple(round(v, 2) for v in (*center, *normal))
        if key in width_cache:
            return width_cache[key]

        def flank(offset):
            return tuple(c + d * offset for c, d in zip(center, normal))

        left, right = (_side_open(pm, bridge, scene, hero, center, flank(direction * ROAD_HALF_WIDTH))
                       for direction in (-1, 1))
        # A* 也可能在宽路一侧贴墙，另一侧连着 3m 空地就可居中通过。
        wide = ((left and right) or ((left or right) and _side_open(
            pm, bridge, scene, hero, center, flank(2 * ROAD_HALF_WIDTH * (1 if right else -1)))))
        width_cache[key] = wide
        return wide

    narrow = [sample for sample in _road_stations(shortest) if not is_wide(sample)]
    if not narrow:
        return shortest
    center, normal = narrow[len(narrow) // 2]
    base_length = _polyline_length(shortest)
    length_limit = base_length + min(20.0, max(4.0, base_length * 0.30))
    best_path, best_score = shortest, (len(narrow), base_length)
    for offset in ROAD_DETOUR_OFFSETS:
        via = tuple(c + d * offset for c, d in zip(center, normal))
        if math.dist(start, via) + math.dist(via, goal) > length_limit:
            continue
        prefix = _path_to(pm, bridge, scene, hero, start, via)
        if not prefix or not is_wide((prefix[-1], normal)):
            continue
        suffix = _path_to(pm, bridge, scene, hero, prefix[-1], goal)
        if not suffix:
            continue
        join_gap = math.dist(prefix[-1], suffix[0])
        if join_gap > 1.25 or (join_gap > 0.25 and not _side_open(
                pm, bridge, scene, hero, prefix[-1], suffix[0])):
            continue
        route = prefix + (suffix[1:] if prefix[-1] == suffix[0] else suffix)
        length = _polyline_length(route)
        if length > length_limit:
            continue
        # 绕到一个宽点又折回刚才的瓶颈只是多走路，不算找到大路。
        if any(_segment_distance(center, a, b) < ROAD_HALF_WIDTH
               for a, b in zip(route, route[1:])):
            continue
        stations = _road_stations(route)
        if not stations:
            continue
        score = (sum(not is_wide(station) for station in stations), length)
        if score[0] < len(narrow) and score < best_score:
            best_path, best_score = route, score
    return best_path


def plan_path(pm, bridge, scene, hero, start, goal, *, prefer_wide=True) -> list[tuple[float, float]]:
    path = _path_to(pm, bridge, scene, hero, start, goal)
    distance = math.dist(start, goal)
    if path:
        return _prefer_wide_route(pm, bridge, scene, hero, start, goal, path) if prefer_wide else path
    if distance <= FINAL_APPROACH:
        return []
    # 远处地图网格还未就绪时仍可分段走；任何分段都必须有客户端路线。
    for limit in (40.0, 20.0, 10.0):
        span = min(limit, distance - 1.0)
        if span <= FINAL_APPROACH:
            continue
        end = tuple(a + (b - a) * span / distance for a, b in zip(start, goal))
        path = _path_to(pm, bridge, scene, hero, start, end)
        if path:
            return path
    return []


def _nearby_approach(pm, bridge, scene, hero, current, target, avoid):
    """原目标可能落进墙里；从目标周围找一个有路可走的落脚点。"""
    heading = math.atan2(current[1] - target[1], current[0] - target[0])
    for radius in (2.5, 4.0):
        for angle in (0, 90, -90, 180):
            yaw = heading + math.radians(angle)
            point = (target[0] + radius * math.cos(yaw), target[1] + radius * math.sin(yaw))
            if (math.dist(current, point) <= 1.5
                    or math.dist(current, point) >= math.dist(current, target)
                    or any(math.dist(point, old) <= 1.25 for old in avoid)):
                continue
            route = _path_to(pm, bridge, scene, hero, current, point)
            if (route and math.dist(current, route[-1]) > WAYPOINT_ARRIVAL
                    and math.dist(route[-1], target) < math.dist(current, target)):
                return route
    return []


def _repeats_blocked_leg(start, end, origin, destination) -> bool:
    if math.dist(start, origin) <= 2.0 and math.dist(end, destination) <= 1.25:
        return True
    # 退回几米再下发更远的目标，也可能正好穿过先前顶墙的位置。
    # 只拦同向窄带，允许往回走或从侧面重新进入。
    length = math.dist(origin, destination)
    span = math.dist(start, end)
    if length < 0.75 or span < 0.5:
        return False
    ux, uz = (destination[0] - origin[0]) / length, (destination[1] - origin[1]) / length
    before = (start[0] - origin[0]) * ux + (start[1] - origin[1]) * uz
    after = (end[0] - origin[0]) * ux + (end[1] - origin[1]) * uz
    if before > 0.5 or after < 0.75 or after - before < 0.88 * span:
        return False
    hit = (origin[0] + ux * 0.75, origin[1] + uz * 0.75)
    return _segment_distance(hit, start, end) <= 0.8


def walk(pm, bridge, reflection, scene: int, hero: int,
         target: tuple[float, float], args: argparse.Namespace,
         log=print, should_stop=None) -> int:
    started = time.monotonic()
    path: list[tuple[float, float]] = []
    index = 0
    issued = None
    issued_from = None
    issued_at = started
    issued_kind = ""
    progress_at = started
    best_gap = float("inf")
    last_angle = None
    turning_since = None
    last_prefetch = None
    prev_loop = None
    teleports = 0
    failures: list[tuple[float, float]] = []
    blocked_legs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    escape_points: list[tuple[float, float]] = []
    trail: deque[tuple[float, float]] = deque(maxlen=24)
    retreated_from: list[tuple[float, float]] = []
    rejoin_path = []
    approach = None
    tried_approach = False
    recovery = False
    plan_count = 0
    plan_remaining = 0.0
    stop_event = threading.Event()
    mount = None
    mount_next_at = 0.0
    speed = 0.0
    speed_next_at = 0.0

    def open_line(start, end):
        return _side_open(pm, bridge, scene, hero, start, end)

    def leg_failed(start, end):
        return any(_repeats_blocked_leg(start, end, origin, destination)
                   for origin, destination in blocked_legs)

    def issue(point, kind):
        nonlocal issued, issued_from, issued_at, issued_kind, progress_at, best_gap, last_prefetch
        if should_stop is not None and should_stop():
            return False
        try:
            manager = resolve_move_manager(pm, bridge, scene)
            response = bridge.hero_start_move_by_point(
                manager_address=manager, target=(point[0], pos[1], point[1]), timeout=8.0,
            )
            if not move_command_accepted(response):
                log("  客户端未接受移动")
                return False
        except Exception as exc:  # noqa: BLE001 — 单次下发失败不结束整条路线
            log(f"  下发移动失败：{exc}")
            return False
        progress_at = issued_at = time.monotonic()
        best_gap = math.dist(current, point)
        issued, issued_from, issued_kind = point, current, kind
        last_prefetch = current
        return True

    reset_scene_cache(pm, scene)
    while time.monotonic() - started < args.max_seconds:
        if should_stop is not None and should_stop():
            stop_event.set()
            log("STOPPED 已停止寻路")
            return 3
        refresh(LOCK_OWNER, ttl=LOCK_TTL, game_pid=args.pid)
        now = time.monotonic()
        player = read_player(pm, bridge, reflection, scene)
        if player.scene != scene or player.hero != hero:
            scene, hero = player.scene, player.hero
            reset_scene_cache(pm, scene)
            path, issued, approach, prev_loop, rejoin_path = [], None, None, None, []
            failures.clear()
            blocked_legs.clear()
            escape_points.clear()
            trail.clear()
            retreated_from.clear()
            recovery = tried_approach = False
            mount_next_at = speed_next_at = 0.0
            last_angle = turning_since = None
        pos = player.position
        current = (pos[0], pos[2])
        remaining = math.dist(current, target)
        if remaining <= args.stop_distance:
            log(f"ARRIVED rendered=({pos[0]:.2f},{pos[2]:.2f}) dist={remaining:.2f}m")
            return 0
        if approach is not None and math.dist(current, approach) <= WAYPOINT_ARRIVAL:
            log(f"NEARBY 到达附近可走点 ({pos[0]:.2f},{pos[2]:.2f})，"
                f"未到原目标，仍相距 {remaining:.1f}m")
            return 2
        if (not recovery and approach is None and args.mount_distance > 0
                and remaining > args.mount_distance and now >= mount_next_at):
            mount_next_at = now + 1.0
            if mount is None:
                from tools.task_mount import FarmMount
                mount = FarmMount(pm, bridge, stop_event, log)
            mount.tick(scene, hero, now)
        if now >= speed_next_at:
            speed_next_at = now + 2.0
            try:
                speed = float(resolve_hero_move_binding(pm, bridge).speed or 0.0)
            except Exception:  # noqa: BLE001 — 速度读不到就按步行参数
                speed = 0.0
        lookahead = max(LOOKAHEAD_MAX, min(18.0, speed * 1.5))

        # 骑马原地掉头不是撞墙，但持续转向也不能无限期延后受阻判定。
        try:
            angle = float(player.angle_y)
        except (TypeError, ValueError):
            angle = None
        turning = (angle is not None and last_angle is not None
                   and abs((angle - last_angle + 180.0) % 360.0 - 180.0) >= 6.0)
        last_angle = angle
        turning_since = (now if turning_since is None else turning_since) if turning else None
        turning = turning_since is not None and now - turning_since <= 6.0
        if prev_loop is not None and (jump := math.dist(current, prev_loop)) > 8.0:
            teleports += 1
            log(f"  位置突变 {jump:.1f}m（累计 {teleports} 次）")
            if teleports >= 3:
                log("STOPPED 角色被反复瞬移/拉回：仍有外部移动源在生效")
                return 2
            path, issued, approach, rejoin_path = [], None, None, []
            trail.clear()
        prev_loop = current
        if not trail or (issued is not None and issued_kind in ("route", "final")
                         and math.dist(current, trail[-1]) >= 0.85):
            trail.append(current)
        stall_limit = 1.2 if remaining <= 3.0 else STALL_SECONDS
        stall = False
        if issued is not None:
            gap = math.dist(current, issued)
            # 横着蹭墙或在原地来回挪也有位移，只有靠近当前路点才算进展。
            if best_gap - gap >= PROGRESS_DISTANCE:
                best_gap, progress_at = gap, now
            if gap <= WAYPOINT_ARRIVAL:
                if issued_kind == "escape":
                    path, index, plan_remaining = rejoin_path, 0, remaining
                    rejoin_path = []
                    log("  已走到脱困点，" + ("沿新角度接回路线" if path else "从当前位置重新规划"))
                else:
                    index += 1
                    if (recovery and approach is None and issued_kind == "route"
                            and not any(math.dist(current, old) <= LOCAL_STALL_RADIUS for old in failures)):
                        recovery = False
                issued = None
            else:
                stall = (not turning and (now - progress_at >= stall_limit
                         or (now - issued_at >= 1.8 and gap > 1.5
                             and math.dist(current, issued_from) < 0.25)))
                if stall:
                    blocked_legs.append((current, issued))
                    log(f"  受阻 ({current[0]:.1f},{current[1]:.1f}) → "
                        f"({issued[0]:.1f},{issued[1]:.1f})，剩余 {remaining:.1f}m")
                elif (issued_kind != "route" or recovery or index + 1 >= len(path)
                      or gap > PREFETCH_DISTANCE or math.dist(current, last_prefetch) < 0.6):
                    time.sleep(0.2)
                    continue
                else:
                    last_prefetch = current

        if (not stall and issued is None and path and index >= len(path)
                and approach is None and plan_remaining - remaining >= 5.0):
            # 长距离分段确实前进了，直接续规划；不计入墙角恢复次数。
            path = []
        if not stall and issued is None and approach is None and (not path or index >= len(path)):
            if (remaining <= FINAL_APPROACH and not leg_failed(current, target)
                    and open_line(current, target) and issue(target, "final")):
                log(f"  直线走向终点 ({target[0]:.1f},{target[1]:.1f}) 剩余={remaining:.1f}m")
                time.sleep(0.2)
                continue
            if not path:
                path = plan_path(pm, bridge, scene, hero, current, target, prefer_wide=not recovery)
                index = 0
                plan_remaining = remaining
                plan_count += 1
                log(f"  plan#{plan_count} -> {len(path)} 点 剩余={remaining:.1f}m")

        if not stall:
            first = index if issued is None else index + 1
            if issued is None:
                while first < len(path) and math.dist(current, path[first]) <= WAYPOINT_ARRIVAL:
                    first += 1
            candidate = None
            if first < len(path):
                if not recovery:
                    # 提前切换和跨越多个网格只用于直段。拐角先走到路点，
                    # 校验用实际角色位置，包含尚未走完的当前路段。
                    limit = first
                    while limit + 1 < len(path) and math.dist(current, path[limit + 1]) <= lookahead:
                        limit += 1
                    probes = 0
                    for k in range(limit, first - 1, -1):
                        end = path[k]
                        if issued is None and k == first:
                            break
                        if (leg_failed(current, end)
                                or any(_segment_distance(point, current, end) > 0.65
                                       for point in path[index if issued is not None else first:k])
                                or (issued is not None and _segment_distance(issued, current, end) > 0.65)):
                            continue
                        probes += 1
                        if open_line(current, end):
                            candidate = (k, end)
                            break
                        if probes >= 3:
                            break
                if candidate is None and issued is None:
                    end = path[first]
                    # 只有相邻原始网格段可以沿用整条路线的校验；起点吸附或
                    # 居中偏移后离原网格较远时，重新验证实际下发的路段。
                    adjacent = first > 0 and math.dist(current, path[first - 1]) <= WAYPOINT_ARRIVAL
                    if not leg_failed(current, end) and (adjacent or open_line(current, end)):
                        candidate = (first, end)
            if candidate is not None:
                k, end = candidate
                if (not recovery and issued is None and k < len(path) - 1
                        and math.dist(current, end) >= 3.0):
                    point, shift = _center_waypoint(pm, bridge, scene, hero, (end[0], pos[1], end[1]),
                                                     (end[0] - current[0], end[1] - current[1]))
                    centered = (point[0], point[2])
                    if (shift and not leg_failed(current, centered) and open_line(current, centered)
                            and open_line(centered, path[k + 1])):
                        end = centered
                if issue(end, "route"):
                    index = k
                    log(f"  走向路点#{index} ({end[0]:.1f},{end[1]:.1f}) 剩余={remaining:.1f}m")
                    time.sleep(0.2)
                    continue
            if issued is not None:
                time.sleep(0.2)
                continue

        if should_stop is not None and should_stop():
            continue
        # 没有可下发的路段，或已下发的路段受阻。脱困点走完后才重算，
        # 小幅挪动不会清掉这片区域的失败记录。
        path, issued, approach, rejoin_path = [], None, None, []
        failures.append(current)
        local_failures = sum(math.dist(current, old) <= LOCAL_STALL_RADIUS for old in failures)
        recovery = True
        no_nearby_route = not stall and remaining <= FINAL_APPROACH and local_failures >= 4
        if local_failures >= MAX_LOCAL_FAILURES or no_nearby_route:
            if not tried_approach and remaining <= FINAL_APPROACH:
                tried_approach = True
                avoid = tuple(end for origin, end in blocked_legs
                              if math.dist(current, origin) <= LOCAL_STALL_RADIUS)
                path = _nearby_approach(pm, bridge, scene, hero, current, target, avoid)
                if path:
                    approach, index = path[-1], 0
                    log(f"  原目标附近反复受阻，改走邻近点 ({approach[0]:.1f},{approach[1]:.1f})")
                    continue
            log(f"BLOCKED 附近没有可继续的路线，未到原目标，仍相距 {remaining:.1f}m")
            return 2
        if stall:
            try:
                manager = resolve_move_manager(pm, bridge, scene)
                log(f"  状态：{describe_move_state(pm, manager, hero)}")
                unstick_movement(pm, manager, hero, log)
            except Exception as exc:  # noqa: BLE001
                log(f"  解卡失败：{exc}")
        if local_failures == 2:
            reset_scene_cache(pm, scene)
        if local_failures >= 2:
            avoid = list(escape_points) + [end for origin, end in blocked_legs
                                           if math.dist(current, origin) <= LOCAL_STALL_RADIUS]
            retreat = None
            if not any(math.dist(current, old) <= LOCAL_STALL_RADIUS for old in retreated_from):
                retreat = next((point for point in reversed(trail)
                                if RETREAT_RANGE[0] <= math.dist(current, point) <= RETREAT_RANGE[1]
                                and not any(math.dist(point, old) <= 1.2 for old in avoid)
                                and not leg_failed(current, point) and open_line(current, point)), None)
            if retreat is not None and issue(retreat, "escape"):
                retreated_from.append(current)
                escape_points.append(retreat)
                log(f"  退回刚走过的路面 ({retreat[0]:.1f},{retreat[1]:.1f})，再换方向")
            else:
                first_escape = None
                for _ in range(3):
                    escape = pick_escape_point(pm, bridge, scene, hero, current, target, local_failures,
                                               facing=angle, avoid=tuple(avoid))
                    if escape is None:
                        break
                    avoid.append(escape)
                    if leg_failed(current, escape):
                        continue
                    if first_escape is None:
                        first_escape = escape
                    candidate_route = _path_to(pm, bridge, scene, hero, escape, target)
                    if candidate_route and not any(
                        leg_failed(a, b) for a, b in zip([escape] + candidate_route, candidate_route)
                    ):
                        first_escape, rejoin_path = escape, candidate_route
                        break
                if first_escape is not None and issue(first_escape, "escape"):
                    escape_points.append(first_escape)
                    log(f"  先走已验证的脱困点 ({first_escape[0]:.1f},{first_escape[1]:.1f})")
        time.sleep(0.2 if stall else 0.5)

    log("TIMEOUT")
    return 1


def main() -> int:
    args = parse_args()
    bridge, info = ensure_bridge(args.pid, wait=6)
    print(f"bridge build={info.build_id}")
    pm = ProcessSession(args.pid, allow_writes=True).open()
    try:
        reflection = bridge.task_reflect()
        # 复用面板持久化的 GameScene 地址：冷启动可跳过约 5 秒的全进程扫描。
        base = int(getattr(info, "game_assembly_base", 0) or 0)
        cached = address_cache.load_addresses(args.pid, base) or {}
        player = read_player(pm, bridge, reflection,
                             int(cached.get("scene_address") or 0))
        scene, hero = player.scene, player.hero
        if scene and int(cached.get("scene_address") or 0) != scene:
            cached["scene_address"] = scene
            address_cache.store_addresses(args.pid, base, cached)
        pos = player.position
        dist = math.hypot(pos[0] - args.x, pos[2] - args.z)
        print(f"start rendered=({pos[0]:.2f},{pos[2]:.2f}) "
              f"target=({args.x:.2f},{args.z:.2f}) dist={dist:.2f}m")
        acquire(LOCK_OWNER, ttl=LOCK_TTL, game_pid=args.pid)
        try:
            return walk(pm, bridge, reflection, scene, hero,
                        (float(args.x), float(args.z)), args)
        finally:
            release(LOCK_OWNER, game_pid=args.pid)
    finally:
        pm.close()
        bridge.close()


if __name__ == "__main__":
    raise SystemExit(main())
