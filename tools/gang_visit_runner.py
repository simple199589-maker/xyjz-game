# -*- coding: utf-8 -*-
"""帮会拜访名士任务的实机循环。

拜访任务只使用当前场景实时 NPC unit_id；离线点位只用于飞行和定位，不能
直接拿来提交任务。每次接取和提交后都回读任务栏，避免 RPC 结果不明确时重复消费。
"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any, Callable

from tools.daily_tasks import WaitForCity

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[1]
NPC_POINTS_PATH = local_root(ROOT) / "runtime" / "reports" / "all_map_npcs.json"
VISIT_TASK_IDS = frozenset(range(761101, 761106))
# 来自游戏 TaskConfigData / TaskHandlerConfigData；仅作配置 ID 回退，
# NPC 场景实体 ID 必须在到达后重新读取。
VISIT_NPC_BY_TASK = {761101: 1131201, 761102: 1131202, 761103: 1131203,
                     761104: 1131204, 761105: 1131205}
VISIT_MAP_ID = 151
MAX_VISITS = 10


def _points() -> dict[int, dict[str, Any]]:
    data = json.loads(NPC_POINTS_PATH.read_text(encoding="utf-8"))
    result: dict[int, dict[str, Any]] = {}
    for row in data.get("points") or []:
        if int(row.get("map_id") or 0) != VISIT_MAP_ID:
            continue
        config_id = int(row.get("config_id") or 0)
        position = row.get("position")
        if config_id and isinstance(position, (list, tuple)) and len(position) >= 3:
            result[config_id] = {
                "config_id": config_id,
                "position": tuple(float(v) for v in position[:3]),
                "name": str(row.get("name") or config_id),
            }
    return result


def _fields(entity: Any) -> dict[str, Any]:
    try:
        value = json.loads(str(entity["fields"]))
        return value if isinstance(value, dict) else {}
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return {}


def _find_npc(snapshot: Any, config_id: int) -> tuple[int, tuple[float, float, float] | None]:
    for entity in snapshot.entities:
        fields = _fields(entity)
        if fields.get("kind") != "NPC":
            continue
        if int(fields.get("config_id") or 0) != int(config_id):
            continue
        position = fields.get("position") or ()
        if len(position) < 3:
            continue
        return int(fields.get("unit_id") or 0), tuple(float(v) for v in position[:3])
    return 0, None


def _player_position(pm: Any, bridge: Any) -> tuple[float, float, float]:
    from tools.live_movement import resolve_hero_move_binding

    return tuple(float(v) for v in resolve_hero_move_binding(pm, bridge).position)


def _pull_near_npc(pm: Any, bridge: Any, scene: int,
                   npc_position: tuple[float, float, float], stop: Any,
                   refresh_lock: Callable[[], None]) -> tuple[float, float, float]:
    """用游戏移动入口把真身牵引到 NPC 点位附近，并确认坐标确实变化。"""
    from tools.live_pathing import resolve_move_manager

    before = _player_position(pm, bridge)
    # 目标点保留约 2.5 米交互距离，确保瞬移后仍通过游戏移动入口同步真身。
    dx, dz = before[0] - npc_position[0], before[2] - npc_position[2]
    length = math.hypot(dx, dz)
    if length < 0.05:
        # 飞行点可能与 NPC 坐标完全重合，仍发出一次有意义的短牵引。
        dx, dz, length = 1.0, 0.0, 1.0
    target = (
        npc_position[0] + dx / length * 2.5,
        before[1],
        npc_position[2] + dz / length * 2.5,
    )
    if math.dist((before[0], before[2]), (target[0], target[2])) < 0.5:
        target = (npc_position[0] - dz / length * 2.5, before[1],
                  npc_position[2] + dx / length * 2.5)
    manager = resolve_move_manager(pm, bridge, scene)
    bridge.hero_start_move_by_point(manager_address=manager, target=target, timeout=8.0)
    deadline = time.monotonic() + 8.0
    after = before
    while time.monotonic() < deadline:
        refresh_lock()
        if stop.wait(0.25):
            raise RuntimeError("已停止")
        after = _player_position(pm, bridge)
        moved = math.dist((after[0], after[2]), (before[0], before[2])) >= 0.2
        near = math.dist((after[0], after[2]), (npc_position[0], npc_position[2])) <= 6.0
        if moved and near:
            return after
    raise RuntimeError("牵引未能确认真身位移并到达 NPC 附近")


def _snapshot(pm: Any, bridge: Any, layout: Any) -> Any:
    from tools.task_live_reader import read_live_task_state

    snapshot = read_live_task_state(pm, layout)
    if not snapshot.scene_address:
        raise RuntimeError("未定位到当前场景")
    return snapshot


def _fly(pm: Any, bridge: Any, reflection: str, scene: int,
         target: tuple[float, float, float]) -> None:
    from tools.live_movement import teleport_to_coordinates

    result = teleport_to_coordinates(pm, bridge, reflection, target, scene_address=scene)
    if float(result.get("error_to_target", float("inf"))) > 2.0:
        raise RuntimeError(
            f"飞行落点未确认（偏差 {result.get('error_to_target', '未知')} 米），停止拜访任务"
        )


def _wait_npc(pm: Any, bridge: Any, layout: Any, config_id: int, stop: Any,
              attempts: int = 8) -> tuple[Any, int, tuple[float, float, float]]:
    last = None
    for _ in range(attempts):
        if stop.is_set():
            raise RuntimeError("已停止")
        last = _snapshot(pm, bridge, layout)
        unit_id, position = _find_npc(last, config_id)
        if unit_id and position:
            return last, unit_id, position
        stop.wait(0.25)
    raise RuntimeError(f"未读取到目标 NPC（配置 {config_id}）的实时实体")


def _approach_visit_npc(*, pm: Any, bridge: Any, reflection: str, layout: Any,
                        scene: int, scene_provider: Callable[[], int],
                        map_id: Callable[[], int], target_id: int,
                        position: tuple[float, float, float], stop: Any,
                        refresh_lock: Callable[[], None], log: Callable[[str], None]) -> int:
    """飞行落点稳定后牵引，再读取当前实体并检查距离。"""
    def check_context() -> None:
        if stop.is_set():
            raise RuntimeError("已停止")
        if int(scene_provider() or 0) != scene or int(map_id() or 0) != VISIT_MAP_ID:
            raise RuntimeError("场景或地图发生变化，停止拜访任务")

    check_context()
    _fly(pm, bridge, reflection, scene, position)
    log("拜访名士：飞行完成，等待 1 秒后牵引真身")
    if stop.wait(1.0):
        raise RuntimeError("已停止")
    check_context()
    refresh_lock()
    _pull_near_npc(pm, bridge, scene, position, stop, refresh_lock)
    check_context()
    log("拜访名士：牵引完成，读取目标 NPC 实体")
    snapshot, unit_id, npc_position = _wait_npc(pm, bridge, layout, target_id, stop)
    check_context()
    if int(snapshot.scene_address) != scene:
        raise RuntimeError("NPC 场景已变化，停止拜访任务")
    player = _player_position(pm, bridge)
    if math.dist((player[0], player[2]), (npc_position[0], npc_position[2])) > 6.0:
        raise RuntimeError("牵引后距离目标 NPC 过远，停止提交")
    return unit_id


def run_visit_tasks(*, pm: Any, bridge: Any, scene_provider: Callable[[], int],
                    map_id: Callable[[], int], stop: Any,
                    log: Callable[[str], None]) -> str:
    """接取并完成最多十次拜访任务；当前地图不符时挂起。"""
    if int(map_id() or 0) != VISIT_MAP_ID:
        raise WaitForCity()
    from common.nav_lock import acquire, refresh, release
    from tools.npc_dialog_config import load_npc_tasks
    from tools.task_live_reader import layout_from_reflection, read_player_tasks
    from tools.gang_task_state import read_gang_task_state, refresh_gang_task_state

    layout = layout_from_reflection(bridge.task_reflect())
    reflection = bridge.task_reflect()
    gang_reflection = bridge.reflect_class("Sining.TaskDataComponent")
    points = _points()
    catalog = load_npc_tasks()
    by_id = catalog["by_id"]
    owner = "guild_visit"
    game_pid = int(getattr(pm, "process_id", 0) or 0)
    from common.nav_lock import active
    held = active()
    if held and held.get("owner") != owner:
        raise RuntimeError(f"导航正由 {held.get('owner') or '其他任务'} 使用，拜访任务暂不启动")
    acquire(owner, ttl=30.0, game_pid=game_pid)
    def refresh_lock() -> None:
        refresh(owner, ttl=30.0, game_pid=game_pid)
    completed = 0
    component = 0
    try:
        scene = int(scene_provider() or 0)
        if not scene:
            raise RuntimeError("游戏场景未就绪，无法读取帮会任务")
        def read_gang() -> dict[str, int]:
            nonlocal component
            if int(scene_provider() or 0) != scene or int(map_id() or 0) != VISIT_MAP_ID:
                raise RuntimeError("场景或地图发生变化，请重新启动拜访任务")
            state = read_gang_task_state(pm, scene, layout, gang_reflection, component)
            component = state["component"]
            return state

        log("拜访名士：正在后台刷新帮会任务信息")
        refresh_gang_task_state(bridge=bridge, scene=scene, read_state=read_gang, wait=stop.wait)
        while completed < MAX_VISITS and not stop.is_set():
            refresh(owner, ttl=30.0, game_pid=game_pid)
            if int(map_id() or 0) != VISIT_MAP_ID:
                raise WaitForCity()
            snapshot = _snapshot(pm, bridge, layout)
            scene = int(snapshot.scene_address)
            tasks = read_player_tasks(pm, scene, by_id)
            state = read_gang()
            active_task = next((row for row in tasks if int(row.get("config_id") or 0) in VISIT_TASK_IDS), None)
            if active_task is None:
                if state["current_type"]:
                    raise RuntimeError(f"已有帮会任务进行中（类型 {state['current_type']}），请手动处理")
                if state["remaining"] == 0:
                    return f"拜访名士完成 {completed} 次；今日次数已用完"
                log(f"拜访名士：准备领取，今日剩余 {state['remaining']} 次")
                result = json.loads(bridge.gang_visit_receive(scene_address=scene))
                if result.get("dispatched") is not True:
                    raise RuntimeError("拜访任务领取请求结果不明，停止重试")
                log("拜访名士：领取请求已发送，等待任务栏确认")
                confirmed = False
                for _ in range(40):
                    if stop.wait(0.25):
                        raise RuntimeError("已停止")
                    read_gang()
                    if any(int(row.get("config_id") or 0) in VISIT_TASK_IDS
                           for row in read_player_tasks(pm, scene, by_id)):
                        confirmed = True
                        break
                if not confirmed:
                    raise RuntimeError("领取后未确认落霞山拜访任务；可能任务位于其他地图，请检查游戏，不会自动重试")
                continue

            task_id = int(active_task.get("config_id") or 0)
            meta = by_id.get(task_id) or {}
            targets = [int(v) for v in meta.get("target_ids") or []]
            target_id = (targets[-1] if targets else int(meta.get("npc_id") or 0))
            if not target_id:
                target_id = VISIT_NPC_BY_TASK.get(task_id, 0)
                if target_id:
                    log(f"拜访名士：任务 {task_id} 的配置未包含目标，使用已核对 NPC 编号 {target_id}")
            point = points.get(target_id)
            if not point:
                if not target_id:
                    raise RuntimeError(f"任务 {task_id} 无法确定目标 NPC 配置编号")
                raise RuntimeError(f"任务 {task_id} 的目标 NPC 没有预设点位（{target_id}）")
            log(f"拜访名士：任务 {task_id} 飞往 {point['name']}")
            unit_id = _approach_visit_npc(pm=pm, bridge=bridge, reflection=reflection,
                                          layout=layout, scene=scene, scene_provider=scene_provider,
                                          map_id=map_id, target_id=target_id,
                                          position=point["position"], stop=stop,
                                          refresh_lock=refresh_lock, log=log)
            raw = bridge.task_action(scene_address=scene, npc_unit_id=unit_id,
                                     mode="submit", task_config_id=task_id,
                                     server_task_id=int(active_task.get("server_task_id") or 0),
                                     reward_item_id=0)
            result = json.loads(raw or "{}")
            if result.get("dispatched") is not True:
                raise RuntimeError(f"提交任务 {task_id} 返回结果不明")
            gone = False
            for _ in range(12):
                if stop.wait(0.25):
                    raise RuntimeError("已停止")
                current = _snapshot(pm, bridge, layout)
                if not any(int(row.get("config_id") or 0) == task_id
                           for row in read_player_tasks(pm, current.scene_address, by_id)):
                    gone = True
                    break
            if not gone:
                raise RuntimeError(f"提交任务 {task_id} 未确认从任务栏消失，停止重试")
            completed += 1
            log(f"拜访名士：任务 {task_id} 已完成（{completed}/{MAX_VISITS}）")
        return f"拜访名士完成 {completed} 次"
    finally:
        release(owner, game_pid=game_pid)
