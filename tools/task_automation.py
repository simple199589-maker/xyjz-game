# -*- coding: utf-8 -*-
"""自动任务（正式面板用）：接任务 / 走到任务怪 / 自动攻击 / 交任务。

从 dev 面板验证过的逻辑抽出来，供 ``FeatureSession`` 在后台线程运行：

- **自动主线**（可选）：交已完成任务 → 接可接任务 → 循环；
- 不选自动主线时只处理指定的一个任务（``task_config_id``），不接新任务；
- 怪物位置优先用场景里已加载的活怪，没有活怪才用离线刷怪点（会跳空点）；
- 导航复用共享 A*（``tools.live_pathing``）+ ``StartMoveByPoint``，并占用
  ``common.nav_lock``，避免与范围挂机互相拉回。
"""
from __future__ import annotations

import json
import math
import threading
import time
from pathlib import Path
from typing import Any, Callable

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[1]
NPC_POINTS_PATH = local_root(ROOT) / "runtime" / "reports" / "all_map_npcs.json"

ARRIVE_DISTANCE = 8.0

# 提交被拒（目标未完成/距离过远）后按递增冷却重试，避免整轮静默空转。
SUBMIT_RETRY_SECONDS = 12.0
SUBMIT_MAX_ATTEMPTS = 6
SUBMIT_COOLDOWN_SECONDS = 120.0


class TaskAutomationRunner:
    """后台线程版自动任务执行器（不依赖 Tk）。"""

    def __init__(
        self,
        *,
        pm: Any,
        bridge: Any,
        log: Callable[[str], None],
        auto_mainline: bool,
        auto_attack: bool,
        task_config_id: int = 0,
        map_id_provider: Callable[[], int] | None = None,
        on_tasks: Callable[[list[dict[str, Any]], list[int]], None] | None = None,
        poll_interval: float = 3.0,
        recover_between_targets: Callable[[Any, int, int], bool] | None = None,
        meditate_when_idle: Callable[[int, int], None] | None = None,
        on_attack: Callable[[], None] | None = None,
        on_finished: Callable[[], None] | None = None,
    ) -> None:
        self._pm = pm
        self._bridge = bridge
        self._log = log
        self._auto_mainline = bool(auto_mainline)
        self._auto_attack = bool(auto_attack)
        self._task_config_id = int(task_config_id or 0)
        self._map_id_provider = map_id_provider
        self._on_tasks = on_tasks
        self._recover_between_targets = recover_between_targets
        self._meditate_when_idle = meditate_when_idle
        self._on_attack = on_attack
        self._on_finished = on_finished
        self._poll_interval = max(1.0, float(poll_interval))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self._layout: Any = None
        self._scene = 0
        self._unit_component = 0
        self._task_component = 0
        self._map_id = 0
        self._map_id_at = 0.0
        self._npc_points: list[dict[str, Any]] | None = None
        self._monster_point_visited: dict[int, set[int]] = {}
        self._dumped = False
        from tools.task_mount import FarmMount
        # 与挂机/双击寻路共用逐 tick 确认实现：一次未确认只退避重试，
        # 不能把“本次运行不再上马”写死，否则远路会一直步行。
        self._mount = FarmMount(pm, bridge, self._stop, log)

    # ── 生命周期 ──────────────────────────────────────────────

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="xyjz-task-auto", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        if thread is not None and not thread.is_alive():
            self._thread = None

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ── 主循环 ────────────────────────────────────────────────

    def _run(self) -> None:
        from tools.npc_dialog_config import load_npc_tasks
        from tools.task_live_reader import read_player_tasks, read_task_can_get

        try:
            catalog = load_npc_tasks()
            by_id = catalog["by_id"]
        except Exception as exc:  # noqa: BLE001
            self._log(f"自动任务：任务配置读取失败（{exc}）")
            return
        unit_types = catalog.get("unit_types") or {}
        unit_names = catalog.get("npc_names") or {}

        attempted: set[tuple[int, str]] = set()
        kill_done: dict[int, bool] = {}
        logged: set[str] = set()
        submit_attempts: dict[int, int] = {}
        submit_next_at: dict[int, float] = {}
        self._log(
            "自动任务：已开启"
            + ("（自动主线）" if self._auto_mainline else "（只做当前任务）")
            + ("，自动攻击任务怪" if self._auto_attack else "")
        )
        try:
            while not self._stop.is_set():
                try:
                    snapshot = self._snapshot()
                    scene = int(snapshot.scene_address)
                    tasks = read_player_tasks(self._pm, scene, by_id)
                    can_get = set(read_task_can_get(self._pm, scene))
                    # 任务已从任务栏消失（提交成功）时清掉它的提交重试状态。
                    present = {int(task.get("config_id") or 0) for task in tasks}
                    for stale in [key for key in submit_attempts if key not in present]:
                        submit_attempts.pop(stale, None)
                        submit_next_at.pop(stale, None)
                    if not self._dumped and tasks:
                        # 第一次看到任务时自动存一份结构快照（含 GuideTarget /
                        # TaskTargetDic 对象），不用人工点诊断，也便于事后核对。
                        self._dumped = True
                        self._dump_task_snapshot(scene, by_id, can_get)
                    if self._on_tasks is not None:
                        try:
                            self._on_tasks(tasks, sorted(can_get))
                        except Exception:  # noqa: BLE001
                            pass
                    if "tasks" not in logged:
                        logged.add("tasks")
                        self._log(
                            f"自动任务：已接任务 {len(tasks)} 个，服务端可接 {len(can_get)} 个"
                        )
                    handled = False
                    selected = self._selected_tasks(tasks)
                    for task in selected:
                        config_id = int(task.get("config_id") or 0)
                        meta = by_id.get(config_id, {})
                        target_ids = [int(v) for v in (meta.get("target_ids") or [])]
                        last_target = (
                            target_ids[-1] if target_ids else int(meta.get("npc_id") or 0)
                        )
                        last_target = self._resolve_live_guide_target(task, last_target)
                        if not last_target:
                            mark = f"missing-task-config:{config_id}"
                            if mark not in logged:
                                logged.add(mark)
                                self._log(f"自动任务：任务 {config_id} 缺少配置或当前地图引导 NPC，无法自动处理")
                            continue
                        kill_targets = self._task_kill_targets(
                            config_id, by_id, unit_types, unit_names
                        )
                        target_key = (config_id, "target")
                        progress = int(task.get("progress") or 0)
                        steps = meta.get("steps") or []
                        step_required = int((steps[0] if steps else {}).get("count") or 0)
                        required = int(
                            (kill_targets[0].get("count") if kill_targets else 0)
                            or step_required
                        )
                        # 任务状态是主判定；进度打满时也直接去交（服务端状态可能稍后刷新）。
                        if task.get("finished"):
                            kill_done[config_id] = True
                            mark = f"state-done:{config_id}"
                            if mark not in logged:
                                logged.add(mark)
                                self._log(
                                    f"自动任务：{config_id} 任务状态=已完成，去交任务"
                                )
                        elif required > 0 and progress >= required:
                            kill_done[config_id] = True
                            mark = f"progress-done:{config_id}"
                            if mark not in logged:
                                logged.add(mark)
                                self._log(
                                    f"自动任务：{config_id} 进度 {progress}/{required} "
                                    "已打满，去交任务"
                                )
                        if kill_targets and not kill_done.get(config_id):
                            if target_key in attempted:
                                continue
                            walked = self._walk_to_monster(
                                snapshot, kill_targets[0], scene, by_id
                            )
                            if walked.get("found"):
                                attempted.add(target_key)
                                self._log(
                                    f"自动任务：{task.get('name') or config_id} 击杀目标 "
                                    f"{walked['name']} → 已到附近（剩余 {walked['remaining']} 米）"
                                )
                                if self._auto_attack:
                                    outcome = self._attack_task_monsters(
                                        scene,
                                        config_id,
                                        kill_targets[0]["config_id"],
                                        required=required,
                                        by_id=by_id,
                                    )
                                    kills = int(outcome.get("kills") or 0)
                                    reason = str(outcome.get("reason") or "")
                                    if reason in {"finished", "killed", "progress"}:
                                        kill_done[config_id] = True
                                        if reason == "finished":
                                            detail = "任务状态=已完成"
                                        elif reason == "progress":
                                            detail = (
                                                f"进度 {int(outcome.get('progress') or 0)}"
                                                f"/{required}"
                                            )
                                        else:
                                            detail = f"已击杀 {kills}/{required}"
                                        self._log(
                                            f"自动攻击：{walked['name']} {detail}，去交任务"
                                        )
                                    elif reason == "gone":
                                        kill_done[config_id] = True
                                        self._log(
                                            f"自动任务：{config_id} 已不在任务栏，跳过"
                                        )
                                    else:
                                        self._log(
                                            f"自动攻击：{walked['name']} 本轮击杀 "
                                            f"{kills}/{required or '?'}（{reason}），继续找怪…"
                                        )
                                        attempted.discard(target_key)
                                else:
                                    self._log("请在游戏内击杀（未开启自动攻击）")
                            else:
                                self._log(
                                    f"自动任务：{walked['name']} 的刷怪点 "
                                    f"{walked.get('point_id')} 没有活的怪，换下一个点…"
                                )
                            handled = True
                            break
                        if not kill_targets and not task.get("finished"):
                            if required > 0 and progress < required:
                                # 收集/强化/累计类任务：助手不能代做，等进度自己满。
                                mark = f"wait-progress:{config_id}"
                                if mark not in logged:
                                    logged.add(mark)
                                    self._log(
                                        f"自动任务：{config_id} 进度 {progress}/{required}，"
                                        "未打满，继续等待"
                                    )
                                continue
                            if not self._submit_ready(submit_next_at, config_id):
                                continue
                            point = self._npc_point_on_current_map(last_target)
                            if point is None:
                                key = f"skip:{config_id}"
                                if key not in logged:
                                    logged.add(key)
                                    self._log(
                                        f"自动任务：{config_id} 目标 "
                                        f"{unit_names.get(last_target, last_target)}"
                                        " 不在本地点位表里，跳过"
                                    )
                                handled = True
                                continue
                            unit_id = self._ensure_npc_nearby(
                                snapshot, last_target, point, scene
                            )
                            if not unit_id:
                                mark = f"npc-unreachable:{config_id}"
                                if mark not in logged:
                                    logged.add(mark)
                                    self._log(
                                        f"自动任务：{config_id} 暂时无法接近 "
                                        f"{unit_names.get(last_target, last_target)}，稍后重试"
                                    )
                                handled = True
                                break
                            # 对话/拜访类任务：在 NPC 身边直接提交；失败按冷却重试。
                            self._log(
                                f"自动任务：{task.get('name') or config_id} 已到 "
                                f"{unit_names.get(last_target, last_target)} 身边，"
                                "尝试对话/提交"
                            )
                            self._note_submit(
                                submit_attempts, submit_next_at, config_id, logged
                            )
                            if self._stop.is_set():
                                break
                            self._bridge.task_action(
                                scene_address=scene,
                                npc_unit_id=unit_id,
                                mode="submit",
                                task_config_id=config_id,
                                server_task_id=int(task.get("server_task_id") or 0),
                                reward_item_id=0,
                            )
                            handled = True
                            break
                        # 交任务（打怪任务用发布 NPC）
                        submit_npc = last_target
                        point = self._npc_point_on_current_map(submit_npc)
                        if point is None:
                            submit_npc = self._task_submit_npc(
                                config_id, by_id, unit_types
                            )
                            point = self._npc_point_on_current_map(submit_npc)
                        if point is None:
                            mark = f"submit-point-missing:{config_id}:{self._current_map_id()}"
                            if mark not in logged:
                                logged.add(mark)
                                self._log(
                                    f"自动任务：任务 {config_id} 已完成，但当前地图 "
                                    f"{self._current_map_id() or '未识别'} 没有提交 NPC "
                                    f"{unit_names.get(submit_npc, submit_npc)}（配置 {submit_npc}）的点位；"
                                    "请确认角色所在地图和 NPC 点位数据"
                                )
                            handled = True
                            continue
                        if not self._submit_ready(submit_next_at, config_id):
                            continue
                        unit_id = self._ensure_npc_nearby(
                            snapshot, submit_npc, point, scene
                        )
                        if not unit_id:
                            mark = f"npc-unreachable:{config_id}"
                            if mark not in logged:
                                logged.add(mark)
                                self._log(
                                    f"自动任务：{config_id} 暂时无法接近 "
                                    f"{unit_names.get(submit_npc, submit_npc)}，稍后重试"
                                )
                            handled = True
                            break
                        self._log(
                            f"自动任务：提交 {config_id} {task.get('name') or ''}（"
                            f"{unit_names.get(submit_npc, submit_npc)}）"
                            f" 状态=finished({task.get('finished')})"
                            f" 进度={progress}/{required or '?'}"
                        )
                        self._note_submit(
                            submit_attempts, submit_next_at, config_id, logged
                        )
                        if self._stop.is_set():
                            break
                        self._bridge.task_action(
                            scene_address=scene,
                            npc_unit_id=unit_id,
                            mode="submit",
                            task_config_id=config_id,
                            server_task_id=int(task.get("server_task_id") or 0),
                            reward_item_id=0,
                        )
                        handled = True
                        break
                    if self._stop.is_set():
                        break
                    if handled:
                        self._stop.wait(2.0)
                        continue
                    if self._auto_mainline:
                        accepted = self._accept_available(
                            snapshot, can_get, by_id, unit_names, attempted, scene
                        )
                        if accepted:
                            self._stop.wait(2.0)
                            continue
                    self._stop.wait(self._poll_interval)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"自动任务：{exc}")
                    self._stop.wait(self._poll_interval)
        finally:
            if self._on_finished is not None:
                self._on_finished()
            self._log("自动任务：已停止")

    def _dump_task_snapshot(
        self, scene: int, by_id: dict[int, dict[str, Any]], can_get: set[int]
    ) -> None:
        """自动保存一次任务对象结构快照（诊断用，失败不影响主流程）。"""
        try:
            from tools.task_live_reader import read_player_tasks

            rows = read_player_tasks(self._pm, scene, by_id, diagnose=True)
            payload = {
                "scene": scene,
                "map_id": self._current_map_id(),
                "can_get": sorted(can_get),
                "tasks": rows,
            }
            stamp = time.strftime("%Y%m%d_%H%M%S")
            path = local_root(ROOT) / "runtime" / "reports" / f"task_auto_dump_{stamp}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            self._log(f"自动任务：已保存任务结构快照 {path.name}")
        except Exception:  # noqa: BLE001
            pass

    def _selected_tasks(self, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """自动主线=全部任务；否则只保留指定任务（未指定则第一个未完成）。"""
        if self._auto_mainline:
            return list(tasks)
        if self._task_config_id:
            return [
                task
                for task in tasks
                if int(task.get("config_id") or 0) == int(self._task_config_id)
            ]
        for task in tasks:
            if not task.get("finished"):
                return [task]
        return list(tasks[:1])

    @staticmethod
    def _submit_ready(next_at: dict[int, float], config_id: int) -> bool:
        """该任务的提交冷却是否已结束。"""
        return time.monotonic() >= float(next_at.get(int(config_id), 0.0))

    def _note_submit(
        self,
        attempts: dict[int, int],
        next_at: dict[int, float],
        config_id: int,
        logged: set[str],
    ) -> None:
        """记录一次提交尝试并安排重试：冷却递增，连续失败超限后长冷却。"""
        config_id = int(config_id)
        count = int(attempts.get(config_id, 0)) + 1
        attempts[config_id] = count
        if count > SUBMIT_MAX_ATTEMPTS:
            delay = SUBMIT_COOLDOWN_SECONDS
            mark = f"submit-giveup:{config_id}"
            if mark not in logged:
                logged.add(mark)
                self._log(
                    f"自动任务：{config_id} 连续 {count - 1} 次提交未生效，"
                    f"暂停 {int(SUBMIT_COOLDOWN_SECONDS)} 秒后再试"
                )
        else:
            delay = SUBMIT_RETRY_SECONDS * min(count, 4)
            if count == 2:
                self._log(
                    f"自动任务：{config_id} 上次提交未生效，"
                    f"{int(delay)} 秒后重试"
                )
        next_at[config_id] = time.monotonic() + delay

    def _accept_available(
        self,
        snapshot: Any,
        can_get: set[int],
        by_id: dict[int, dict[str, Any]],
        unit_names: dict[int, str],
        attempted: set[tuple[int, str]],
        scene: int,
    ) -> bool:
        candidates: list[tuple[int, dict[str, Any]]] = []
        for config_id in can_get:
            npc_id = int((by_id.get(config_id) or {}).get("npc_id") or 0)
            point = self._npc_point_on_current_map(npc_id)
            if point is not None:
                candidates.append((config_id, point))
        candidates.sort(key=lambda item: item[0])
        for config_id, point in candidates:
            if self._stop.is_set():
                return False
            key = (config_id, "accept")
            if key in attempted:
                continue
            npc_id = int(point.get("config_id") or 0)
            unit_id = self._ensure_npc_nearby(snapshot, npc_id, point, scene)
            if not unit_id:
                continue
            if self._stop.is_set():
                return False
            attempted.add(key)
            self._log(f"自动任务：接取 {config_id} {unit_names.get(npc_id, '')}")
            self._bridge.task_action(
                scene_address=scene,
                npc_unit_id=unit_id,
                mode="accept",
                task_config_id=config_id,
                server_task_id=0,
                reward_item_id=0,
            )
            return True
        return False

    # ── 任务/点位解析 ─────────────────────────────────────────

    @staticmethod
    def _task_kill_targets(
        task_id: int,
        by_id: dict[int, dict[str, Any]],
        unit_types: dict[int, int],
        unit_names: dict[int, str],
    ) -> list[dict[str, Any]]:
        task = by_id.get(int(task_id)) or {}
        targets: list[dict[str, Any]] = []
        for step in task.get("steps") or []:
            config_id = int(step.get("target_config_id") or 0)
            if not config_id or unit_types.get(config_id) != 3:
                continue
            targets.append(
                {
                    "config_id": config_id,
                    "name": unit_names.get(config_id, str(config_id)),
                    "count": int(step.get("count") or 0),
                    "desc": step.get("desc") or "",
                }
            )
        return targets

    @staticmethod
    def _task_submit_npc(
        task_id: int,
        by_id: dict[int, dict[str, Any]],
        unit_types: dict[int, int],
    ) -> int:
        task = by_id.get(int(task_id)) or {}
        for step in reversed(task.get("steps") or []):
            config_id = int(step.get("target_config_id") or 0)
            if config_id and unit_types.get(config_id) == 2:
                return config_id
        return int(task.get("npc_id") or 0)

    def _resolve_live_guide_target(self, task: dict[str, Any], fallback: int) -> int:
        """已完成任务可用当前地图的实时引导 NPC 补全缺失配置。"""
        guide_npc = int(task.get("guide_npc_id") or 0)
        guide_map = int(task.get("guide_map_id") or 0)
        if (task.get("finished") and guide_npc and guide_map
                and guide_map == self._current_map_id()
                and self._npc_point_on_current_map(guide_npc)):
            return guide_npc
        return fallback

    def _load_npc_points(self) -> list[dict[str, Any]]:
        if self._npc_points is not None:
            return self._npc_points
        try:
            data = json.loads(NPC_POINTS_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self._log(f"自动任务：NPC 点位文件无法读取：{NPC_POINTS_PATH}（{exc}）")
            self._npc_points = []
            return self._npc_points
        self._npc_points = [
            point for point in data.get("points") or [] if isinstance(point, dict)
        ]
        return self._npc_points

    def _npc_point_on_current_map(self, npc_config_id: int) -> dict[str, Any] | None:
        map_id = self._current_map_id()
        for point in self._load_npc_points():
            if (
                int(point.get("map_id") or 0) == int(map_id)
                and int(point.get("config_id") or 0) == int(npc_config_id)
            ):
                return point
        return None

    def _current_map_id(self) -> int:
        """当前地图 ID：优先用正式会话已初始化好的地图，避免换图后仍用旧图。

        换图时同时清掉场景/单位/任务组件缓存，让下一次快照重新解析新地图，
        否则会拿着旧地图的 NPC 点位走过去（游戏里提示“没有可以交互的目标”）。
        """
        provider = self._map_id_provider
        if provider is not None:
            try:
                value = int(provider() or 0)
            except Exception:  # noqa: BLE001
                value = 0
            if value:
                if self._map_id and value != self._map_id:
                    self._log(f"自动任务：地图切换到 {value}，重新解析场景/寻路")
                    self._scene = 0
                    self._unit_component = 0
                    self._task_component = 0
                self._map_id = value
                self._map_id_at = time.monotonic()
                return value
        now = time.monotonic()
        if self._map_id and now - self._map_id_at < 5.0:
            return self._map_id
        from tools.map_init_capture import read_current_map_context

        try:
            current = read_current_map_context(
                self._pm, self._bridge.task_reflect(), scene_address=self._scene
            )
        except Exception:  # noqa: BLE001
            return 0
        if current:
            self._map_id = int(current.get("map_id") or 0)
        self._map_id_at = now
        return self._map_id

    def _snapshot(self) -> Any:
        from tools.task_live_reader import (
            layout_from_reflection,
            read_bound_task_state,
            read_live_task_state,
        )

        snapshot = None
        if self._layout is None:
            self._layout = layout_from_reflection(self._bridge.task_reflect())
        if self._scene:
            snapshot = read_bound_task_state(
                self._pm,
                self._layout,
                scene=self._scene,
                unit_component=self._unit_component,
                task_component=self._task_component,
            )
        if snapshot is None:
            snapshot = read_live_task_state(self._pm, self._layout)
            self._scene = int(snapshot.scene_address)
            self._unit_component = int(snapshot.unit_component_address)
            self._task_component = int(snapshot.task_component_address)
            self._map_id = 0
            self._map_id_at = 0.0
        if not snapshot.scene_address:
            raise RuntimeError("未定位到 GameScene，请确认角色已进入地图")
        return snapshot

    @staticmethod
    def _nearest_live_monster(
        snapshot: Any, config_id: int, current: tuple[float, float]
    ) -> tuple[float, tuple[float, float, float]] | None:
        best: tuple[float, tuple[float, float, float]] | None = None
        for entity in snapshot.entities:
            try:
                fields = json.loads(str(entity["fields"]))
            except (TypeError, ValueError):
                continue
            if fields.get("kind") != "怪物" or fields.get("is_dead"):
                continue
            if int(fields.get("config_id") or 0) != int(config_id):
                continue
            position = fields.get("position") or ()
            if len(position) < 3:
                continue
            distance = math.dist((float(position[0]), float(position[2])), current)
            if best is None or distance < best[0]:
                best = (distance, tuple(float(v) for v in position[:3]))
        return best

    @staticmethod
    def _live_monster_count(snapshot: Any) -> int:
        count = 0
        for entity in snapshot.entities:
            try:
                fields = json.loads(str(entity["fields"]))
            except (TypeError, ValueError):
                continue
            if fields.get("kind") == "怪物" and not fields.get("is_dead"):
                count += 1
        return count

    # ── 移动 ──────────────────────────────────────────────────

    def _player_position(self) -> tuple[float, float, float]:
        from tools.live_movement import resolve_hero_move_binding

        binding = resolve_hero_move_binding(self._pm, self._bridge)
        return tuple(float(value) for value in binding.position)

    def _walk_to_monster(
        self,
        snapshot: Any,
        target: dict[str, Any],
        scene: int,
        by_id: dict[int, dict[str, Any]],
    ) -> dict[str, Any]:
        from tools.monster_points import points_for

        config_id = int(target["config_id"])
        position = self._player_position()
        current = (position[0], position[2])
        live = self._nearest_live_monster(snapshot, config_id, current)
        point_id = 0
        if live is not None:
            point = live[1]
            source = f"已加载的活怪（{live[0]:.1f} 米）"
        else:
            map_id = self._current_map_id()
            points = points_for(config_id) if not map_id else points_for(config_id, map_id)
            if not points:
                all_points = points_for(config_id)
                if all_points:
                    maps = sorted({int(p["map_id"]) for p in all_points if p["map_id"]})
                    raise RuntimeError(
                        f"当前地图没有 {target['name']} 的静态刷怪点，其它地图：{maps[:6]}"
                    )
                raise RuntimeError(
                    f"没有 {target['name']} 的静态刷怪点（副本/动态刷新）"
                )
            visited = self._monster_point_visited.setdefault(config_id, set())
            candidates = [p for p in points if int(p["point_id"]) not in visited]
            if not candidates:
                visited.clear()
                candidates = points
            nearest = min(
                candidates,
                key=lambda p: math.dist((p["position"][0], p["position"][2]), current),
            )
            point = nearest["position"]
            point_id = int(nearest["point_id"])
            source = (
                f"静态刷怪点 {point_id}，"
                f"距离 {math.dist((point[0], point[2]), current):.1f} 米"
            )
        distance = math.dist((point[0], point[2]), current)
        stop = 1.5 if point_id else 3.0
        if distance > stop + 1.0:
            self._log(f"走向 {target['name']}：{source}，开始寻路…")
        remaining = self._navigate_and_wait(
            snapshot, point, stop_distance=stop,
            timeout=max(30.0, min(180.0, distance / 2.0 + 20.0)),
        )
        refreshed = self._snapshot()
        refreshed_position = self._player_position()
        live_after = self._nearest_live_monster(
            refreshed, config_id, (refreshed_position[0], refreshed_position[2])
        )
        if live_after is not None and live_after[0] > ARRIVE_DISTANCE:
            point = live_after[1]
            source = f"活怪实际位置（{live_after[0]:.1f} 米）"
            distance = math.dist(
                (point[0], point[2]), (refreshed_position[0], refreshed_position[2])
            )
            if distance > 4.0:
                self._log(f"走向 {target['name']}：{source}，开始寻路…")
            remaining = self._navigate_and_wait(
                refreshed, point, stop_distance=3.0,
                timeout=max(30.0, min(180.0, distance / 2.0 + 20.0)),
            )
            refreshed = self._snapshot()
            refreshed_position = self._player_position()
            live_after = self._nearest_live_monster(
                refreshed, config_id, (refreshed_position[0], refreshed_position[2])
            )
        found = live_after is not None and live_after[0] <= ARRIVE_DISTANCE
        if not found and live_after is None and self._live_monster_count(refreshed) == 0:
            found = remaining <= 5.0
            if found:
                source = f"{source}（未读到怪物，按点位到达）"
        if not found and point_id:
            visited = self._monster_point_visited.setdefault(config_id, set())
            visited.add(point_id)
            self._log(
                f"{target['name']} 的刷怪点 {point_id} 没有活的怪（可能刚被清/未刷新），换下一个点"
            )
        elif found:
            self._monster_point_visited.pop(config_id, None)
        return {
            "name": target["name"],
            "source": source,
            "remaining": round(remaining, 1),
            "found": found,
            "point_id": point_id,
        }

    def _navigate_and_wait(
        self,
        snapshot: Any,
        target: tuple[float, float, float],
        *,
        stop_distance: float = 6.0,
        timeout: float = 90.0,
    ) -> float:
        """沿 A* 路径顺序走到目标附近（卡住时侧向绕行）。"""
        from common.nav_lock import acquire, refresh, release
        from tools.live_pathing import find_path, resolve_move_manager
        from tools.mail_object_reader import _read_ptr

        scene = int(snapshot.scene_address)
        hero = _read_ptr(self._pm, scene + 104)
        target_xz = (float(target[0]), float(target[2]))
        deadline = time.monotonic() + timeout
        path: list[tuple[float, float]] = []
        index = 0
        issued_index = -1
        last_issue_at = time.monotonic()
        last_progress_at = time.monotonic()
        last_position: tuple[float, float] | None = None
        mount_next_at = 0.0
        last_log = 0.0
        best = float("inf")
        pulled_back = 0
        blocked = 0
        exhausted = 0
        stall_counted = False
        detour: tuple[float, float] | None = None
        detour_until = 0.0
        game_pid = int(getattr(self._pm, "process_id", 0) or 0)
        acquire("npc_navigation", ttl=30.0, game_pid=game_pid)
        try:
            while not self._stop.is_set() and time.monotonic() < deadline:
                refresh("npc_navigation", ttl=30.0, game_pid=game_pid)
                now = time.monotonic()
                position = self._player_position()
                current = (position[0], position[2])
                remaining = math.dist(current, target_xz)
                if remaining <= stop_distance:
                    return remaining
                if remaining > stop_distance and now >= mount_next_at:
                    # 远路正常寻路必骑马；结果未确认时只退避，下个 tick 再试。
                    mount_next_at = now + 1.0
                    self._mount.tick(scene, hero, now)
                if last_position is None:
                    last_position = current
                    last_progress_at = now
                elif math.dist(current, last_position) >= 0.4:
                    last_position = current
                    last_progress_at = now
                    stall_counted = False
                if remaining < best - 0.3:
                    best = remaining
                    exhausted = 0
                elif remaining > best + 3.0:
                    pulled_back += 1
                    best = remaining
                    if pulled_back >= 3:
                        raise RuntimeError(
                            "检测到角色被反复拉回（挂机或其他移动源仍在生效），已停止导航"
                        )
                stalled = now - last_progress_at >= 2.5
                if stalled and now - last_issue_at >= 1.0:
                    if not stall_counted:
                        blocked += 1
                        stall_counted = True
                        if blocked > 8:
                            raise RuntimeError(
                                f"自动寻路受阻：角色一直没有移动（剩余 {remaining:.1f} 米）"
                            )
                        dx = target_xz[0] - current[0]
                        dz = target_xz[1] - current[1]
                        length = math.hypot(dx, dz) or 1.0
                        side = 9.0 if blocked % 2 else -9.0
                        detour = (
                            current[0] - dz / length * side,
                            current[1] + dx / length * side,
                        )
                        detour_until = now + 8.0
                        exhausted = 0
                        self._log(f"前方受阻（剩余 {remaining:.1f} 米），沿侧面绕行…")
                    path = []
                goal = target_xz
                if detour is not None:
                    if now >= detour_until or math.dist(current, detour) <= 2.5:
                        detour = None
                    else:
                        goal = detour
                if not path or index >= len(path):
                    if path:
                        exhausted += 1
                        if exhausted > 6:
                            raise RuntimeError(
                                f"自动寻路没有进展（剩余 {remaining:.1f} 米），目标可能不可达"
                            )
                    path = self._plan_walk_path(scene, hero, current, goal)
                    index = 0
                    issued_index = -1
                    last_progress_at = now
                while index < len(path) and math.dist(path[index], current) <= 2.5:
                    index += 1
                if index >= len(path):
                    continue
                waypoint = path[index]
                if index != issued_index or stalled:
                    manager = resolve_move_manager(self._pm, self._bridge, scene)
                    if self._stop.is_set():
                        break
                    self._bridge.hero_start_move_by_point(
                        manager_address=manager,
                        target=(waypoint[0], position[1], waypoint[1]),
                        timeout=8.0,
                    )
                    issued_index = index
                    last_issue_at = now
                    if now - last_log >= 2.0:
                        last_log = now
                        self._log(
                            f"分段走路：路点 ({waypoint[0]:.1f}, {position[1]:.2f}, "
                            f"{waypoint[1]:.1f})，剩余 {remaining:.1f} 米"
                        )
                self._stop.wait(0.3)
        finally:
            release("npc_navigation", game_pid=game_pid)
        raise RuntimeError(f"自动寻路未到达目标（最近 {best:.1f} 米）")

    def _plan_walk_path(
        self,
        scene: int,
        hero: int,
        start_xz: tuple[float, float],
        end_xz: tuple[float, float],
    ) -> list[tuple[float, float]]:
        from tools.live_pathing import describe_path, find_path, reset_scene_cache

        def request(end: tuple[float, float]) -> list[tuple[float, float]]:
            data = find_path(self._pm, self._bridge, scene, hero, start_xz, end)
            raw = [
                (float(p[0]), float(p[1]))
                for p in data.get("points") or []
                if isinstance(p, (list, tuple)) and len(p) >= 2
            ]
            floyd = [
                (float(p[0]), float(p[1]))
                for p in data.get("floyd") or []
                if isinstance(p, (list, tuple)) and len(p) >= 2
            ]
            if len(floyd) >= 2 and math.dist(floyd[0], start_xz) <= math.dist(
                floyd[-1], start_xz
            ):
                return floyd
            return raw

        path = request(end_xz)
        if path:
            return path
        # 换图后 A* 可能还没就绪或缓存指向旧地图：清缓存重试一次。
        reset_scene_cache(self._pm, scene)
        path = request(end_xz)
        if path:
            return path
        dx = float(end_xz[0]) - float(start_xz[0])
        dz = float(end_xz[1]) - float(start_xz[1])
        length = math.hypot(dx, dz)
        if length < 0.1:
            return []
        for chunk_limit in (40.0, 20.0, 10.0):
            chunk = min(length - 1.0, chunk_limit)
            if chunk <= 1.0:
                continue
            end = (
                float(start_xz[0]) + dx / length * chunk,
                float(start_xz[1]) + dz / length * chunk,
            )
            path = request(end)
            if path:
                return path
        # A* 完全不可用（典型是换图后网格坐标不匹配）：退化为直线分段，
        # 交给游戏自身的 StartMoveByPoint 走，至少不会被卡死在原地。
        info = describe_path(self._pm, self._bridge, scene)
        self._log(f"A* 无路径（{start_xz} → {end_xz}），网格信息：{info}，改用直线分段靠近")
        chunk = min(length, 12.0)
        return [(float(start_xz[0]) + dx / length * chunk,
                 float(start_xz[1]) + dz / length * chunk)]

    def _ensure_npc_nearby(
        self,
        snapshot: Any,
        npc_config_id: int,
        point: dict[str, Any],
        scene: int,
    ) -> int:
        """走到 NPC 身边（服务器要求很近才允许交互/提交，必须 ≤6 米）。"""
        unit_id, npc_position = self._find_live_npc(snapshot, npc_config_id)
        if unit_id and npc_position:
            position = self._player_position()
            distance = math.dist(
                (npc_position[0], npc_position[2]), (position[0], position[2])
            )
            if distance <= 6.0:
                return unit_id
        target = tuple(float(v) for v in point.get("position") or ())
        if len(target) != 3:
            return 0
        self._log(f"走向 NPC（配置 {npc_config_id}）")
        self._navigate_and_wait(snapshot, target, stop_distance=2.0)
        # 固定点位可能只是 NPC 附近：再按活 NPC 位置贴近，直到 5 米内。
        for _ in range(3):
            refreshed = self._snapshot()
            unit_id, npc_position = self._find_live_npc(refreshed, npc_config_id)
            if not unit_id or not npc_position:
                return 0
            position = self._player_position()
            distance = math.dist(
                (npc_position[0], npc_position[2]), (position[0], position[2])
            )
            if distance <= 5.0:
                return unit_id
            self._navigate_and_wait(
                refreshed,
                npc_position,
                stop_distance=4.0,
                timeout=max(20.0, distance / 2.0 + 10.0),
            )
        refreshed = self._snapshot()
        unit_id, npc_position = self._find_live_npc(refreshed, npc_config_id)
        if not unit_id or not npc_position:
            return 0
        position = self._player_position()
        distance = math.dist(
            (npc_position[0], npc_position[2]), (position[0], position[2])
        )
        if distance > 6.0:
            self._log(
                f"NPC（配置 {npc_config_id}）仍有 {distance:.1f} 米，距离过远暂不交互"
            )
            return 0
        return unit_id

    @staticmethod
    def _find_live_npc(
        snapshot: Any, config_id: int
    ) -> tuple[int, tuple[float, float, float] | None]:
        for row in snapshot.entities:
            fields = json.loads(str(row["fields"]))
            if fields.get("kind") != "NPC":
                continue
            if int(fields.get("config_id") or 0) != int(config_id):
                continue
            position = fields.get("position")
            coords = tuple(float(v) for v in position) if position else None
            return int(fields.get("unit_id") or 0), coords
        return 0, None

    # ── 攻击 ──────────────────────────────────────────────────

    def _attack_task_monsters(
        self,
        scene: int,
        task_config_id: int,
        monster_config_id: int,
        *,
        required: int = 0,
        by_id: dict[int, dict[str, Any]],
        seconds: float = 180.0,
    ) -> dict[str, Any]:
        """自动选中并普攻任务怪。

        完成判定优先级：``TaskFinishState``（游戏状态）→ 任务进度打满 →
        本次击杀数兜底。返回 ``{"attacks","kills","reason","progress"}``。
        """
        from tools.live_combat import (
            current_attack_range,
            read_unit_health,
            select_and_attack,
        )
        from tools.mail_object_reader import _read_ptr
        from tools.task_live_reader import read_player_tasks

        hero = _read_ptr(self._pm, scene + 104)
        range_value, range_label = current_attack_range(
            self._pm, self._bridge, scene, hero
        )
        deadline = time.monotonic() + seconds
        last_check = 0.0
        attacks = 0
        idle_rounds = 0
        killed_units: set[int] = set()
        last_progress = 0
        previous_target = 0
        reason = "timeout"
        while not self._stop.is_set() and time.monotonic() < deadline:
            now = time.monotonic()
            if now - last_check >= 2.0:
                last_check = now
                try:
                    rows = read_player_tasks(self._pm, scene, by_id)
                except Exception:  # noqa: BLE001
                    rows = []
                row = next(
                    (
                        item
                        for item in rows
                        if int(item.get("config_id") or 0) == int(task_config_id)
                    ),
                    None,
                )
                if row is None:
                    reason = "gone"
                    break
                if row.get("finished"):
                    reason = "finished"
                    break
                last_progress = max(last_progress, int(row.get("progress") or 0))
                if required > 0 and last_progress >= required:
                    reason = "progress"
                    break
            snapshot = self._snapshot()
            if self._stop.is_set():
                break
            if (self._recover_between_targets is not None
                    and self._recover_between_targets(snapshot, hero, previous_target)):
                previous_target = 0
                self._stop.wait(0.8)
                continue
            position = self._player_position()
            current = (position[0], position[2])
            target = None
            for entity in snapshot.entities:
                try:
                    fields = json.loads(str(entity["fields"]))
                except (TypeError, ValueError):
                    continue
                if fields.get("kind") != "怪物" or fields.get("is_dead"):
                    continue
                if int(fields.get("config_id") or 0) != int(monster_config_id):
                    continue
                pos = fields.get("position") or ()
                if len(pos) < 3:
                    continue
                unit_id = int(fields.get("unit_id") or 0)
                if unit_id in killed_units:
                    continue
                distance = math.dist((float(pos[0]), float(pos[2])), current)
                if distance > 25.0:
                    continue
                if target is None or distance < target[0]:
                    target = (
                        distance,
                        int(str(fields.get("unit_address") or "0"), 0),
                        unit_id,
                        tuple(float(v) for v in pos[:3]),
                        str(fields.get("name") or monster_config_id),
                    )
            if target is None:
                if not self._stop.is_set() and self._meditate_when_idle is not None:
                    self._meditate_when_idle(scene, hero)
                reason = "empty"
                break
            distance, unit_address, unit_id, pos, name = target
            if distance > range_value:
                try:
                    self._navigate_and_wait(
                        snapshot,
                        pos,
                        stop_distance=max(1.5, range_value - 1.0),
                        timeout=max(15.0, distance / 2.0 + 10.0),
                    )
                except Exception as exc:  # noqa: BLE001
                    self._log(f"自动攻击：接近 {name} 失败（{exc}）")
                continue
            if self._stop.is_set():
                break
            try:
                result = select_and_attack(
                    self._pm,
                    self._bridge,
                    scene,
                    hero,
                    unit_address,
                    distance=distance,
                    range_value=range_value,
                    range_label=range_label,
                    force_attack=True,
                )
            except Exception as exc:  # noqa: BLE001
                self._log(f"自动攻击：{name} 失败（{exc}）")
                self._stop.wait(1.0)
                continue
            if not result.get("attacked"):
                idle_rounds += 1
                if idle_rounds % 10 == 1:
                    self._log(
                        f"自动攻击：{name} 距离 {distance:.1f} 米"
                        f"（{range_label} 范围 {range_value:.1f} 米）未出手，"
                        f"目标锁定={result.get('target_ok')}"
                    )
                self._stop.wait(0.8)
                continue
            if self._on_attack is not None:
                self._on_attack()
            attacks += 1
            previous_target = unit_id
            idle_rounds = 0
            self._stop.wait(1.4)
            health = read_unit_health(self._pm, unit_address)
            if health is not None and health[0] <= 0:
                killed_units.add(unit_id)
                if required > 0 and len(killed_units) >= required:
                    reason = "killed"
                    self._log(
                        f"自动攻击：{name} 已击杀 {len(killed_units)}/{required}，目标达成"
                    )
                    break
            if attacks % 5 == 1:
                self._log(
                    f"自动攻击：{name} 距离 {distance:.1f} 米"
                    f"（{range_label} 范围 {range_value:.1f} 米），"
                    f"已击杀 {len(killed_units)}/{required or '?'}，出手 {attacks} 次"
                )
        if self._stop.is_set():
            reason = "stopped"
        return {
            "attacks": attacks,
            "kills": len(killed_units),
            "reason": reason,
            "progress": last_progress,
        }
