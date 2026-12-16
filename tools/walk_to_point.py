# -*- coding: utf-8 -*-
"""把角色走到指定世界坐标（寻路驱动，按需上马）。

流程：
  1. 读渲染坐标（Transform）作为起点；
  2. 剩余距离超过攻击距离（默认 8m）时先确认坐骑状态并上马；上马失败
     或桥接版本不支持时按步行继续，不影响寻路（--mount-distance 0 关闭）；
  3. 客户端 A* 规划一次，按顺序推进路点索引（不每轮重规划：重规划会让
     障碍/拐角附近交替选出相反方向的路点，表现成原地来回走）；
  4. 路点由 ``HeroMoveControlManager.StartMoveByPoint`` 驱动；
  5. 全程占用 ``common.nav_lock``，正式面板的「范围挂机」在锁有效期内
     不会再驱动角色走回挂机点；
  6. 卡住几秒就放弃当前路线、从当前位置重新算路；同一位置反复卡住时
     带 A* 验证过的绕行点，被外部反复拉回时停止并报错。

用法：
  python tools/walk_to_point.py --pid 19948 --x 247.60 --z 453.38
"""
from __future__ import annotations

import argparse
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
    _side_open,
    find_path,
    pick_escape_point,
    reset_scene_cache,
    resolve_move_manager,
)

LOCK_OWNER = "npc_navigation"   # 与 dev_panel 自动任务一致：面板挂机会让路
LOCK_TTL = 60.0
STALL_SECONDS = 2.5             # 多久没位移算受阻（骑马原地掉头由朝向检测排除）
SKIP_WAYPOINT = 1.2             # 距路点小于该距离视为已到达并跳过
                                # （<0.5m 的目标游戏会忽略，1.2m 可走）
LOOKAHEAD_MAX = 8.0             # 一次下发最远 8m：路点太短会走走停停
PREFETCH_DISTANCE = 4.0         # 离当前目标 4m 就提前下发下一个路点
FINAL_APPROACH = 8.0            # 终点 8m 内直线可达就直接下发真实终点
MOUNT_DISTANCE = 8.0            # 剩余超过攻击距离（8m）就骑马赶路

# HeroMoveControlManager 字段（与 tools/skill_dodge.py 的实机验证一致）。
# 卡住时用来判断移动指令是否被攻击动作/攻击目标锁住，并做对应修复。
MOVE_ACTIVE_OFFSET = 16
MOVE_STATE_OFFSET = 20
MOVE_ATTACK_TARGET_OFFSET = 112
UNSTICK_INTERVAL = 0.8          # 解卡动作最小间隔（秒）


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


def plan_path(pm, bridge, scene: int, hero: int,
              start: tuple[float, float], goal: tuple[float, float]) -> list[tuple[float, float]]:
    """一次客户端 A*，使用原始网格点；目标不可达时分段逼近。

    不用 Floyd 平滑：Floyd 会把绕行拉成 20m 以上的直线，客户端网格
    认为可走，但实际地形里的树干/石头会让角色顶住不动。1m 级原始
    网格点虽然密，但每段都贴着导航网格，物理上更可靠。
    """

    def request(end: tuple[float, float]) -> list[tuple[float, float]]:
        data = find_path(pm, bridge, scene, hero, start, end)
        raw = [(float(point[0]), float(point[1])) for point in data.get("points") or []
               if isinstance(point, (list, tuple)) and len(point) >= 2]
        if len(raw) < 2:
            return []
        # A* 有时只返回角色自身所在格子，或终点停在目标外：都当失败。
        if math.dist(raw[-1], end) > 1.5:
            return []
        # 不能丢“身后”前缀：地形需要绕行时（例如先从坡上下来再折向
        # 目标），那正是合法路线；起点吸附的 1~2 个格子由 2.5m 跳过
        # 规则自然过滤。
        return raw

    path = request(goal)
    if path:
        return path
    # 换图后 A* 可能还没就绪或缓存指向旧地图：清缓存重试一次。
    reset_scene_cache(pm, scene)
    path = request(goal)
    if path:
        return path
    # 目标点可能落在不可走格：退化为朝目标方向的近点，分段逼近。
    dx, dz = goal[0] - start[0], goal[1] - start[1]
    length = math.hypot(dx, dz)
    if length < 0.1:
        return []
    for chunk_limit in (40.0, 20.0, 10.0):
        chunk = min(length - 1.0, chunk_limit)
        if chunk <= 1.0:
            continue
        end = (start[0] + dx / length * chunk, start[1] + dz / length * chunk)
        path = request(end)
        if path:
            return path
    chunk = min(length, 12.0)
    if chunk <= 0.5:
        return []
    return [(start[0] + dx / length * chunk, start[1] + dz / length * chunk)]


def _next_command_target(pm, bridge, scene: int, hero: int,
                         path: list[tuple[float, float]], base_index: int, y: float,
                         *, center: bool,
                         lookahead: float = LOOKAHEAD_MAX) -> tuple[int, tuple[float, float],
                                                   tuple[float, float, float]] | None:
    """预先算好 base_index 之后的下一个下发目标。

    在刚下发完当前路点、角色还在赶路时调用：A* 探测耗时被藏进行进时间，
    到达前直接切换目标，不会出现“走到点停下再算路”的顿挫。
    ``lookahead`` 随移速放大（骑马时一次看更远），避免高速下走走停停。
    返回 ``(路点索引, 原始路点, 下发坐标)``；没有更远路点时返回 None。
    """
    limit = base_index
    while (limit + 1 < len(path)
           and math.dist(path[limit + 1], path[base_index]) <= lookahead):
        limit += 1
    if limit <= base_index:
        return None
    chosen = -1
    candidate_index = limit
    for _ in range(3):
        if candidate_index <= base_index:
            break
        try:
            if _side_open(pm, bridge, scene, hero, path[base_index], path[candidate_index]):
                chosen = candidate_index
                break
        except Exception:  # noqa: BLE001 — 校验失败就退近一点再试
            pass
        candidate_index = max(base_index, candidate_index - 2)
    if chosen < 0:
        return None
    waypoint = path[chosen]
    target_point = (waypoint[0], y, waypoint[1])
    # 终点不居中：偏移会让角色停在离目标 1~2m 处。
    if center and chosen < len(path) - 1:
        try:
            target_point, _shift = _center_waypoint(
                pm, bridge, scene, hero, target_point,
                (waypoint[0] - path[base_index][0],
                 waypoint[1] - path[base_index][1]),
            )
        except Exception:  # noqa: BLE001 — 居中失败就用原路点
            target_point = (waypoint[0], y, waypoint[1])
    return chosen, waypoint, target_point


def walk(pm, bridge, reflection, scene: int, hero: int,
         target: tuple[float, float], args: argparse.Namespace,
         log=print, should_stop=None) -> int:
    started = time.monotonic()
    path: list[tuple[float, float]] = []
    index = 0
    issued_index = -1
    issued_target: tuple[float, float] | None = None
    # 下发移动指令时的角色位置：用来区分“压根没起步（怼墙）”和“走了一半”。
    issued_at_position: tuple[float, float] | None = None
    # 预计算的下一个目标：(路点索引, 原始路点, 下发坐标)，由上一次下发后算好。
    pending: tuple[int, tuple[float, float], tuple[float, float, float]] | None = None
    last_issue_at = 0.0
    last_progress_at = time.monotonic()
    last_position: tuple[float, float] | None = None
    last_angle: float | None = None
    turning_since: float | None = None
    best = float("inf")
    prev_loop: tuple[float, float] | None = None
    teleports = 0
    blocked = 0
    exhausted = 0
    retry_raw = False
    detour: tuple[float, float] | None = None
    detour_until = 0.0
    # 已下发但完全没有位移的脱困点：A* 可达不代表物理上能过去，
    # 一段时间内不再重复选同一个点，避免顶着同一面墙原地不动。
    failed_escapes: dict[tuple[float, float], float] = {}
    plan_count = 0
    stop_event = threading.Event()
    mount = None
    mount_next_at = 0.0
    speed = 0.0
    speed_next_at = 0.0
    last_unstick_at = 0.0

    # 切图后 DPAStarPath 实例可能变化但场景地址被复用：开局强制重解析一次，
    # 避免拿旧地图的网格规划出“A* 可达、物理上走不通”的路线（无双城城内
    # 这种连续切图后最常见）。
    try:
        reset_scene_cache(pm, scene)
    except Exception:  # noqa: BLE001
        pass

    while time.monotonic() - started < args.max_seconds:
        if should_stop is not None and should_stop():
            stop_event.set()
            log("STOPPED 已停止寻路")
            return 3
        refresh(LOCK_OWNER, ttl=LOCK_TTL, game_pid=args.pid)
        now = time.monotonic()
        if now >= speed_next_at:
            # 骑马后移速会变：路点跳过/前视距离按实际移速放大，避免高速
            # 下路径点落后于角色；切换下一个点的判定不依赖移速。
            speed_next_at = now + 2.0
            try:
                speed = float(resolve_hero_move_binding(pm, bridge).speed or 0.0)
            except Exception:  # noqa: BLE001 — 速度读不到就按步行参数
                speed = 0.0
        skip_waypoint = max(SKIP_WAYPOINT, min(4.0, speed * 0.35))
        # 什么时候切下一个点只看“离已下发目标还有多远”，与移速无关：
        # 中途骑马/加速/减速都按同一个提前量切换。
        prefetch_distance = PREFETCH_DISTANCE
        lookahead_max = max(LOOKAHEAD_MAX, min(18.0, speed * 1.5))
        player = read_player(pm, bridge, reflection, scene)
        if player.scene != scene or player.hero != hero:
            # 切图/场景重建：旧 A* 与路点全部失效，按新场景重新开始。
            scene, hero = player.scene, player.hero
            path, index, issued_index = [], 0, -1
            issued_target = None
            issued_at_position = None
            pending = None
            detour = None
            best = float("inf")
            exhausted = 0
            blocked = 0
            retry_raw = False
            failed_escapes.clear()
        pos = player.position
        current = (pos[0], pos[2])
        remaining = math.dist(current, target)
        if remaining <= args.stop_distance:
            log(f"ARRIVED rendered=({pos[0]:.2f},{pos[2]:.2f}) dist={remaining:.2f}m")
            return 0
        # 超过攻击距离就上马赶路：上马失败/版本不支持时按步行继续，
        # 不能影响寻路本身（FarmMount 内部逐 tick 确认并退避重试）。
        if (args.mount_distance > 0 and remaining > args.mount_distance
                and now >= mount_next_at):
            mount_next_at = now + 1.0
            if mount is None:
                from tools.task_mount import FarmMount
                mount = FarmMount(pm, bridge, stop_event, log)
            mount.tick(scene, hero, now)

        # 骑马掉头/急转时角色会原地转身 1~3 秒，位置不变但朝向在变：
        # 这不是被障碍卡住，不能当成停滞去侧移。
        turning = False
        try:
            angle = float(player.angle_y)
            if last_angle is not None:
                delta = abs((angle - last_angle + 180.0) % 360.0 - 180.0)
                turning = delta >= 6.0
            last_angle = angle
        except (TypeError, ValueError):
            turning = False
        if turning:
            if turning_since is None:
                turning_since = now
            elif now - turning_since > 6.0:
                # 转太久多半是被卡住原地打转，按停滞处理。
                turning = False
                turning_since = None
        else:
            turning_since = None

        if last_position is None:
            last_position = current
            last_progress_at = now
        elif math.dist(current, last_position) >= 0.4:
            last_position = current
            last_progress_at = now
            retry_raw = False

        if remaining < best - 0.3:
            best = remaining
            exhausted = 0
            blocked = 0   # 有实际进展就重置受阻计数，避免长距离累计误停
        # 用位置突变识别“被外部拉回/传送”，不要用剩余距离：A* 绕路时
        # 剩余距离本来就会暂时变大（例如先从高台下来再折向目标）。
        if prev_loop is not None:
            jump = math.dist(current, prev_loop)
            if jump > 8.0:
                teleports += 1
                log(f"  位置突变 {jump:.1f}m（连续 {teleports} 次）")
                if teleports >= 3:
                    log("STOPPED 角色被反复瞬移/拉回：仍有外部移动源在生效")
                    return 2
        prev_loop = current

        # 临近终点时不要等满 2.5s：最后几米常被网格/碰撞蹭一下，
        # 早点重算重发，画面不会在终点前杵着不动。
        stall_limit = 1.2 if remaining <= 3.0 else STALL_SECONDS
        stalled = now - last_progress_at >= stall_limit and not turning
        # 怼墙快速判定：下发目标还在 1.5m 外，角色在下发后 1.8s 内却几乎
        # 没位移（原地转身已由 turning 排除）。等满 2.5s 才处理，画面上
        # 就是顶着墙站住不动；这里提前一拍先脱困再重算。
        wall_bump = (not stalled and issued_target is not None
                     and issued_at_position is not None
                     and now - last_issue_at >= 1.8
                     and math.dist(current, issued_at_position) < 0.25
                     and math.dist(current, issued_target) > 1.5)
        if (stalled or wall_bump) and now - last_issue_at >= 1.0:
            blocked += 1
            # 下发过却没有任何位移的点记入黑名单：A* 可达但物理被顶住，
            # 下一轮脱困必须换一个方向。
            if issued_target is not None and math.dist(current, issued_target) > 1.0:
                failed_escapes[(round(issued_target[0], 1), round(issued_target[1], 1))] = now + 30.0
            # 攻击动作/攻击目标会锁住移动，此时重算路线也没用：先读状态并
            # 做一次解卡（清攻击目标、快进动作、拨回移动态），再重新规划。
            if now - last_unstick_at >= UNSTICK_INTERVAL:
                last_unstick_at = now
                try:
                    stuck_manager = resolve_move_manager(pm, bridge, scene)
                    log(f"  状态：{describe_move_state(pm, stuck_manager, hero)}")
                    unstick_movement(pm, stuck_manager, hero, log)
                except Exception as exc:  # noqa: BLE001
                    log(f"  解卡失败：{exc}")
            # 同一位置第二次卡住：A* 缓存可能还指向旧地图网格（连续切图后
            # 场景地址被复用），清掉让下一次规划重新解析。
            if blocked == 2:
                try:
                    reset_scene_cache(pm, scene)
                except Exception:  # noqa: BLE001
                    pass
            # 卡了几秒就放弃当前路线，从当前位置重新算一次 A*（新路线从
            # 最近网格点开始逐点走，不做拉直/居中，避免再次压到同一个
            # 碰撞体）。同一位置反复卡住时，再带一个 A* 验证可达的绕行点。
            last_progress_at = now   # 别让 2.5s 停滞判定马上重复触发
            path = []
            issued_index = -1
            issued_target = None
            issued_at_position = None
            pending = None
            retry_raw = True
            # 卡住由 blocked 计数限流；重置“走完整条路线”的判死计数，避免
            # 短绕行段走完就立刻触发“没有进展”而提前结束。
            exhausted = 0
            if wall_bump and not stalled:
                log(f"  疑似怼墙（1.8s 无位移，剩余 {remaining:.1f}m），先脱困再重新算路…")
            else:
                log(f"  卡住 {stall_limit:.1f}s（剩余 {remaining:.1f}m），放弃当前路线，重新算路…")
            if blocked > 1 or wall_bump:
                avoid = tuple(point for point, until in failed_escapes.items() if until > now)
                detour = pick_escape_point(pm, bridge, scene, hero, current, target, blocked,
                                           facing=getattr(player, "angle_y", None),
                                           avoid=avoid)
                detour_until = now + (6.0 if wall_bump else 8.0)
            else:
                detour = None
            if blocked >= 3:
                # 连续受阻、绕行点也走不动：直接侧向迈一小步（1.5m），打破
                # “A* 认为可走、物理被贴身碰撞体顶住”的僵局；方向按受阻
                # 次数左右交替，避免每次都往同一面墙里挤。
                length = math.hypot(target[0] - current[0], target[1] - current[1]) or 1.0
                side = 1.5 if blocked % 2 else -1.5
                micro = (
                    current[0] - (target[1] - current[1]) / length * side,
                    current[1] + (target[0] - current[0]) / length * side,
                )
                try:
                    micro_manager = resolve_move_manager(pm, bridge, scene)
                    bridge.hero_start_move_by_point(
                        manager_address=micro_manager,
                        target=(micro[0], pos[1], micro[1]),
                        timeout=8.0,
                    )
                    issued_target = micro
                    issued_at_position = current
                    last_issue_at = now
                    log(f"  连续受阻，侧向微步 {abs(side):.1f}m 尝试脱困")
                    # 这次微步是真正的脱困动作，必须让角色执行一段时间。
                    # 若继续走本轮的 A* 下发，会立刻把它覆盖成刚才顶住的
                    # 同一路点，表现就是连续受阻后仍原地不动。
                    time.sleep(0.2)
                    continue
                except Exception as exc:  # noqa: BLE001
                    log(f"  微步失败：{exc}")

        goal = target
        if detour is not None:
            if now >= detour_until or math.dist(current, detour) <= 1.5:
                detour = None
            else:
                goal = detour

        # 终点 8m 内且直线可达时直接下发真实目标（不依赖 A* 路线）：
        # A* 网格在终点附近常出现折返点（先越过目标再折回），照路点走
        # 会冲过终点好几米；直线直达还能省掉最后一次规划。
        final_approaching = detour is None and remaining <= FINAL_APPROACH
        if (final_approaching and not stalled and issued_target is not None
                and math.dist(issued_target, target) <= 0.05):
            # 已经在走向终点：等到达判定即可，不必每轮重复探测。
            pending = None
            time.sleep(0.2)
            continue
        final_direct = False
        if final_approaching:
            try:
                final_direct = _side_open(pm, bridge, scene, hero, current, target)
            except Exception:  # noqa: BLE001 — 探测失败就继续按路点走
                final_direct = False
        if final_direct:
            pending = None
            if (issued_target is None or math.dist(issued_target, target) > 0.05
                    or (stalled and now - last_issue_at >= 1.0)):
                manager = resolve_move_manager(pm, bridge, scene)
                target_point = (target[0], pos[1], target[1])
                bridge.hero_start_move_by_point(
                    manager_address=manager,
                    target=target_point,
                    timeout=8.0,
                )
                issued_index = index
                issued_target = target
                issued_at_position = current
                last_issue_at = now
                log(f"  直线走向终点 ({target[0]:.1f},{target[1]:.1f}) 剩余={remaining:.1f}m")
            time.sleep(0.2)
            continue

        if not path or index >= len(path):
            if path:
                exhausted += 1
                if exhausted > 6:
                    # 障碍和贴身碰撞体可能让一条合法路线反复停住；重新
                    # 规划并继续脱困。双击寻路只由用户停止、到达或
                    # max_seconds 截止，不能因为连续几次没走完整条路线就
                    # 永久退出。
                    log(f"  连续 {exhausted} 条路线未走完（剩余 {remaining:.1f}m），继续重新规划")
                    exhausted = 0
            path = plan_path(pm, bridge, scene, hero, current, goal)
            index = 0
            issued_index = -1
            issued_target = None
            pending = None
            last_progress_at = now
            plan_count += 1
            log(f"  plan#{plan_count} -> {len(path)} 点 剩余={remaining:.1f}m"
                  + (" [绕行]" if detour is not None else ""))
            if not path:
                # 侧移方向本身落进障碍时 A* 会返回空/原地路径：放弃这次
                # 绕行，让下一轮受阻判定换另一侧，不要反复规划同一个点。
                detour = None
                time.sleep(0.5)
                continue

        while index < len(path) and math.dist(path[index], current) <= skip_waypoint:
            index += 1
        if index >= len(path):
            if path:
                exhausted += 1
                if exhausted > 6:
                    log(f"  连续 {exhausted} 条路线未走完（剩余 {remaining:.1f}m），继续重新规划")
                    exhausted = 0
            path = []
            continue

        # 行进中提前 4m 下发下一个路点：等走到目标点停下后再规划，
        # 表现出来就是一走一顿（客户端移动指令到点即停）。
        prefetch = (issued_target is not None
                    and math.dist(current, issued_target) <= prefetch_distance)
        reissue = (index != issued_index or prefetch
                   or (stalled and now - last_issue_at >= 1.0))
        if not reissue:
            time.sleep(0.2)
            continue

        # 已经预先算好的下一个目标：直接下发，现场不再做任何探测，
        # 切换零延迟，行进轨迹是连续的。
        if prefetch and pending is not None and not stalled and pending[0] > issued_index:
            index, waypoint, pending_point = pending
            target_point = (pending_point[0], pos[1], pending_point[2])
            manager = resolve_move_manager(pm, bridge, scene)
            bridge.hero_start_move_by_point(
                manager_address=manager,
                target=target_point,
                timeout=8.0,
            )
            issued_index = index
            issued_target = (target_point[0], target_point[2])
            issued_at_position = current
            last_issue_at = now
            pending = None
            log(f"  走向路点#{index} ({waypoint[0]:.1f},{waypoint[1]:.1f}) 剩余={remaining:.1f}m")
            if not retry_raw:
                pending = _next_command_target(pm, bridge, scene, hero, path,
                                               index, pos[1], center=True,
                                               lookahead=lookahead_max)
            time.sleep(0.2)
            continue

        if retry_raw:
            # 拉直可能已把索引推到远处：退回离角色最近（2.5m 内）的原始
            # 网格点，逐点贴边走，避免再次顶到同一个碰撞体。
            nearby = [k for k, point in enumerate(path)
                      if SKIP_WAYPOINT < math.dist(point, current) <= 2.5]
            if nearby:
                index = min(nearby, key=lambda k: math.dist(path[k], current))
        else:
            # 没有预计算目标时（刚规划/上次探测失败）才在这里现场探测：
            # 向前找最远、且客户端 A* 确认直线可走的路点（最多 8m）一次下发。
            limit = index
            while limit + 1 < len(path) and math.dist(path[limit + 1], current) <= lookahead_max:
                limit += 1
            chosen = index
            candidate_index = limit
            for _ in range(3):
                if candidate_index <= index:
                    break
                try:
                    if _side_open(pm, bridge, scene, hero, current, path[candidate_index]):
                        chosen = candidate_index
                        break
                except Exception:  # noqa: BLE001 — 校验失败就退回逐点走
                    pass
                candidate_index = max(index, candidate_index - 2)
            index = chosen

        if index == issued_index and not stalled:
            # 没找到更远的路点（路线末端/校验失败）：不要重复下发同一个目标。
            time.sleep(0.2)
            continue

        waypoint = path[index]
        manager = resolve_move_manager(pm, bridge, scene)
        target_point = (waypoint[0], pos[1], waypoint[1])
        # A* 网格点常贴着路边：下发前用客户端 A* 探测两侧空地，
        # 把路点向道路中心平移，避免一路蹭墙。受阻重试时不做平移，
        # 保证下发的就是导航网格点本身；终点必须保持原坐标，否则
        # 居中偏移会让角色停在离目标 1~2m 的地方等重新规划。
        if not retry_raw and index < len(path) - 1:
            try:
                target_point, _shift = _center_waypoint(
                    pm, bridge, scene, hero, target_point,
                    (waypoint[0] - current[0], waypoint[1] - current[1]),
                )
            except Exception:  # noqa: BLE001 — 居中失败就用原路点
                target_point = (waypoint[0], pos[1], waypoint[1])
        try:
            bridge.hero_start_move_by_point(
                manager_address=manager,
                target=target_point,
                timeout=8.0,
            )
        except Exception as exc:  # noqa: BLE001 — 单次下发失败不能结束整条寻路
            log(f"  下发移动失败：{exc}")
            path = []
            issued_index = -1
            issued_target = None
            issued_at_position = None
            pending = None
            last_progress_at = now
            time.sleep(0.5)
            continue
        issued_index = index
        issued_target = (target_point[0], target_point[2])
        issued_at_position = current
        last_issue_at = now
        pending = None
        log(f"  走向路点#{index} ({waypoint[0]:.1f},{waypoint[1]:.1f}) 剩余={remaining:.1f}m")
        # 赶路期间把下一个目标也算好，到达前直接切换。
        if not retry_raw:
            pending = _next_command_target(pm, bridge, scene, hero, path,
                                           index, pos[1], center=True,
                                           lookahead=lookahead_max)
        time.sleep(0.2)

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
