# -*- coding: utf-8 -*-
"""正式会话：每个游戏 PID 一个 FeatureSession + 实时状态机。

- 坐标每 0.25s 刷新并独立推送 position 事件，角色/地图/速度/视高每 1s 刷新；连续失败自动退避到 5s。
- 地图/角色/镜头对象使用缓存绑定，只有失效或切图才重新定位，禁止每秒全进程扫描。
- 切图用坐标大跳变（≥80m）作为廉价信号：立即失效地图缓存并请求重定位，避免
  等旧场景内存被 GC 复用才触发慢速重扫。用户主动瞬移在 3s 宽限期内不触发。
- 写操作按 position / camera / speed 资源串行化；后台线程只通过 events 队列发事件。
"""
from __future__ import annotations

import json
import logging
import math
import os
import queue
import random
import re
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from functools import lru_cache, partial
from typing import Any, Callable, Iterable, Literal
from uuid import uuid4

from app.core import address_cache
from app.core.build_profile import verbose_diagnostics
from app.core.farm_target_value import FarmTargetValues, TargetValue
from app.core.logging import disk_log, disk_log_exception
from app.core.npc_data import load_npc_catalog
from app.core.speed_control import SpeedBaseline, apply_move_speed, read_current_speed
from app.core.winutil import set_window_title_for_pid
from tools.avoid_zones import position_in_zones, zone_blocks_move, zones_for_map
from tools.live_camera import CameraBinding, read_camera_binding, read_camera_view_at, set_camera_height_only, set_camera_view
from tools.live_movement import HeroMoveBinding, drift_forward, teleport_to_coordinates
from tools.line_switch import DEFAULT_LINE_MIN, DEFAULT_LINE_MAX, LineSwitch
from tools.scene_search import SEARCH_LOOKAHEAD
from tools.mail_object_reader import (
    _class_instances,
    _read_i32,
    _read_managed_string,
    _read_ptr,
    remember_object,
    scan_in_progress,
)
from tools.map_init_capture import (
    discover_class_address,
    find_map_component_by_scene,
    find_registered_map_component,
    read_current_map_context,
    read_map_component_cheap,
)
from tools.task_live_reader import _find_game_scene, _valid_game_scene, layout_from_reflection

MAX_HISTORY = 5
POSITION_INTERVAL = 0.25
SLOW_INTERVAL = 1.0
MAX_INTERVAL = 5.0
SCAN_COOLDOWN = 5.0
TRANSITION_SECONDS = 3.0
MAP_JUMP_DISTANCE = 80.0
TELEPORT_GRACE_SECONDS = 3.0
FORWARD_MIN = 0.5
FORWARD_MAX = 50.0
HEIGHT_MIN = 10.0
HEIGHT_MAX = 100.0
CAMERA_DISTANCE_MIN = 1.0
CAMERA_DISTANCE_MAX = 1000.0
SPEED_MIN = 1.0
SPEED_MAX = 20.0
FARM_DAMAGE_TIMEOUT = 3.0
FARM_SKIP_SECONDS = 6.0
# 客户端会按角色位置裁剪场景单位。走出导航格再吸附、绕障或短暂卡顿时，
# 目标可能只丢一两秒；这段时间继续沿最后一次真实坐标追，不能立刻掉头
# 返程。超过该窗口仍未重新看到目标，才交还巡逻/返程流程。
FARM_TARGET_SNAPSHOT_GRACE = 4.0
FARM_ATTACK_INTERVAL = 1.6
FARM_IDLE_APPROACH_GRACE = 0.75
FARM_CHASE_NO_CLOSER = 4.0
FARM_CHASE_MAX_SECONDS = 12.0
# 巡图首击附近，客户端会在导航终点前约半米停步。
FARM_PATROL_OPEN_PATH_MARGIN = 0.8
FARM_PURSUIT_TERMINAL_NEAR = 0.8
FARM_PURSUIT_TERMINAL_STALL = 0.4
FARM_ATTACK_CORRECTION_STALL = 1.2
FARM_ATTACK_CORRECTION_LIMIT = 2.5
FARM_ELITE_MODES = ("ignore", "avoid", "fight")
FARM_HEAL_DEFAULT_THRESHOLD = 50.0
# 刚结束攻击/技能或仍处于动作中时 OpenSit 会拒绝或被立刻打断；
# 先等角色回到空闲，再请求打坐。
FARM_MEDITATION_SETTLE_SECONDS = 0.6
FARM_MEDITATION_RETRY_SECONDS = 2.0
FARM_MEDITATION_STALL_RETRY_SECONDS = 8.0
FARM_ELITE_HP = 100_000
FARM_DODGE_STEP = 7.0
FARM_MOVE_INTERVAL = 1.5
# 离规划路点多近就切下一个点：按固定距离判定，与移速无关，
# 中途上马/加速/减速都能按同一提前量切换。
FARM_WAYPOINT_ADVANCE_DISTANCE = 2.0
# 赶路时提前下发下一个队列路点的距离：骑马速度下一到 2m 才切换会让
# 客户端每段都停一下，提前量放大后整段连续跑。
FARM_WAYPOINT_PREFETCH_DISTANCE = 4.5
# 没怪赶路（返程/复活回挂机点/地图找门）按正常寻路处理：超过该距离才骑马，
# 不再套用攻击距离。近距离（<12m）步行，避免上马读条拖慢赶路。
FARM_MOUNT_JOURNEY_DISTANCE = 12.0
# 范围挂机游走：超过 20m 的簇间赶路就上马；短距离步行，减少上下马读条。
FARM_MOUNT_WANDER_DISTANCE = 20.0
FARM_CLUSTER_STALL_SECONDS = 9.0
FARM_CLUSTER_PROGRESS_DISTANCE = 2.0
# 同一簇短时间内又把角色带到走不动的位置（例如营地桌凳/人群堵住）：记为反复卡点，
# 先临时跳过，别下一圈立刻又回来原地磨。
FARM_CLUSTER_STALL_REPEAT_SECONDS = 300.0
# 不可达只做短暂降权：原来 600 秒太长，一旦几个簇被误判就会长时间只守当前簇。
# 冷却到点后仍会重新尝试；全部簇都在冷却时按下个间隔复探最早解锁的那个。
FARM_CLUSTER_UNREACHABLE_SECONDS = 120.0
FARM_CLUSTER_REPROBE_SECONDS = 30.0
FARM_MOUNT_TICK_INTERVAL = 1.0
FARM_MOUNT_SPRINT_MIN_RUNWAY = 14.0
# 巡图赶路去下一簇时，只接“顺路”的指定怪：怪离玩家→簇心的连线超过
# 这段距离就不追。以前只要在 30m 前视里就往旁边拐，追不到又要掉头回来，
# 画面就是边走边犹豫。
FARM_ROUTE_CORRIDOR_DETOUR = 12.0
FARM_ROUTE_NEARBY_APPROACH = 3.0  # 射程外只需走几步的怪也算路遇。
# 巡图途中按 SEARCH_LOOKAHEAD 半径接怪，临时战斗圈以玩家与怪的中点为圆心。
# 圈半径若只取一半（15m），30m 边缘的怪和角色正好贴在圈边，谁稍微移动
# 就会触发越界/没有路径；按一半再留 3m 余量，保证搜索半径内的目标都能
# 稳定接战。
FARM_ROUTE_ENCOUNTER_LEASH_MARGIN = 3.0
# 定时切线：到点就切，只避开“正在打这只怪”，打完再切。默认两小时一次，
# 面板「切线间隔(分钟)」可调。
FARM_LINE_SWITCH_INTERVAL = 7200.0
# 自动反击：只反击正在攻击自己的玩家，且他必须已经进入我的攻击范围；
# 对方走远/自己走远（>30m）、对方离开当前场景或切图就清空计数，
# 不为反击满地图追人——主要工作还是打怪。
COUNTER_ATTACK_RESET_DISTANCE = 30.0
COUNTER_ATTACK_ENGAGE_TIMEOUT = 20.0
COUNTER_RECORD_INTERVAL = 0.25
# 自动拾取地面掉落盒（死亡背包/队伍共享盒）：走近客户端会自动进包，不需要点击。
FARM_LOOT_DROP_DISTANCE = 60.0
# 进入这个距离后直接调用游戏拾取函数，不依赖 F 快捷键状态。
FARM_LOOT_STOP_DISTANCE = 1.0
FARM_LOOT_PICK_INTERVAL = 0.8
FARM_LOOT_HOLD_SECONDS = 20.0
FARM_LOOT_SKIP_SECONDS = 60.0
# 仅将已确认骑乘、最近一秒确实前进至少一米视为正在离开；请求上马不算。
COUNTER_TRAVEL_PROGRESS_DISTANCE = 1.0
COUNTER_TRAVEL_PROGRESS_SECONDS = 1.0
# 监测避让：名单/内置监测的人提问停手后，来人离开且这么久没有新提问就自动恢复攻击。
WATCH_GUARD_RESUME_SECONDS = 60.0
_PLACEHOLDER_MAP_RE = re.compile(r"^地图\d+$")
def _snapshot_process_resource(psutil, pid: int) -> dict[str, Any]:
    """Read process counters for occasional diagnostic snapshots."""
    try:
        process = psutil.Process(int(pid))
        with process.oneshot():
            memory = process.memory_info()
            return {'pid': int(pid), 'created_at': process.create_time(),
                    'rss_mb': round(memory.rss / 1048576, 1),
                    'private_mb': round(getattr(memory, 'private', memory.rss) / 1048576, 1),
                    'handles': process.num_handles(), 'threads': process.num_threads()}
    except (psutil.Error, OSError) as exc:
        return {'pid': int(pid), 'unavailable': type(exc).__name__}


@lru_cache(maxsize=1)
def _farm_skill_catalog() -> Any:
    from tools.skill_catalog import SkillCatalog
    return SkillCatalog.load()


@lru_cache(maxsize=32)
def _farm_boss_config_ids(map_id: int) -> frozenset[int]:
    """Reuse the map-specific boss catalog used by the in-game boss tracker."""
    try:
        from tools.boss_live_tracker import load_bosses
        from tools.guaji_items import is_guaji_unit_config

        return frozenset(int(row["config_id"]) for row in load_bosses(map_id)
                         if row.get("config_id") and not is_guaji_unit_config(row["config_id"]))
    except (OSError, ValueError, TypeError, KeyError):
        return frozenset()


def _cluster_centers(points: list[tuple[float, float, float]],
                     radius: float) -> list[tuple[list[float], int]]:
    """把一片区域内的同类怪位置聚成簇，返回 ``(簇中心, 成员数)``。

    成员数用于累计密度：同一片一次看到 4 只怪比只看到 1 只更可信，
    游走时优先去这种密集点。
    """
    clusters: list[list[tuple[float, float, float]]] = []
    for point in points:
        for cluster in clusters:
            if any(math.hypot(point[0] - other[0], point[2] - other[2]) <= radius
                   for other in cluster):
                cluster.append(point)
                break
        else:
            clusters.append([point])
    return [([sum(p[0] for p in c) / len(c),
              sum(p[1] for p in c) / len(c),
              sum(p[2] for p in c) / len(c)], len(c)) for c in clusters]


class SessionPhase(str, Enum):
    INJECTING = "INJECTING"
    WAITING_ROLE = "WAITING_ROLE"
    INITIALIZING = "INITIALIZING"
    READY = "READY"
    TRANSITION = "TRANSITION"
    STALE = "STALE"
    CLOSING = "CLOSING"


@dataclass(frozen=True)
class LiveSnapshot:
    pid: int
    phase: SessionPhase
    role_name: str | None
    map_id: int | None
    map_name: str | None
    position: tuple[float, float, float] | None
    speed: float | None
    camera_height: float | None
    camera_distance: float | None
    stale_fields: frozenset[str]
    updated_at: float
    speed_baseline: float | None
    speed_target: float | None
    camera_baseline: float | None
    camera_target: float | None
    camera_distance_baseline: float | None
    camera_distance_target: float | None
    history_depth: int
    map_resource: str = ""


def _read_utf16(pm: Any, pointer: int) -> str:
    """直读 IL2CPP managed string（UTF-16LE），不做 gb18030 修复。"""
    if pointer < 0x10000:
        return ""
    length = _read_i32(pm, pointer + 0x10)
    if length is None or not 0 <= length <= 256:
        return ""
    try:
        raw = bytes(pm.read_bytes(int(pointer + 0x14), length * 2))
    except Exception:
        return ""
    if len(raw) != length * 2:
        return ""
    value = raw.decode("utf-16le", errors="replace").strip()
    if any(ord(char) < 0x20 and char not in "\t\n\r" for char in value):
        return ""
    return value


def _valid_role_name(name: str) -> bool:
    """严格校验候选角色名；未经验证的名称不得冒充真实角色名。"""
    text = str(name).strip()
    if not (2 <= len(text) <= 32) or "\ufffd" in text:
        return False
    if _PLACEHOLDER_MAP_RE.fullmatch(text):
        return False
    for char in text:
        if "\u4e00" <= char <= "\u9fff":
            continue
        if char.isascii() and (char.isalnum() or char in " _-"):
            continue
        return False
    return True
class _FarmDodgePriority(Exception):
    """A dodge became active before a farm command could be issued."""


class FeatureSession:
    """单个游戏 PID 的正式会话：注入、初始化、实时状态与写操作。"""

    def __init__(self, pid: int, *, events: queue.Queue | None = None) -> None:
        self.pid = int(pid)
        from app.core.pk_assist import PkAssist
        self.pk_assist = PkAssist(self)
        self.events: queue.Queue[tuple[str, Any]] = events or queue.Queue()
        self._state_lock = threading.RLock()
        self._position_lock = threading.Lock()
        self._camera_lock = threading.Lock()
        self._speed_lock = threading.Lock()
        self._points_lock = threading.Lock()
        # 同一角色的挂机出售与背包出售互斥。
        self._bag_operation_lock = threading.Lock()
        self._task_lock = threading.Lock()
        self._ops: queue.Queue[tuple[str, str, Callable[[], dict[str, Any]]]] = queue.Queue()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._line_worker: threading.Thread | None = None

        self._phase = SessionPhase.INJECTING
        self._role_name: str | None = None
        self._role_candidate: str | None = None
        self._window_title: str | None = None
        self._window_title_retry_at = 0.0
        self._map_id: int | None = None
        self._map_name: str | None = None
        self._position: tuple[float, float, float] | None = None
        self._position_sample_at = 0.0
        self._position_sample_scene = 0
        self._speed: float | None = None
        self._camera_height: float | None = None
        self._camera_distance: float | None = None
        self._stale_fields: frozenset[str] = frozenset()
        self._updated_at = 0.0

        self._speed_baseline: float | None = None
        self._speed_target: float | None = None
        self._dungeon_speed_owned = False
        self._speed_state = SpeedBaseline()
        self._camera_baseline: float | None = None
        self._camera_target: float | None = None
        self._camera_distance_baseline: float | None = None
        self._camera_distance_target: float | None = None
        self._restore: deque[tuple[float, float, float]] = deque(maxlen=MAX_HISTORY)
        self._death_positions: deque[tuple[float, float, float]] = deque(maxlen=MAX_HISTORY)

        # 运行时绑定（缓存，避免每秒全进程扫描）
        self._pm: Any = None
        self._bridge: Any = None
        self._bridge_info: Any = None
        self._task_reflection: str | None = None
        self._flight_reflection: str | None = None
        self._task_layout: Any = None
        self._farm_owner_component_class = 0
        self._relation_class = 0
        self._scene_address = 0
        self._map_component_address = 0
        self._map_component_class = 0
        self._map_resource_name = ""
        self._map_bounds: tuple[float, float, float, float] | None = None
        self._camera_binding: Any = None
        self._camera_scan_token: object | None = None
        self._map_scan_token: object | None = None
        self._camera_layout_info: tuple[int, int, int] | None = None
        self._position_binding: HeroMoveBinding | None = None
        self._hero_move_manager_class = 0
        self._catalog: Any = None
        self._bigmap_ui: Any = None
        self._bigmap_mark_map = 0
        self._walk_thread: threading.Thread | None = None
        self._walk_stop = threading.Event()
        # 自动任务（正式面板「任务」页）：独立后台线程，不阻塞会话 tick。
        self._task_runner: Any = None
        self._mining: Any = None
        self._mining_io: Any = None
        self._mining_generation = 0
        self._dungeon: Any = None
        self._combat_recorder: Any = None
        self._farm_dodge: Any = None
        self._farm_cast_reader: Any = None
        self._farm_anim_reader: Any = None
        self._farm_attack_feedback_reader: Any = None
        self._farm_attack_feedback_context: Any = None
        self._farm_attack_idle_observation: Any = None
        self._farm_mounted_opening: dict[str, Any] | None = None
        self._farm_foot_opening: tuple[int, int, float] | None = None
        self._local_fashion_reapply_callback: Callable[[bool], None] | None = None
        self._observed_real_mount: bool | None = None
        self._mount_observer: Any = None
        self._mount_observe_at = 0.0
        self._farm_capture_scene = 0
        self._farm_capture_seen: dict[int, tuple] = {}
        self._farm_cast_primed: set[int] = set()
        # TaskBaseInfo 字段表（第一次读取任务时反射一次，用于状态诊断）。
        self._task_field_text: str | None = None

        self._last_full_scan: dict[str, float] = {}
        self._fail_streak: dict[str, int] = {"position": 0, "slow": 0}
        self._transition_until = 0.0
        self._map_fast_rebind_until = 0.0
        self._last_known_map_id: int | None = None
        self._shutdown_done = False
        self._state_emit_error = ""
        self._tick_error = ""
        self._last_position: tuple[float, float, float] | None = None
        self._last_teleport_at = 0.0
        self._relocate_requested = False
        # 地图/速度/视角等慢刷新放到独立线程，不能阻塞选怪和攻击。
        self._slow_event = threading.Event()
        self._slow_thread: threading.Thread | None = None
        self._slow_tick_at: dict[str, float] = {}
        # 挂机：范围=0 表示不限；名称支持 "A~B" 优先级。
        self._auto_farm = False
        self._maintenance_settings = {'revive': False, 'repair': False, 'repair_percent': 20.0,
                                      'lock': False, 'keep': (), 'interval': 30.0,
                                      'sell': False, 'sell_free': 10, 'sell_target': 20}
        self._maintenance_generation = 0
        self._maintenance_next = 0.0
        self._sale_next = 0.0
        self._sale_baseline = None
        self._sale_channel_ready = False
        self._sale_candidates_key = None
        self._sale_candidates: dict[int, dict[str, Any]] = {}
        self._maintenance_thread: threading.Thread | None = None
        self._maintenance_uncertain = False
        self._revive_uncertain = False
        self._revive_move_samples = 0
        self._auto_farm_name = ""
        self._auto_farm_range = 0.0
        self._auto_farm_next_at = 0.0
        self._auto_farm_last_target = 0
        self._auto_farm_last_unit = 0
        self._auto_farm_last_name = ""
        self._auto_farm_hp: int | None = None
        self._auto_farm_hp_at = 0.0
        self._auto_farm_damage_log_at = 0.0
        self._auto_farm_skip: dict[int, float] = {}
        self._farm_first_hurt_log_at = 0.0
        self._farm_target_values = FarmTargetValues()
        self._farm_target_value_log_at = 0.0
        # 采点节流：地图 + config_id -> 上次采样时间，过图后立即允许采新点。
        self._farm_point_sample_at: dict[tuple[int, int], float] = {}
        self._scene_points_lock = threading.Lock()
        self._scene_points_context: tuple[int, int] | None = None
        self._scene_points_next_at = 0.0
        self._scene_points_gates: dict[int, set[int]] | None = None
        # 客户端 A* 连续返回空路径时只能直线推进：连续次数用于日志告警。
        self._farm_unstick_streak = 0
        self._farm_unstick_log_at = 0.0
        self._auto_farm_counter = 0
        self._auto_farm_attack_at = 0.0
        self._farm_escape_seen_at = 0.0
        self._farm_watch_next_scan = 0.0
        self._farm_watch_names: frozenset[str] = frozenset()
        self._farm_watch_log_at = 0.0
        self._auto_farm_idle_logged = False
        # 监测避让：名单/内置监测的人靠近时站街，被提问时停手等用户处理。
        self._watch_guard_mode = ""
        self._watch_guard_name = ""
        self._watch_guard_distance: float | None = None
        self._watch_guard_resume_at = 0.0
        self._watch_guard_log_at = 0.0
        self._watch_guard_attack_released = False
        self._farm_remote_attack_range = 8.0
        self._farm_heal_enabled = False
        self._farm_heal_threshold = FARM_HEAL_DEFAULT_THRESHOLD
        self._farm_heal_next_at = 0.0
        self._farm_heal_pending: dict[str, Any] | None = None
        self._farm_heal_failure_at = float('-inf')
        self._farm_meditation_enabled = False
        self._farm_encounter_mining_enabled = False
        self._farm_encounter_mining = None
        self._farm_encounter_mining_retry_at = 0.0
        self._farm_meditation_threshold = 65.0
        # 抢尾刀：多人打同一只怪时，快死阶段停手，等血量进入一击范围再出手。
        self._farm_last_hit_enabled = False
        self._farm_last_hit_damage = 0
        self._farm_last_hit_samples: list[int] = []
        self._farm_last_hit_holding = False
        self._farm_last_hit_hold_target = 0
        self._farm_last_hit_hold_at = 0.0
        self._farm_last_hit_log_at = 0.0
        # 抢尾刀的实测参数：前摇/提前量按角色存盘，别人的输出速度实时估算。
        self._last_hit_profile: Any = None
        self._last_hit_tracks: dict[int, Any] = {}
        self._last_hit_pending: dict[int, tuple[float, bool]] = {}
        self._last_hit_missed: set[int] = set()
        self._last_hit_aimed_target = 0
        self._last_hit_aimed_at = 0.0
        self._last_hit_cancel_at = 0.0
        self._last_hit_cancel_log_at = 0.0
        self._last_hit_saved_at = 0.0
        self._last_hit_result_log_at = 0.0
        self._last_hit_session_attempts = 0
        self._farm_clear_target_at = 0.0
        self._farm_meditation_context: tuple[int, int] | None = None
        self._farm_recovery: dict[str, Any] | None = None
        self._farm_meditation_retry_at = 0.0
        self._farm_meditation_hp = 0
        self._farm_meditation_progress_at = 0.0
        self._farm_meditation_confirm_by = 0.0
        self._farm_meditation_confirmed = False
        self._farm_meditation_wait_log_at = 0.0
        # 精英处理：ignore / avoid（走出仇恨范围等待）/ fight（照常打并躲红圈）
        self._auto_farm_elite_mode = "ignore"
        self._auto_farm_hate_radius = 20.0
        self._auto_farm_avoiding = False
        self._auto_farm_anchor: tuple[float, float, float] | None = None
        self._auto_farm_avoid_clear_at = 0.0
        self._auto_farm_move_at = 0.0
        self._auto_farm_move_error_at = 0.0
        self._auto_farm_elite_hp: dict[int, bool] = {}
        self._auto_farm_warn_seen: dict[int, int] = {}
        self._auto_farm_effect_paths: set[str] = set()
        self._auto_farm_dodge_at = 0.0
        self._auto_farm_dodge_side = 1
        self._auto_farm_pending_warnings: dict[int, dict[str, Any]] = {}
        # 范围挂机：开启时记录挂机点，走出设定范围后用 A* 走回去。
        self._range_farm = False
        self._range_farm_name = ""
        self._range_farm_range = 25.0
        self._range_farm_anchor: tuple[float, float] | None = None
        self._range_farm_next_move = 0.0
        self._range_farm_retry_target = 0
        self._range_farm_retry: dict[str, Any] | None = None
        self._range_farm_retry_blocked: dict[int, float] = {}
        # 连续脱困尝试次数：两次直线脱困都没有实际位移就跳过该目标，
        # 避免在完全不可达的墙后目标上反复顶墙。
        self._range_farm_unstick: dict[int, int] = {}
        self._range_farm_return: dict[str, Any] | None = None
        self._farm_mount: Any = None
        self._farm_mount_at = 0.0
        self._range_farm_pursuit: tuple[int, int] | None = None
        # 最近一次从真实场景快照看到的目标。目标被客户端视野暂时裁掉时，
        # 用它撑过短暂空快照，避免“追过去→丢目标返程→重新看到再追过去”。
        self._range_farm_last_target: dict[str, Any] | None = None
        # 普通范围挂机的当前移动命令。保留路点直到接近或确认没有进度，
        # 避免每个 0.3s tick 重新 A* 并打断骑马/走路插值。
        self._range_farm_move: dict[str, Any] | None = None
        self._range_farm_idle_return = False
        self._range_farm_empty_since: tuple[int, float] | None = None
        self._range_farm_learned_range: float | None = None
        self._range_farm_log_at = 0.0
        self._range_farm_approach_at = 0.0
        self._nav_pause_logged = False
        # 游走：按本地静态刷怪点的簇轮巡（全图），而不是围着开启点打。
        self._range_farm_wander = False
        self._range_farm_wander_radius = 20.0
        self._range_farm_wander_dwell = 0.8
        self._range_farm_wander_prev_anchor: tuple[float, float] | None = None
        self._range_farm_wander_pool: list[tuple[float, float]] = []
        self._range_farm_wander_index = -1
        self._range_farm_wander_map = 0
        self._range_farm_wander_key: tuple[int, tuple[int, ...]] | None = None
        self._range_farm_wander_pool_dirty = False
        self._range_farm_wander_idle_since = 0.0
        self._range_farm_wander_seen = False
        self._range_farm_encounter = None
        self._range_farm_wander_empty_cycle = 0
        # 本轮已去过的簇（下标）与临时不可达的簇（中心 → 解除时间）。
        self._range_farm_wander_visited: set[int] = set()
        self._range_farm_wander_bad: dict[tuple[float, float], float] = {}
        # 最近一次“在原地走不动”的簇（中心 → 时刻）；短时间内再次卡住就升级为不可达。
        self._range_farm_wander_stalls: dict[tuple[float, float], float] = {}
        # 是否已经走到当前簇中心附近：赶路途中不为远处的怪掉头。
        self._range_farm_wander_arrived = False
        from tools.scene_search import SceneSearch
        self._wander_search = SceneSearch()
        self._wander_cluster_positions = {}
        # 自动拾取地面掉落盒：只捡自己的或队伍共享的，走近自动进包。
        self._farm_loot_drops = False
        self._loot_scan_at = 0.0
        self._loot_scene = 0
        self._loot_eligible: set[int] = set()
        self._loot_observed: set[int] = set()
        self._loot_skip: dict[int, float] = {}
        self._loot_hold_unit = 0
        self._loot_hold_until = 0.0
        self._loot_log_at = 0.0
        self._loot_move_at = 0.0
        self._loot_pick_at = 0.0
        self._loot_pick_response = ""
        self._loot_diag_had_target = False
        self._loot_diag_error_at = 0.0
        # 自动交易（收货模式）：按定价表收物品，精确对账后两段锁定确认。
        self._auto_deal = False
        self._auto_deal_prices: dict[str, float] = {}
        self._auto_deal_action_at = 0.0
        self._auto_deal_skip: dict[int, float] = {}
        self._auto_deal_accept_at = 0.0
        self._auto_deal_accept_tries = 0
        self._auto_deal_accept_for = 0
        self._auto_deal_signature: tuple[tuple[int, int], ...] = ()
        self._auto_deal_stable_at = 0.0
        self._auto_deal_confirm_sent = False
        self._auto_deal_locked_sig: tuple[tuple[int, int], ...] = ()
        self._auto_deal_locked_paid = 0
        self._auto_deal_started_at = 0.0
        self._auto_deal_last_deal: dict[str, Any] | None = None
        self._auto_deal_state_logged: tuple[int, ...] = ()
        self._auto_deal_last_error_at = 0.0
        self._auto_deal_unlocking = False
        self._auto_deal_cancelled_for = 0
        self._auto_deal_last_due = 0
        self._auto_deal_last_paid = 0
        self._auto_deal_recorded_for = 0
        # 定时切线：默认两小时一次，到点且手上没目标就切。
        self._range_farm_line_auto = False
        self._range_farm_line_interval = FARM_LINE_SWITCH_INTERVAL
        self._range_farm_line_max = DEFAULT_LINE_MAX
        self._range_farm_line_next_at = 0.0
        self._farm_death_line_switch = True
        # 同一条线连续死亡 2 次就切线；死亡边沿检测 + 复活后执行。
        self._farm_death_active = False
        self._farm_line_deaths = 0
        self._farm_line_death_at = 0.0
        self._farm_line_switch_pending = False
        # 切线是异步的：记住目标线，回读确认成功后才清零死亡计数。
        self._farm_line_switch_target = 0
        self._farm_line_switch_deadline = 0.0
        self._farm_line_switch_retry_at = 0.0
        self._farm_line_switch_attempts = 0
        self._farm_line_check_at = 0.0
        self._farm_line_switch_tried: set[int] = set()
        self._farm_line_switch_exhausted = False
        self._farm_revive_at = 0.0
        self._farm_revive_recovery_pending = False
        # 自动反击：只认记录频道中打到自己的玩家；阈值可配（1~5 次）。
        self._counter_attack = False
        self._counter_hits = 2
        self._counter_target = 0
        self._counter_until = 0.0
        self._counter_check_at = 0.0
        # 攻击者 unit_id → (最近一次出手的 rpc_id, 累计次数, 最近出手时间)
        self._counter_seen: dict[int, tuple[int, int, float]] = {}
        self._counter_scene = 0
        self._counter_hero_id = 0
        self._counter_hit_records: Any = None
        self._counter_record_error_at = 0.0
        self._counter_attack_at = 0.0
        self._counter_result_status: tuple[bool, bool] | None = None
        self._counter_travel_motion: dict[str, Any] | None = None
        # 出售/修理和移动共用游戏命令锁：正在寻路时先让路，最多推迟这么久。
        self._sale_deferred_since = 0.0
        # 自动放心镜道具：挂机怪消失并确认后，延迟一段时间再使用下一张。
        self._guaji_place = False
        self._guaji_place_delay = 60.0
        self._guaji_place_keep = 0
        self._guaji_place_missing_at = 0.0
        self._guaji_place_missing_ticks = 0
        self._guaji_place_retry_at = 0.0
        self._guaji_place_log_at = 0.0
        self._guaji_place_visible = False
        # 是否把场上已有的挂机怪当成"正在打的怪"继续复用（掉线回来还剩时间时用）。
        self._guaji_reuse = True
        self._guaji_own_ids: set[int] = set()
        self._guaji_known_ids: set[int] = set()
        self._guaji_bind_until = 0.0
        self._guaji_bind_expected = False
        # 抢首击窗口：放下道具后短时间内加速 tick 并强锁新召唤怪。
        self._guaji_claim_until = 0.0
        # 放道具时记录用的哪张、用之前背包数量，用于校验是否真的生效。
        self._guaji_last_item = 0
        self._guaji_counts_before = 0
        self._unit_component_address = 0
        self._task_component_address = 0

    # ── 生命周期 ──────────────────────────────────────────────

    def initialize(self) -> None:
        """注入并默认初始化（幂等）。"""
        self.start()

    def start(self) -> None:
        with self._state_lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._stop.clear()
            self._worker = threading.Thread(
                target=self._worker_loop,
                name=f"xyjz-session-{self.pid}",
                daemon=True,
            )
            self._worker.start()

    def reinitialize(self) -> None:
        """停止旧会话（不重置游戏数值）并重新注入初始化。"""
        # 游戏数值不会因重新初始化而重置。保留已学到的原始移速，避免
        # 下次 tick 把仍处于加速状态的值误记成新的原始基线。
        speed_state = self._speed_state
        speed_target = self._speed_target
        self.shutdown(reset=False)
        with self._state_lock:
            self._farm_encounter_mining = None
            self._farm_encounter_mining_retry_at = 0.0
            self._phase = SessionPhase.INJECTING
            self._role_name = None
            self._role_candidate = None
            self._window_title = None
            self._window_title_retry_at = 0.0
            self._map_id = None
            self._map_name = None
            self._position = None
            self._speed = None
            self._camera_height = None
            self._camera_distance = None
            self._stale_fields = frozenset()
            self._speed_baseline = speed_state.restore_target()
            self._speed_target = speed_target
            self._speed_state = speed_state
            self._camera_baseline = None
            self._camera_target = None
            self._camera_distance_baseline = None
            self._camera_distance_target = None
            self._restore.clear()
            self._death_positions.clear()
            self._scene_address = 0
            self._map_component_address = 0
            self._map_component_class = 0
            self._map_resource_name = ""
            self._map_bounds = None
            self._camera_binding = None
            self._camera_scan_token = None
            self._map_scan_token = None
            self._camera_layout_info = None
            self._position_binding = None
            self._hero_move_manager_class = 0
            self._last_full_scan = {}
            self._fail_streak = {"position": 0, "slow": 0}
            self._last_known_map_id = None
            self._shutdown_done = False
            self._last_position = None
            self._last_teleport_at = 0.0
            self._relocate_requested = False
            self._auto_farm = False
            self._auto_farm_name = ""
            self._auto_farm_range = 0.0
            self._auto_farm_next_at = 0.0
            self._auto_farm_last_target = 0
            self._auto_farm_last_unit = 0
            self._auto_farm_last_name = ""
            self._auto_farm_hp = None
            self._auto_farm_hp_at = 0.0
            self._auto_farm_damage_log_at = 0.0
            self._auto_farm_skip = {}
            self._farm_first_hurt_log_at = 0.0
            self._farm_target_values = FarmTargetValues()
            self._farm_target_value_log_at = 0.0
            self._farm_point_sample_at = {}
            self._scene_points_context = None
            self._scene_points_next_at = 0.0
            self._scene_points_gates = None
            self._auto_farm_counter = 0
            self._auto_farm_attack_at = 0.0
            self._auto_farm_idle_logged = False
            self._auto_farm_elite_mode = "ignore"
            self._auto_farm_hate_radius = 20.0
            self._auto_farm_avoiding = False
            self._auto_farm_anchor = None
            self._auto_farm_avoid_clear_at = 0.0
            self._auto_farm_move_at = 0.0
            self._auto_farm_move_error_at = 0.0
            self._auto_farm_elite_hp = {}
            self._auto_farm_warn_seen = {}
            self._auto_farm_effect_paths = set()
            self._auto_farm_dodge_at = 0.0
            self._auto_farm_dodge_side = 1
            self._auto_farm_pending_warnings = {}
            self._range_farm = False
            self._range_farm_name = ""
            self._range_farm_range = 25.0
            self._range_farm_anchor = None
            self._range_farm_next_move = 0.0
            self._range_farm_retry = None
            self._range_farm_retry_target = 0
            self._range_farm_return = None
            self._farm_mount = None
            self._farm_mount_at = 0.0
            self._range_farm_last_target = None
            self._range_farm_log_at = 0.0
            self._range_farm_approach_at = 0.0
            self._nav_pause_logged = False
            self._range_farm_wander_pool = []
            self._range_farm_wander_index = -1
            self._range_farm_wander_map = 0
            self._range_farm_wander_key = None
            self._range_farm_wander_idle_since = 0.0
            self._range_farm_wander_prev_anchor = None
            self._range_farm_wander_pool_dirty = False
            self._range_farm_wander_seen = False
            self._range_farm_encounter = None
            self._range_farm_empty_since = None
            self._range_farm_wander_empty_cycle = 0
            self._range_farm_line_next_at = 0.0
            self._unit_component_address = 0
            self._task_component_address = 0
            self._emit_state_locked()
        self.start()
    def shutdown(self, *, reset: bool = True) -> list[str]:
        """停止会话；默认逐个恢复速度和视高原始值，返回失败清单。"""
        with self._state_lock:
            if self._shutdown_done:
                return []
            self._shutdown_done = True
            self._mining_generation += 1
            if self._mining is not None:
                self._mining.stop("会话已关闭")
            if self._farm_encounter_mining is not None and self._farm_encounter_mining.run is not None:
                self._farm_encounter_mining.run.stop("会话已关闭")
            self._phase = SessionPhase.CLOSING
            restore_speed = self._speed_target is not None
            self._speed_target = None
            self._camera_target = None
            self._camera_distance_target = None
            self._auto_farm = False
            self._range_farm = False
            self._maintenance_generation += 1
        self.stop_task_automation()
        self._last_hit_save(force=True)
        if self._farm_dodge is not None:
            self._farm_dodge.set_enabled(False)
            self._farm_dodge.stop()
        self._stop.set()
        line_worker = self._line_worker
        if line_worker is not None and line_worker.is_alive() and line_worker is not threading.current_thread():
            line_worker.join()
        failures: list[str] = []
        worker = self._worker
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=6.0)
            if worker.is_alive():
                failures.append(f"PID {self.pid} 会话停止超时")
        if self._dungeon is not None and self._dungeon.active:
            self._dungeon.finish(self, "副本已停止：会话关闭")
        if reset:
            failures.extend(self._exit_reset(restore_speed=restore_speed))
        if reset and self._bigmap_mark_map:
            try:
                self._clear_bigmap_annotations()
            except Exception as exc:
                failures.append(f"PID {self.pid} 地图标注清除失败：{exc}")
        self._close_handles()
        return failures

    def drop_address_cache(self) -> None:
        """游戏进程已退出时删除磁盘地址缓存。

        助手正常退出时游戏通常还在运行，缓存必须保留，否则下次注入要重新做
        全进程扫描（约 30~50 秒）；只有确认游戏已退出才丢弃。
        """
        base = self._game_base()
        if base:
            address_cache.clear_addresses(self.pid, base)

    def _exit_reset(self, *, restore_speed: bool = True) -> list[str]:
        failures: list[str] = []
        with self._state_lock:
            speed_baseline = self._speed_state.restore_target() or self._speed_baseline
            camera_baseline = self._camera_baseline
            camera_distance_baseline = self._camera_distance_baseline
        pm, bridge = self._pm, self._bridge
        if restore_speed and speed_baseline is not None and pm is not None and bridge is not None:
            try:
                apply_move_speed(pm, bridge, speed_baseline)
            except Exception as exc:
                failures.append(f"PID {self.pid} 速度重置失败：{exc}")
        if (
            camera_baseline is not None or camera_distance_baseline is not None
        ) and pm is not None and self._flight_reflection:
            try:
                address = int(getattr(self._camera_binding, "address", 0) or 0)
                if camera_baseline is not None and camera_distance_baseline is not None:
                    set_camera_view(
                        pm,
                        self._flight_reflection,
                        camera_distance_baseline,
                        camera_baseline,
                        camera_address=address,
                    )
                elif camera_baseline is not None:
                    set_camera_height_only(
                        pm, self._flight_reflection, camera_baseline, camera_address=address
                    )
                else:
                    binding = self._read_camera_cached(pm)
                    if binding is None:
                        raise RuntimeError("无法读取当前镜头，不能恢复原始视距")
                    set_camera_view(
                        pm,
                        self._flight_reflection,
                        camera_distance_baseline,
                        binding.height,
                        camera_address=address,
                    )
            except Exception as exc:
                failures.append(f"PID {self.pid} 视距重置失败：{exc}")
        for failure in failures:
            disk_log("退出重置", failure, level=logging.WARNING)
        return failures

    def _close_handles(self) -> None:
        bridge, pm = self._bridge, self._pm
        self._bridge, self._pm, self._bridge_info = None, None, None
        self._bigmap_ui = None
        if bridge is not None:
            try:
                bridge.close()
            except Exception:
                pass
        if pm is not None:
            try:
                pm.close()
            except Exception:
                pass

    # ── 公开接口 ──────────────────────────────────────────────

    def snapshot(self) -> LiveSnapshot:
        with self._state_lock:
            phase = self._phase
            worker = self._worker
            if (
                phase in (SessionPhase.READY, SessionPhase.WAITING_ROLE, SessionPhase.TRANSITION)
                and worker is not None
                and not worker.is_alive()
                and not self._shutdown_done
            ):
                # 会话线程意外退出：面板必须显示失效，而不是假装还就绪。
                phase = SessionPhase.STALE
            return LiveSnapshot(
                pid=self.pid,
                phase=phase,
                role_name=self._role_name,
                map_id=self._map_id,
                map_name=self._map_name,
                position=self._position,
                speed=self._speed,
                camera_height=self._camera_height,
                camera_distance=self._camera_distance,
                stale_fields=frozenset(self._stale_fields),
                updated_at=self._updated_at,
                speed_baseline=self._speed_baseline,
                speed_target=self._speed_target,
                camera_baseline=self._camera_baseline,
                camera_target=self._camera_target,
                camera_distance_baseline=self._camera_distance_baseline,
                camera_distance_target=self._camera_distance_target,
                history_depth=len(self._restore),
                map_resource=self._map_resource_name,
            )

    def bigmap_reader(self) -> Any:
        """返回绑定当前进程的大地图组件读取器（按进程缓存，只读）。"""
        pm, bridge = self._pm, self._bridge
        if pm is None or bridge is None:
            self._bigmap_ui = None
            return None
        reader = self._bigmap_ui
        if reader is None or reader.process_id != self.pid:
            from app.core.bigmap_ui import BigMapUIReader

            reader = self._bigmap_ui = BigMapUIReader(pm, bridge)
        return reader

    def annotate_bigmap(self, *, categories: Iterable[str] | str | None = None,
                        clear: bool = False) -> None:
        """Draw selected collected point groups on the open scene map, or remove our layer.

        ``categories`` accepts all, monster, mineral, gates, green_gate,
        blue_gate and other_gate. ``None`` keeps the previous all-points behaviour.
        """
        if not clear:
            self._require_usable()
        if self._bridge is None or self._stop.is_set():
            raise RuntimeError("当前游戏会话未连接")
        if clear:
            self._submit("points", "清除地图标注", self._clear_bigmap_annotations)
            return
        from app.core.bigmap_marks import normalize_map_mark_categories

        selected = normalize_map_mark_categories(categories)
        self._submit("points", "大地图标注",
                     lambda: self._draw_bigmap_annotations(selected))

    def _clear_bigmap_annotations(self, expected_map: int = 0) -> dict[str, Any]:
        bridge = self._bridge
        if bridge is None:
            return {}
        result = json.loads(bridge.set_bigmap_marks(expected_map, ()))
        if not expected_map or self._bigmap_mark_map == expected_map:
            self._bigmap_mark_map = 0
        return result

    def _draw_bigmap_annotations(
        self, categories: Iterable[str] | str | None = None,
    ) -> dict[str, Any]:
        from app.core.bigmap_marks import learned_map_marks
        from memory.xyjz_bridge import BIGMAP_MARKER_MAX

        self._require_usable()
        bridge = self._bridge
        with self._state_lock:
            map_id = int(self._map_id or 0)
        if bridge is None or not map_id:
            raise RuntimeError("当前地图尚未识别")
        marks = learned_map_marks(map_id, categories=categories)
        if not marks:
            self._clear_bigmap_annotations(map_id)
            return {"empty": True, "categories": list(categories or ())}
        with self._state_lock:
            if self._map_id != map_id or self._phase != SessionPhase.READY:
                raise RuntimeError("地图已切换，请重新标注")
        try:
            result = json.loads(bridge.set_bigmap_marks(
                map_id, ((m.kind, m.x, m.z) for m in marks[:BIGMAP_MARKER_MAX])))
        except RuntimeError as exc:
            errors = {
                "scene map is not open": "请先打开 M 键的大地图",
                "scene map content is not visible (world view or closed)": "请切回当前场景地图再标注",
                "scene map changed before rendering": "地图已切换或正在加载，请重新标注",
                "scene map image is still loading": "当前场景地图图片尚未就绪，请等图片显示后再标注",
                "scene map image component unavailable": "无法读取当前场景地图的图片组件",
            }
            if str(exc) in errors:
                raise RuntimeError(errors[str(exc)]) from exc
            raise
        self._bigmap_mark_map = map_id
        result["omitted"] = max(0, len(marks) - BIGMAP_MARKER_MAX)
        if categories is not None:
            result["categories"] = list(categories)
        # A slow map refresh may have started while the game thread was drawing.
        with self._state_lock:
            changed = self._map_id != map_id
        if changed:
            self._clear_bigmap_annotations(map_id)
            raise RuntimeError("地图已切换，请重新标注")
        return result

    def current_map_mapping(self, *, allow_scan: bool = True) -> dict[str, Any]:
        """返回当前地图的 ui_map/scene_position 四点映射数据。

        无 pm/bridge 或读取失败时返回空 dict。供大地图双击坐标换算使用。
        """
        pm, bridge = self._pm, self._bridge
        if pm is None or bridge is None:
            return {}
        try:
            scene = self._scene_address
            layout = self._task_layout
            ctx = None
            if scene and layout and _valid_game_scene(pm, scene, layout):
                ctx = read_map_component_cheap(
                    pm, scene=scene, component_address=self._map_component_address,
                    component_class=self._map_component_class, include_mapping=True,
                )
                if not ctx:
                    component = find_registered_map_component(pm, scene)
                    if component:
                        ctx = read_map_component_cheap(
                            pm, scene=scene, component_address=component,
                            component_class=_read_ptr(pm, component), include_mapping=True,
                        )
            if not ctx and allow_scan:
                ctx = read_current_map_context(
                    pm, self._task_reflection or bridge.task_reflect(),
                    scene_address=scene if scene and layout and _valid_game_scene(pm, scene, layout) else 0,
                    component_class=self._map_component_class,
                ) or {}
            if not ctx:
                return {}
            keys = (
                "map_id", "ui_map_position_start", "ui_map_position_end",
                "scene_position_start", "scene_position_end",
            )
            return {key: ctx.get(key) for key in keys if ctx.get(key) is not None}
        except Exception:
            return {}

    def teleport_to_coordinates(
        self,
        position: tuple[float, float, float],
        *,
        check_bounds: bool = True,
    ) -> None:
        """按目标本地坐标瞬移（坐标输入、预设点位共用入口）。

        目标 x/z 仅做有限值校验；碰撞网格只在确认与本地坐标同坐标系时才
        参与范围校验（见 :meth:`_usable_map_bounds`），避免世界坐标网格把
        有效目标误判为地图外。
        """
        if not all(math.isfinite(v) and abs(v) <= 100_000 for v in position):
            raise ValueError("目标坐标必须是有限且合理的数值")
        target = tuple(position)
        bounds = self._usable_map_bounds() if check_bounds else None
        if bounds is not None:
            x_min, x_max, z_min, z_max = bounds
            if not (x_min - 5 <= target[0] <= x_max + 5 and z_min - 5 <= target[2] <= z_max + 5):
                raise ValueError(
                    f"目标坐标 ({target[0]:.1f}, {target[2]:.1f}) 超出地图范围 "
                    f"x[{x_min:.0f},{x_max:.0f}] z[{z_min:.0f},{z_max:.0f}]，已取消瞬移"
                )
        self._require_usable()
        self._submit("position", "坐标瞬移", lambda: self._do_teleport_target(target))

    def teleport_to_world(self, position: tuple[float, float, float]) -> None:
        """兼容大地图双击入口：等价于 teleport_to_coordinates。"""
        self.teleport_to_coordinates(position)

    def teleport_bigmap(self, position: tuple[float, float, float], map_id: int) -> None:
        """排队飞往地图水平坐标，执行时复核地图并读取角色当前高度。"""
        x, _, z = (float(value) for value in position)
        if not all(math.isfinite(value) and abs(value) <= 100_000 for value in (x, z)):
            raise ValueError("目标坐标无效")
        self._require_usable()
        with self._state_lock:
            if self._map_id != map_id or not self._scene_address:
                raise RuntimeError("地图已变化，请重新打开地图后重试")
            scene = self._scene_address
        bounds = self._usable_map_bounds()
        if bounds is not None:
            x_min, x_max, z_min, z_max = bounds
            if not (x_min - 5 <= x <= x_max + 5 and z_min - 5 <= z <= z_max + 5):
                raise ValueError("目标超出当前地图范围，已取消飞行")
        submitted = time.monotonic()
        self._submit("position", "大地图瞬移",
                     lambda: self._do_bigmap_teleport(x, z, map_id, scene, submitted))

    def walk_bigmap(self, position: tuple[float, float, float], map_id: int) -> None:
        """双击寻路：后台按客户端 A* 走到大地图坐标（不瞬移）。"""
        x, _, z = (float(value) for value in position)
        if not all(math.isfinite(value) and abs(value) <= 100_000 for value in (x, z)):
            raise ValueError("目标坐标无效")
        self._require_usable()
        with self._state_lock:
            if self._map_id != map_id or not self._scene_address:
                raise RuntimeError("地图已变化，请重新打开地图后重试")
            if self._walk_thread is not None and self._walk_thread.is_alive():
                raise RuntimeError("上一条双击寻路还在进行（可先点「停止寻路」）")
        bounds = self._usable_map_bounds()
        if bounds is not None:
            x_min, x_max, z_min, z_max = bounds
            if not (x_min - 5 <= x <= x_max + 5 and z_min - 5 <= z <= z_max + 5):
                raise ValueError("目标超出当前地图范围，已取消寻路")
        self._walk_stop.clear()
        self._walk_thread = threading.Thread(
            target=self._run_walk_to,
            args=(x, z),
            name=f"xyjz-walk-{self.pid}",
            daemon=True,
        )
        self._walk_thread.start()

    def stop_walk(self) -> None:
        """停止双击寻路（幂等；面板「停止寻路」和取消勾选时调用）。"""
        self._walk_stop.set()
        if self._walk_thread is not None and self._walk_thread.is_alive():
            self._log("双击寻路", "收到停止请求，正在停下…")

    def walking(self) -> bool:
        """双击寻路线程是否仍在运行。"""
        return self._walk_thread is not None and self._walk_thread.is_alive()

    def _walk_log(self, message: str) -> None:
        """寻路进度同时写操作日志与面板状态行，避免只落磁盘看不见。"""
        self._log("双击寻路", message)
        self._emit("walk_status", str(message))

    def _run_walk_to(self, x: float, z: float) -> None:
        """后台线程：沿客户端 A* 网格点走到 (x, z)。"""
        from types import SimpleNamespace

        from common.nav_lock import acquire, release
        from tools.walk_to_point import LOCK_OWNER, LOCK_TTL, MOUNT_DISTANCE, walk

        pm, bridge = self._pm, self._bridge
        if pm is None or bridge is None:
            return
        try:
            self._walk_log(f"开始 → ({x:.1f}, {z:.1f})")
            reflection = self._task_reflection or bridge.task_reflect()
            with self._state_lock:
                scene = self._scene_address
            if not scene:
                raise RuntimeError("场景未就绪")
            hero = _read_ptr(pm, scene + 104)
            # 双击寻路是正常赶路：按自身默认距离骑马，与挂机攻击距离无关。
            args = SimpleNamespace(pid=self.pid, stop_distance=1.5, max_seconds=600.0,
                                   mount_distance=MOUNT_DISTANCE)
            # 占寻路锁：范围挂机在锁有效期内暂停“走回挂机点”，避免两边抢角色。
            acquire(LOCK_OWNER, ttl=LOCK_TTL, game_pid=self.pid)
            try:
                code = walk(
                    pm, bridge, reflection, scene, hero, (x, z), args,
                    log=self._walk_log, should_stop=self._walk_stop.is_set,
                )
            finally:
                release(LOCK_OWNER, game_pid=self.pid)
            self._walk_log(f"结束 code={code}")
        except Exception as exc:  # noqa: BLE001 — 后台线程不能把异常抛给 UI
            self._walk_log(f"失败：{exc}")

    def inspect_bigmap_nearby(self, x: float, z: float, map_id: int) -> str:
        """只读记录目标附近已加载单位，绝不调用移动接口。"""
        from tools.task_live_reader import read_bound_task_state, read_scene_task_state
        with self._state_lock:
            scene, current_map = self._scene_address, self._map_id
            unit, task = self._unit_component_address, self._task_component_address
        if not scene or current_map != map_id or self._pm is None or self._task_layout is None:
            raise RuntimeError("地图或场景尚未就绪")
        snapshot = (read_bound_task_state(self._pm, self._task_layout, scene=scene,
                                          unit_component=unit, task_component=task) if unit else None)
        if snapshot is None:
            snapshot = read_scene_task_state(self._pm, self._task_layout, scene=scene)
        if snapshot is None or snapshot.scene_address != scene:
            raise RuntimeError("场景单位读取失败")
        candidates = []
        for row in snapshot.entities:
            try:
                fields = json.loads(row.get("fields") or "{}")
                if (fields.get("kind") not in ("NPC", "怪物", "采集物") or
                        not fields.get("is_active") or fields.get("is_dead") or fields.get("is_disposed")):
                    continue
                pos = tuple(float(v) for v in fields.get("position") or ())
                if len(pos) != 3 or not all(math.isfinite(v) and abs(v) <= 100_000 for v in pos):
                    continue
                distance = math.hypot(pos[0] - x, pos[2] - z)
                candidates.append((distance, str(fields["kind"]), str(row.get("name") or "未命名"), pos))
            except (TypeError, ValueError, KeyError, AttributeError):
                continue
        with self._state_lock:
            if self._scene_address != scene or self._map_id != map_id:
                raise RuntimeError("读取时地图已变化")
        candidates.sort(key=lambda row: row[0])
        nearby = [row for row in candidates if row[0] <= 30.0]
        detail = "\n".join(f"  {kind} {name}：距目标 {distance:.1f} 米，坐标 ({pos[0]:.1f}, {pos[1]:.2f}, {pos[2]:.1f})"
                          for distance, kind, name, pos in candidates[:10])
        label = "附近已加载单位" if nearby else "目标附近没有已加载单位，以下为远处单位"
        if not candidates:
            label = "无已加载有效单位"
        try:
            hit = self._bridge.probe_ground_height(x, z, timeout=1.0)
            if hit.get("hit"):
                height = float(hit.get("height"))
                collision = (f"目标射线碰撞高度 {height:.2f}，类型 {hit.get('collider_type', '未知')}"
                             "（仅供诊断，未确认地面）") if math.isfinite(height) else "目标射线结果无效"
            else:
                collision = "目标射线未命中，可能未加载碰撞"
        except (AttributeError, RuntimeError, ValueError, TypeError, TimeoutError, OSError):
            collision = "目标射线查询不可用"
        return (f"地图 {map_id}；已加载有效单位 {len(candidates)} 个，目标 30 米内 {len(nearby)} 个"
                f"\n{label}{'（按距离排序，最多10个）' if candidates else ''}"
                f"{'：' + chr(10) + detail if detail else ''}\n{collision}")

    def nearby_players(self, radius: float = 50.0) -> list[dict[str, Any]]:
        """只读返回附近已加载玩家（config_type=1）；距离未知时也保留。"""
        with self._state_lock:
            farm_running = bool(self._auto_farm or self._range_farm)
        if farm_running:
            snapshot = self._read_farm_snapshot()
        else:
            # 未挂机时只读已绑定组件，避免触发全进程扫描拖慢游戏。
            pm, layout = self._pm, self._task_layout
            with self._state_lock:
                scene = self._scene_address
                unit_component = self._unit_component_address
                task_component = self._task_component_address
            if pm is None or layout is None or not scene or not unit_component:
                return []
            from tools.task_live_reader import read_bound_task_state
            snapshot = read_bound_task_state(
                pm, layout, scene=scene, unit_component=unit_component,
                task_component=task_component)
        if snapshot is None or not snapshot.entities:
            return []
        from tools.live_combat import parsed_entities

        position = self._position
        result: list[dict[str, Any]] = []
        for row, fields in parsed_entities(snapshot.entities):
            if fields.get("config_type") != 1:
                continue
            name = str(fields.get("unit_name") or row.get("name") or "").strip()
            if not name:
                continue
            pos = fields.get("position")
            distance = None
            if pos and position:
                try:
                    distance = math.hypot(float(pos[0]) - position[0],
                                          float(pos[2]) - position[2])
                except (TypeError, ValueError, IndexError):
                    distance = None
            if distance is not None and distance > radius:
                continue
            result.append({"name": name,
                           "unit_id": int(fields.get("unit_id") or 0),
                           "distance": round(distance, 1) if distance is not None else None})
        result.sort(key=lambda item: (item["distance"] is None, item["distance"] or 0.0))
        return result

    def bag_item_counts(self) -> dict[str, int]:
        """只读统计背包道具：名称 → 数量，供微信“还有多少牌子/铁”查询。"""
        pm = self._pm
        with self._state_lock:
            scene = int(self._scene_address or 0)
        if pm is None or not scene:
            raise RuntimeError("会话尚未就绪（还没进入游戏场景）")
        from tools.bag_preview import item_config_names
        from tools.guaji_items import bag_item_counts_strict

        counts = bag_item_counts_strict(pm, scene)
        names = item_config_names()
        result: dict[str, int] = {}
        for config_id, count in counts.items():
            name = str(names.get(int(config_id)) or "").strip()
            if not name or int(count) <= 0:
                continue
            result[name] = result.get(name, 0) + int(count)
        return result

    def bag_item_counts_by_bind(self) -> dict[str, dict[str, int]]:
        """按绑定状态统计背包：``{"bound": {名称: 数量}, "unbound": {...}}``。"""
        pm = self._pm
        with self._state_lock:
            scene = int(self._scene_address or 0)
        if pm is None or not scene:
            raise RuntimeError("会话尚未就绪（还没进入游戏场景）")
        from tools.bag_preview import item_config_names
        from tools.guaji_items import bag_item_counts_by_bind

        raw = bag_item_counts_by_bind(pm, scene)
        names = item_config_names()
        result: dict[str, dict[str, int]] = {"bound": {}, "unbound": {}}
        for key in ("bound", "unbound"):
            for config_id, count in raw.get(key, {}).items():
                name = str(names.get(int(config_id)) or "").strip()
                if not name or int(count) <= 0:
                    continue
                bucket = result[key]
                bucket[name] = bucket.get(name, 0) + int(count)
        return result

    def _bigmap_height_reference(self, x: float, z: float, scene: int,
                                 map_id: int = 0, resource: str = "") -> tuple[float, str] | None:
        """优先查询地形碰撞，再使用单位或资源匹配的离线点位。"""
        from app.core.bigmap_heights import offline_height
        from tools.task_live_reader import read_bound_task_state, read_scene_task_state

        pm, layout = self._pm, self._task_layout
        if pm is None or layout is None:
            return None
        try:
            hit = self._bridge.probe_ground_height(x, z, timeout=1.0)
            height = float(hit.get("height")) if hit.get("hit") and hit.get("terrain") is True else None
            if height is not None and math.isfinite(height) and abs(height) <= 1000:
                return height, "目标地形碰撞"
        except (AttributeError, RuntimeError, ValueError, TypeError, TimeoutError, OSError):
            pass
        with self._state_lock:
            unit = self._unit_component_address
            task = self._task_component_address
        try:
            snapshot = (read_bound_task_state(pm, layout, scene=scene, unit_component=unit,
                                               task_component=task) if unit else None)
            if snapshot is None:
                snapshot = read_scene_task_state(pm, layout, scene=scene)
        except Exception:
            snapshot = None
        if snapshot is None or snapshot.scene_address != scene:
            return offline_height(x, z, map_id, resource)
        candidates = []
        for row in snapshot.entities:
            try:
                fields = json.loads(row.get("fields") or "{}")
                if (fields.get("kind") not in ("NPC", "怪物", "采集物")
                        or not fields.get("is_active") or fields.get("is_dead")
                        or fields.get("is_disposed")):
                    continue
                pos = tuple(float(v) for v in fields.get("position") or ())
                if len(pos) != 3 or not all(math.isfinite(v) and abs(v) <= 100_000 for v in pos):
                    continue
                distance = math.hypot(pos[0] - x, pos[2] - z)
                if distance <= 8.0:
                    candidates.append((distance, pos[1], str(row.get("name") or fields["kind"]), fields["kind"]))
            except (TypeError, ValueError, KeyError, AttributeError):
                continue
        if not candidates:
            return offline_height(x, z, map_id, resource)
        candidates.sort(key=lambda item: item[0])
        nearest = candidates[0]
        # 多层建筑或桥上下有多个高度时，不能推断点击的是哪一层。
        if any(abs(candidate[1] - nearest[1]) > 3.0 for candidate in candidates[1:]):
            return None
        return nearest[1], f"附近{nearest[3]} {nearest[2]}（距目标 {nearest[0]:.1f} 米）"

    def _do_bigmap_teleport(self, x: float, z: float, map_id: int,
                            scene: int, submitted: float) -> dict[str, Any]:
        self._require_usable()
        if time.monotonic() - submitted > 3.0:
            raise RuntimeError("双击请求等待过久，已取消；请重新双击")
        if self._scene_address != scene or self._map_id != map_id:
            raise RuntimeError("地图已变化，已取消双击飞行")
        pm, bridge, binding = self._pm, self._bridge, self._position_binding
        if pm is None or bridge is None or binding is None:
            raise RuntimeError("角色位置尚未就绪，请稍后重试")
        if not _valid_game_scene(pm, scene, self._task_layout):
            raise RuntimeError("当前场景尚未就绪，已取消飞行")
        context = self._read_map_component_cheap(pm, scene)
        if not context or int(context.get("map_id") or 0) != map_id:
            raise RuntimeError("当前地图尚未确认，已取消飞行")
        fresh = self._validate_position_binding(pm, bridge, binding)
        if fresh is None:
            raise RuntimeError("角色位置尚未就绪，请稍后重试")
        self._position_binding = fresh
        resource = str(context.get("resource_name") or "").strip().casefold()
        reference = self._bigmap_height_reference(x, z, scene, map_id, resource)
        if time.monotonic() - submitted > 3.0:
            raise RuntimeError("双击请求等待过久，已取消；请重新双击")
        self._require_usable()
        if self._scene_address != scene or self._map_id != map_id:
            raise RuntimeError("地图已变化，已取消双击飞行")
        context = self._read_map_component_cheap(pm, scene)
        if not context or int(context.get("map_id") or 0) != map_id:
            raise RuntimeError("当前地图尚未确认，已取消飞行")
        if str(context.get("resource_name") or "").strip().casefold() != resource:
            raise RuntimeError("地图资源已变化，已取消飞行")
        fresh = self._validate_position_binding(pm, bridge, fresh)
        if fresh is None:
            raise RuntimeError("角色位置尚未就绪，请稍后重试")
        self._position_binding = fresh
        height, source = reference if reference is not None else (fresh.position[1], "当前位置（目标附近无可靠高度参考）")
        result = teleport_to_coordinates(pm, bridge, self._task_reflection,
                                         (x, height, z),
                                         scene_address=scene, move_binding=fresh)
        self._record_teleport(result)
        result = dict(result)
        result["height_source"] = source
        result["target_height"] = height
        return result

    def _usable_map_bounds(self) -> tuple[float, float, float, float] | None:
        """仅当碰撞网格与角色本地坐标同坐标系时返回范围，否则返回 None。

        碰撞网格按场景世界坐标烘焙，多数地图与角色本地坐标存在数十到数百米
        偏移（``runtime/reports/world_offsets.json`` 只校准了极少数地图）。
        用角色真实位置做一次同帧校验：角色本身落在网格范围内，才认为该网格
        可以直接用于本地坐标的范围判断，避免把有效目标误判成“超出地图范围”。
        """
        bounds = self._current_map_bounds()
        if bounds is None:
            return None
        with self._state_lock:
            position = self._last_position
        if position is None:
            return None
        x_min, x_max, z_min, z_max = bounds
        if not (x_min - 5 <= float(position[0]) <= x_max + 5
                and z_min - 5 <= float(position[2]) <= z_max + 5):
            return None
        return bounds

    def _current_map_bounds(self) -> tuple[float, float, float, float] | None:
        """当前地图的碰撞网格范围 (x_min, x_max, z_min, z_max)；无数据返回 None。"""
        pm, bridge = self._pm, self._bridge
        if pm is None or bridge is None:
            return None
        with self._state_lock:
            map_id = self._map_id
            bounds = self._map_bounds
            resource = self._map_resource_name
            scene = self._scene_address
            component_class = self._map_component_class
        if bounds is not None:
            return bounds
        if resource:
            bounds = self._bounds_for_resource(resource)
            if bounds is not None:
                with self._state_lock:
                    if self._map_id == map_id and self._map_resource_name == resource:
                        self._map_bounds = bounds
                return bounds
        try:
            reflection = self._task_reflection or bridge.task_reflect()
            ctx = read_current_map_context(
                pm,
                reflection,
                scene_address=scene,
                component_class=component_class,
            ) or {}
        except Exception:
            return None
        ctx_map = int(ctx.get("map_id") or 0)
        if map_id and ctx_map != int(map_id):
            # 过渡期/旧场景：不要拿旧地图的碰撞范围给新地图做校验。
            return None
        resource = str(ctx.get("resource_name") or "").strip().lower()
        if not resource:
            return None
        bounds = self._bounds_for_resource(resource)
        if bounds is not None:
            with self._state_lock:
                if self._map_id == ctx_map:
                    self._map_resource_name = resource
                    self._map_bounds = bounds
        return bounds

    def _do_teleport_target(self, target: tuple[float, float, float]) -> dict[str, Any]:
        result = teleport_to_coordinates(
            self._pm,
            self._bridge,
            self._task_reflection,
            target,
            scene_address=self._scene_address,
            move_binding=self._teleport_binding(),
        )
        self._record_teleport(result)
        return result

    def switch_line(self, line: int, *, may_dispatch: Callable[[], bool] | None = None) -> None:
        """调用游戏切线函数，并在后台回读确认结果。"""
        if isinstance(line, bool) or not isinstance(line, int) or not 1 <= line <= 0x7fffffff:
            raise ValueError("线路号必须是 1 到 2147483647 之间的整数")
        self._require_usable()
        with self._state_lock:
            if self._stop.is_set() or self._phase != SessionPhase.READY:
                raise RuntimeError("场景状态不稳定，暂不可切线")
            if self._line_worker is not None and self._line_worker.is_alive():
                raise RuntimeError("切线正在进行，请等待结果")
            self._line_worker = threading.Thread(
                target=self._run_line_switch, args=(line, may_dispatch),
                name=f"xyjz-line-{self.pid}", daemon=True,
            )
            self._line_worker.start()

    def _run_line_switch(self, line: int, may_dispatch: Callable[[], bool] | None = None) -> None:
        dispatched = False
        try:
            pm, bridge, layout = self._pm, self._bridge, self._task_layout
            if pm is None or bridge is None or layout is None:
                raise RuntimeError("会话尚未初始化")

            def read_line() -> tuple[int, dict[str, Any] | None]:
                scene = _find_game_scene(pm, layout)
                component = find_registered_map_component(pm, scene) if scene else 0
                context = read_map_component_cheap(
                    pm, scene=scene, component_address=component,
                    component_class=_read_ptr(pm, component),
                ) if component else None
                return scene, context

            scene, before = read_line()
            if not before:
                raise RuntimeError("未能读取当前地图和线路，未发送切线请求")
            if int(before.get("line") or 0) == line:
                message = f"已经在 {line} 线，无需切换"
            else:
                if self._stop.is_set():
                    raise RuntimeError("会话正在关闭，未发送切线请求")
                if may_dispatch is not None and not may_dispatch():
                    raise RuntimeError("切线条件已取消，未发送切线请求")
                # 调用可能超时，只有回读确认才能认定切换成功。
                dispatched = True
                if may_dispatch is None:
                    raw = bridge.change_map_line(scene_address=scene, line=line)
                else:
                    raw = bridge.change_map_line(scene_address=scene, line=line, may_dispatch=may_dispatch)
                result = json.loads(raw)
                if result.get("state") != "dispatched":
                    raise RuntimeError(f"调用结果不明：{result}；请在游戏中确认，勿重复发送")
                deadline = time.monotonic() + 30
                last = None
                while time.monotonic() < deadline and not self._stop.wait(1):
                    _, last = read_line()
                    if last and int(last.get("line") or 0) == line:
                        break
                else:
                    raise RuntimeError(f"请求已派发，但未确认切换成功；最后读取：{last.get('line') if last else '不可用'}")
                message = f"切换成功：当前 {line} 线"
            self._emit("result", {"ok": True, "action": "切换线路", "message": message})
        except Exception as exc:
            prefix = "切线未确认" if dispatched else "切线失败"
            self._emit("result", {"ok": False, "action": "切换线路", "message": f"{prefix}：{exc}"})

    def teleport_forward(self, distance: float) -> None:
        value = float(distance)
        if not math.isfinite(value) or not FORWARD_MIN <= value <= FORWARD_MAX:
            raise ValueError(f"向前距离必须在 {FORWARD_MIN:g} 到 {FORWARD_MAX:g} 之间")
        self._require_usable()
        self._submit("position", "向前瞬移", lambda: self._do_forward(value))

    def teleport_to_npc(self, point_id: int) -> None:
        point_id = int(point_id)
        self._require_usable()
        self._submit("position", "NPC瞬移", lambda: self._do_npc(point_id))

    def teleport_near(self, position: tuple[float, float, float]) -> None:
        """瞬移到 Boss/怪物点位附近：自动退让 2 米并夹到可行走网格内。"""
        if not all(math.isfinite(value) and abs(value) <= 100_000 for value in position):
            raise ValueError("目标坐标必须是有限且合理的数值")
        self._require_usable()
        target = (float(position[0]), float(position[1]), float(position[2]))
        self._submit("position", "点位瞬移", lambda: self._do_teleport_near(target))

    def send_chat(self, channel: int, text: str, to: str = "", *,
                  timeout: float = 8.0) -> dict[str, Any]:
        """派发聊天；私聊可指定名字/ID，省略对象时回复本号最近收到的私聊。"""
        from types import SimpleNamespace

        from tools.bag_acquisition import CHAT_PRIVATE, read_chat_messages

        content = str(text or "").strip()
        if not content:
            raise ValueError("聊天内容不能为空")
        self._require_usable()
        with self._state_lock:
            pm, bridge = self._pm, self._bridge
            scene, layout = self._scene_address, self._task_layout
        if pm is None or bridge is None or not scene or layout is None:
            raise RuntimeError("会话尚未就绪")
        target = 0
        target_label = ""
        if int(channel) == CHAT_PRIVATE:
            from tools.chat_targets import private_target
            from tools.bag_operations import read_role

            target_text = str(to or "").strip()
            reader = SimpleNamespace(pm=pm, bridge=bridge, layout=layout)
            _hero, own_id, own_name = read_role(reader, scene)
            rows = ([] if target_text.isdigit() else read_chat_messages(
                reader, scene, (CHAT_PRIVATE,), stable=False)[CHAT_PRIVATE])
            target, target_label = private_target(rows, target_text, own_name, own_id)
        raw = bridge.chat_send(scene_address=scene, channel=int(channel), text=content,
                              target_unit_id=target, timeout=timeout)
        try:
            payload = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            payload = {}
        if not isinstance(payload, dict) or payload.get("dispatched") is not True:
            raise RuntimeError(f"游戏未确认派发：{raw}")
        payload["target"] = target_label
        return payload

    def _do_teleport_near(self, position: tuple[float, float, float]) -> dict[str, Any]:
        target = self._npc_stand_position(position)
        result = teleport_to_coordinates(
            self._pm,
            self._bridge,
            self._task_reflection,
            target,
            scene_address=self._scene_address,
            move_binding=self._teleport_binding(),
        )
        self._record_teleport(result)
        result = dict(result)
        result["stand_target"] = list(target)
        return result

    def restore_position(self) -> None:
        self._require_usable()
        self._submit("position", "恢复上一步", self._do_restore)

    def capture_flight_point(self, name: str) -> None:
        """记录角色当前位置为当前地图的自定义飞行点。"""
        value = str(name or "").strip()
        if not value:
            raise ValueError("飞行点名称不能为空")
        if len(value) > 64:
            raise ValueError("飞行点名称不能超过 64 个字符")
        if any(ord(char) < 0x20 for char in value):
            raise ValueError("飞行点名称不能包含控制字符")
        self._require_usable()
        self._submit("points", "记录飞行点", lambda: self._do_capture_flight_point(value))

    def set_camera_height(self, height: float) -> None:
        value = float(height)
        if not math.isfinite(value) or not HEIGHT_MIN <= value <= HEIGHT_MAX:
            raise ValueError(f"视高必须在 {HEIGHT_MIN:g} 到 {HEIGHT_MAX:g} 之间")
        self._require_usable()
        self._submit("camera", "应用视高", lambda: self._do_set_camera(value))

    def reset_camera_height(self) -> None:
        self._require_usable()
        self._submit("camera", "重置视高", self._do_reset_camera)

    def set_camera_view(self, distance: float, height: float) -> None:
        dist, high = float(distance), float(height)
        if not math.isfinite(dist) or not CAMERA_DISTANCE_MIN <= dist <= CAMERA_DISTANCE_MAX:
            raise ValueError(
                f"视距必须在 {CAMERA_DISTANCE_MIN:g} 到 {CAMERA_DISTANCE_MAX:g} 之间"
            )
        if not math.isfinite(high) or not HEIGHT_MIN <= high <= HEIGHT_MAX:
            raise ValueError(f"视高必须在 {HEIGHT_MIN:g} 到 {HEIGHT_MAX:g} 之间")
        self._require_usable()
        self._submit("camera", "应用视距", lambda: self._do_set_camera_view(dist, high))

    def reset_camera_view(self) -> None:
        self._require_usable()
        self._submit("camera", "复原视距", self._do_reset_camera_view)

    def set_speed(self, speed: float) -> None:
        value = float(speed)
        if not math.isfinite(value) or not SPEED_MIN <= value <= SPEED_MAX:
            raise ValueError(f"速度必须在 {SPEED_MIN:g} 到 {SPEED_MAX:g} 之间")
        self._require_usable()
        self._submit("speed", "应用速度", lambda: self._do_set_speed(value))

    def reset_speed(self) -> None:
        self._require_usable()
        self._submit("speed", "重置速度", self._do_reset_speed)

    def apply_local_fashion(self, head_id: int = 0, body_id: int = 0,
                            timeout: float = 10.0) -> dict[str, Any]:
        """仅在自己客户端替换角色头/衣外观模型；0=恢复原外观。"""
        bridge = self._bridge
        scene = int(self._scene_address or 0)
        if bridge is None or not scene:
            raise RuntimeError("当前游戏会话尚未就绪")
        raw = bridge.local_fashion(
            scene_address=scene,
            head_config_id=int(head_id or 0),
            body_config_id=int(body_id or 0),
            timeout=timeout,
        )
        return json.loads(raw)

    def get_local_appearance_status(self, timeout: float = 5.0) -> dict[str, Any]:
        """读取当前角色本地外观数值/坐骑，用于上下马后自动恢复。"""
        bridge = self._bridge
        scene = int(self._scene_address or 0)
        if bridge is None or not scene:
            raise RuntimeError("当前游戏会话尚未就绪")
        raw = bridge.local_appearance_status(scene_address=scene, timeout=timeout)
        return json.loads(raw)

    def apply_local_weapon(self, weapon_id: int = 0,
                           timeout: float = 10.0) -> dict[str, Any]:
        """仅在自己客户端替换角色武器模型和自带光效；0=恢复原武器。"""
        bridge = self._bridge
        scene = int(self._scene_address or 0)
        if bridge is None or not scene:
            raise RuntimeError("当前游戏会话尚未就绪")
        raw = bridge.local_weapon(
            scene_address=scene,
            weapon_config_id=int(weapon_id or 0),
            timeout=timeout,
        )
        return json.loads(raw)

    def local_mount_for_riding_only(self) -> bool:
        """自动行动时只给真实骑乘套外观，未骑乘不创建预览模型。"""
        with self._state_lock:
            return bool(self._auto_farm or self._range_farm
                        or (self._dungeon is not None and self._dungeon.active)
                        or (self._mining is not None and self._mining.active))

    def apply_local_mount(self, mount_id: int = 0,
                          timeout: float = 10.0) -> dict[str, Any]:
        """仅替换自己客户端的坐骑外观；0=恢复游戏原来的外观。"""
        bridge = self._bridge
        scene = int(self._scene_address or 0)
        if bridge is None or not scene:
            raise RuntimeError("当前游戏会话尚未就绪")
        raw = bridge.local_mount(
            scene_address=scene,
            mount_config_id=int(mount_id or 0),
            mounted_only=self.local_mount_for_riding_only(),
            timeout=timeout,
        )
        return json.loads(raw)

    def set_farm_remote_attack_range(self, value: float) -> None:
        """设置挂机时远程攻击的距离（米）。"""
        distance = float(value)
        if not math.isfinite(distance) or not 1.0 <= distance <= 40.0:
            raise ValueError("远程攻击距离必须在 1 到 40 米之间")
        with self._state_lock:
            self._farm_remote_attack_range = distance

    def set_watch_guard(self, mode: str, *, name: str = "",
                        distance: float | None = None) -> str:
        """名单/内置监测的人靠近或提问时进入避让。

        ``near``：暂停寻路、原地站街，只打攻击距离内的怪；
        ``question``：暂停攻击，等用户处理（微信或面板恢复）。
        """
        kind = str(mode or "").strip().lower()
        if kind not in ("near", "question"):
            raise ValueError("避让模式只支持 near 或 question")
        now = time.monotonic()
        with self._state_lock:
            previous = self._watch_guard_mode
            if kind == "near" and previous == "question":
                # 已经停手了不再降级成站街，只刷新来人与距离。
                kind = "question"
            self._watch_guard_mode = kind
            if previous != kind:
                self._reset_counter_observation("监测避让")
            self._watch_guard_name = str(name or "").strip()
            self._watch_guard_distance = None if distance is None else float(distance)
            if kind == "question":
                self._watch_guard_resume_at = now + WATCH_GUARD_RESUME_SECONDS
                if previous != "question":
                    self._watch_guard_attack_released = False
            log = previous != kind
            if not log:
                log = kind == "question" and now - self._watch_guard_log_at >= 30.0
            if log:
                self._watch_guard_log_at = now
            target = self._watch_guard_name or "名单玩家"
            gap = self._watch_guard_distance
        if log:
            if kind == "question":
                message = f"{target} 在提问，已暂停攻击，等你处理（发「恢复挂机」可解除）"
            else:
                where = f"距离 {gap:g} 米，" if gap is not None else ""
                message = f"名单玩家 {target} {where}暂停寻路，原地站街"
            self._log("监测避让", message)
            if previous != kind:
                self._emit("notice", message)
        return self.watch_guard_text()

    def clear_watch_guard(self, mode: str = "", *, reason: str = "") -> bool:
        """解除避让；``mode`` 为空表示全部解除，返回状态是否真的变化。"""
        kind = str(mode or "").strip().lower()
        if kind and kind not in ("near", "question"):
            raise ValueError("避让模式只支持 near 或 question")
        with self._state_lock:
            previous = self._watch_guard_mode
            if not previous or (kind and previous != kind):
                return False
            self._watch_guard_mode = ""
            self._watch_guard_name = ""
            self._watch_guard_distance = None
            self._watch_guard_resume_at = 0.0
            self._watch_guard_attack_released = False
        note = f"：{reason}" if reason else ""
        message = ("恢复攻击" if previous == "question" else "解除站街，恢复寻路") + note
        self._log("监测避让", message)
        self._emit("notice", message)
        return True

    def watch_guard_state(self) -> str:
        with self._state_lock:
            return self._watch_guard_mode

    def watch_guard_text(self) -> str:
        with self._state_lock:
            mode = self._watch_guard_mode
            name = self._watch_guard_name
            gap = self._watch_guard_distance
        if mode == "question":
            return f"停手中（{name or '名单玩家'} 提问，等你处理）"
        if mode == "near":
            where = f" {gap:g} 米" if gap is not None else ""
            return f"站街中（{name or '名单玩家'}{where}）"
        return ""

    def _watch_guard_tick(self, now: float, *, range_enabled: bool) -> bool:
        """避让接管本轮挂机：站街只打附近的怪，提问则完全停手。"""
        with self._state_lock:
            mode = self._watch_guard_mode
            resume_at = self._watch_guard_resume_at
        if mode == "question" and now >= resume_at:
            # 来人已离开（面板会清 near）且没有再提问，自动恢复攻击。
            self.clear_watch_guard("question", reason="对方已离开且没有新提问")
            return False
        if not mode:
            return False
        # 站街：丢掉在途移动，避免旧的 A* 目标继续把人带走。
        self._range_farm_move = None
        self._range_farm_return = None
        self._range_farm_next_move = 0.0
        if mode == "question":
            if not self._watch_guard_attack_released:
                self._watch_guard_attack_released = True
                bridge = self._bridge
                scene = self._scene_address
                if bridge is not None and scene:
                    try:
                        bridge.pause_auto_attack(scene_address=scene, timeout=1.0)
                    except Exception:  # noqa: BLE001 — 停手失败也不继续主动攻击
                        pass
            return True
        self._tick_auto_farm(patrol=range_enabled, allow_move=False)
        return True

    def set_farm_heal(self, enabled: bool, value: float) -> None:
        threshold = float(value)
        if not math.isfinite(threshold) or not 1 <= threshold <= 99:
            raise ValueError("一气吞元功的血量阈值须在 1 到 99% 之间")
        with self._state_lock:
            self._farm_heal_enabled = bool(enabled)
            self._farm_heal_threshold = threshold
            if not enabled:
                self._farm_heal_pending = None

    def set_farm_meditation(self, enabled: bool) -> None:
        """设置两种挂机共用的空闲打坐开关。"""
        with self._state_lock:
            self._farm_meditation_enabled = bool(enabled)
            self._farm_meditation_retry_at = 0.0
            if not enabled:
                self._farm_recovery = None

    def set_farm_encounter_mining(self, enabled: bool) -> None:
        """仅设置巡图遇矿开关；采矿在会话线程中接管/收尾。"""
        with self._state_lock:
            self._farm_encounter_mining_enabled = bool(enabled)

    def _farm_encounter_mining_allowed(self) -> bool:
        dodge = self._farm_dodge
        return bool(
            self._farm_encounter_mining_enabled and self._range_farm and self._range_farm_wander
            and not self._stop.is_set() and self._phase == SessionPhase.READY
            and not self._farm_death_active and not self._farm_revive_recovery_pending
            and self._watch_guard_mode not in ("near", "question")
            and not (dodge is not None and (dodge.active or dodge.casting))
            and not self._farm_line_switch_pending and not self._counter_target
            and not self._farm_recovery and not self._farm_meditation_context
            and not (self._task_runner is not None and self._task_runner.is_running())
            and not (self._mining is not None and self._mining.active)
            and not (self._dungeon is not None and self._dungeon.active)
            and not self._navigation_lock_owner(self.pid))

    def _farm_encounter_mining_can_start(self, frame: dict[str, Any], now: float) -> bool:
        """巡图正在打怪/追怪或附近仍有待打怪时，不切去挖矿，避免来回抢。"""
        if self._range_farm_encounter is not None or self._range_farm_pursuit is not None:
            return False
        if self._auto_farm_attack_at and now - self._auto_farm_attack_at < FARM_ATTACK_INTERVAL * 2:
            return False
        snapshot = frame.get("snapshot")
        if snapshot is None:
            return True
        from tools.live_combat import name_tier, parsed_entities, parse_name_tiers
        player = frame.get("position")
        rows = parsed_entities(snapshot.entities)
        if len(rows) != len(snapshot.entities):
            return False
        tiers = parse_name_tiers(self._range_farm_name)
        for row, fields in rows:
            if (fields.get("config_type") != 3 or fields.get("is_dead")
                    or fields.get("is_disposed")):
                continue
            monster_name = str(row.get("name") or fields.get("name")
                               or fields.get("unit_name") or "")
            if name_tier(monster_name, tiers) is None:
                continue
            pos = fields.get("position")
            if (isinstance(pos, (tuple, list)) and len(pos) == 3
                    and math.hypot(pos[0] - player[0], pos[2] - player[2]) <= SEARCH_LOOKAHEAD):
                return False
        return True

    def _reset_encounter_farm_routes(self) -> None:
        """挖矿改变站位后重算追击路线，保留巡图簇及原目的地。"""
        self._clear_range_farm_pursuit()
        self._range_farm_return = None
        self._range_farm_encounter = None
        self._range_farm_next_move = 0.0
        self._auto_farm_last_target = self._auto_farm_last_unit = 0
        self._auto_farm_hp = None
        self._auto_farm_attack_at = 0.0
        self._auto_farm_next_at = 0.0
        self._farm_mounted_opening = None
        self._farm_last_hit_release()

    def _tick_farm_encounter_mining(self, now: float) -> bool:
        controller = self._farm_encounter_mining
        if not self._farm_encounter_mining_allowed():
            if controller is not None and controller.run is not None:
                controller.cancel("遇矿挖矿已关闭或挂机状态变化")
            return False
        if self._pm is None or self._bridge is None or self._position is None:
            return False
        if now < self._farm_encounter_mining_retry_at:
            return False
        try:
            if controller is None:
                from app.core.encounter_mining import EncounterMining
                self._farm_encounter_mining = controller = EncounterMining(self)
            return controller.tick(now)
        except _FarmDodgePriority:
            if controller is not None:
                controller.cancel("躲避优先，结束本次遇矿挖矿")
            raise
        except Exception as exc:  # 单块矿失败应归还挂机，不能一直压住打怪。
            self._farm_encounter_mining_retry_at = now + 5.0
            if controller is not None:
                controller.cancel(f"本次采矿异常，恢复打怪：{exc}")
            self._log("遇矿挖矿", f"已跳过本次矿点：{exc}", level=logging.WARNING)
            return False

    def set_farm_meditation_threshold(self, value: float) -> None:
        threshold = float(value)
        if not math.isfinite(threshold) or not 1 <= threshold <= 99:
            raise ValueError("打坐血量阈值必须在 1 到 99% 之间")
        with self._state_lock:
            self._farm_meditation_threshold = threshold

    def set_farm_last_hit(self, enabled: bool) -> None:
        """设置普通挂机的抢尾刀；开启时读上次学到的参数，关闭时存盘。"""
        with self._state_lock:
            self._farm_last_hit_enabled = bool(enabled)
            if not enabled:
                self._farm_last_hit_holding = False
                self._farm_last_hit_hold_target = 0
        if enabled:
            self._last_hit_profile_data()
        else:
            self._last_hit_save(force=True)
            self._last_hit_tracks.clear()
            self._last_hit_pending.clear()
            self._last_hit_missed.clear()
            self._last_hit_aimed_target = 0
            self._last_hit_aimed_at = 0.0

    def set_auto_farm(
        self,
        enabled: bool,
        *,
        name_filter: str = "",
        elite_mode: str = "ignore",
        hate_radius: float = 20.0,
        range_limit: float = 0.0,
    ) -> None:
        """开启/关闭普通挂机（站桩，不自动移动）。

        ``name_filter`` 支持 ``青龙帮众~鹰喙龟`` 的优先级语法，留空表示攻击全部怪物；
        ``elite_mode``：``ignore`` 不处理 / ``avoid`` 走出仇恨范围等待 /
        ``fight`` 照常攻击并在红圈预警时后撤。``hate_radius`` 用于避让判定。
        ``range_limit`` 预留给后续的范围挂机（>0 时只攻击该范围内的怪）。
        """
        if enabled and self._dungeon is not None and self._dungeon.active:
            raise RuntimeError("请先停止副本，再开启挂机")
        if enabled and self._mining is not None and self._mining.active:
            raise RuntimeError("请先停止野矿，再开启挂机")
        if enabled:
            value = max(0.0, float(range_limit or 0.0))
            mode = str(elite_mode or "ignore").strip().lower()
            if mode not in FARM_ELITE_MODES:
                raise ValueError(f"未知的精英处理方式: {elite_mode}")
            hate = float(hate_radius or 20.0)
            if not 5.0 <= hate <= 60.0:
                raise ValueError("精英仇恨范围必须在 5 到 60 米之间")
            if self.watch_guard_state() == "question":
                self.clear_watch_guard("question", reason="用户要求恢复挂机")
        else:
            self.clear_watch_guard(reason="挂机已关闭")
        with self._state_lock:
            if self._auto_farm != bool(enabled):
                self._reset_counter_observation()
            self._auto_farm = bool(enabled)
            self._counter_travel_motion = None
            self._maintenance_generation += 1
            self._maintenance_next = 0.0
            if enabled:
                self._auto_farm_name = str(name_filter or "").strip()
                self._auto_farm_range = value
                self._auto_farm_elite_mode = mode
                self._auto_farm_hate_radius = hate
            else:
                value = self._auto_farm_range
                mode = self._auto_farm_elite_mode
                hate = self._auto_farm_hate_radius
            self._auto_farm_next_at = 0.0
            self._auto_farm_last_target = 0
            self._auto_farm_last_unit = 0
            self._auto_farm_last_name = ""
            self._auto_farm_hp = None
            self._auto_farm_hp_at = 0.0
            self._auto_farm_damage_log_at = 0.0
            self._auto_farm_skip = {}
            self._farm_first_hurt_log_at = 0.0
            self._farm_target_values = FarmTargetValues()
            self._farm_target_value_log_at = 0.0
            self._farm_point_sample_at = {}
            self._auto_farm_counter = 0
            self._auto_farm_attack_at = 0.0
            self._auto_farm_idle_logged = False
            self._farm_meditation_context = None
            self._farm_recovery = None
            self._farm_meditation_retry_at = 0.0
            self._auto_farm_avoiding = False
            self._auto_farm_anchor = None
            self._auto_farm_avoid_clear_at = 0.0
            self._auto_farm_move_at = 0.0
            self._auto_farm_move_error_at = 0.0
            self._auto_farm_elite_hp = {}
            self._auto_farm_warn_seen = {}
            self._auto_farm_effect_paths = set()
            self._auto_farm_dodge_at = 0.0
            self._auto_farm_dodge_side = 1
            self._auto_farm_pending_warnings = {}
            self._nav_pause_logged = False
        if self._farm_dodge is not None and not self._farm_dodge_allowed():
            self._farm_dodge.set_enabled(False)
        name_note = self._auto_farm_name or "全部"
        elite_note = {
            "ignore": "不处理",
            "avoid": f"避让({hate:g}m)",
            "fight": "攻击+躲技能",
        }[mode]
        range_note = f"{value:g}m" if value > 0 else "不限"
        self._log(
            "挂机",
            f"{'开启' if enabled else '关闭'}：名称={name_note}，精英={elite_note}，范围={range_note}",
        )
        self._emit(
            "notice",
            f"普通挂机已{'开启' if enabled else '关闭'}（名称={name_note}，精英={elite_note}）",
        )

    def set_range_farm(
        self,
        enabled: bool,
        *,
        name_filter: str = "",
        range_limit: float = 25.0,
        elite_mode: str = "ignore",
        hate_radius: float = 20.0,
    ) -> None:
        """开启/关闭范围挂机：范围内 A* 走到怪身边，超出范围走回开启点。

        与普通挂机相互独立；同时开启时范围挂机的移动逻辑优先。
        """
        if enabled and self._dungeon is not None and self._dungeon.active:
            raise RuntimeError("请先停止副本，再开启挂机")
        if enabled and self._mining is not None and self._mining.active:
            raise RuntimeError("请先停止野矿，再开启挂机")
        if enabled:
            value = float(range_limit or 25.0)
            if not math.isfinite(value) or not 5.0 <= value <= 100.0:
                raise ValueError("范围挂机半径必须在 5 到 100 米之间")
            mode = str(elite_mode or "ignore").strip().lower()
            if mode not in FARM_ELITE_MODES:
                raise ValueError(f"未知的精英处理方式: {elite_mode}")
            hate = float(hate_radius or 20.0)
            if not 5.0 <= hate <= 60.0:
                raise ValueError("精英仇恨范围必须在 5 到 60 米之间")
            if self.watch_guard_state() == "question":
                self.clear_watch_guard("question", reason="用户要求恢复挂机")
        else:
            self.clear_watch_guard(reason="挂机已关闭")
        with self._state_lock:
            if self._range_farm != bool(enabled):
                self._reset_counter_observation()
            self._range_farm = bool(enabled)
            self._counter_travel_motion = None
            self._farm_meditation_context = None
            self._farm_recovery = None
            self._farm_meditation_retry_at = 0.0
            self._maintenance_generation += 1
            self._maintenance_next = 0.0
            if enabled:
                self._range_farm_name = str(name_filter or "").strip()
                self._range_farm_range = value
                self._auto_farm_elite_mode = mode
                self._auto_farm_hate_radius = hate
            else:
                value = self._range_farm_range
            self._range_farm_anchor = None
            self._range_farm_next_move = 0.0
            self._range_farm_retry = None
            self._range_farm_retry_target = 0
            self._range_farm_retry_blocked.clear()
            self._range_farm_unstick.clear()
            self._range_farm_empty_since = None
            self._range_farm_return = None
            self._farm_mount = None
            self._farm_mounted_opening = None
            self._farm_mount_at = 0.0
            self._range_farm_pursuit = None
            self._range_farm_last_target = None
            self._range_farm_move = None
            self._range_farm_learned_range = None
            self._range_farm_log_at = 0.0
            self._range_farm_approach_at = 0.0
            self._nav_pause_logged = False
            self._range_farm_wander_pool = []
            self._range_farm_wander_index = -1
            self._range_farm_wander_map = 0
            self._range_farm_wander_key = None
            self._range_farm_wander_idle_since = 0.0
            self._range_farm_wander_prev_anchor = None
            self._range_farm_wander_pool_dirty = False
            self._range_farm_wander_seen = False
            self._range_farm_encounter = None
            self._range_farm_empty_since = None
            self._range_farm_wander_empty_cycle = 0
            self._range_farm_wander_visited = set()
            self._range_farm_wander_bad = {}
            self._range_farm_wander_stalls = {}
            self._range_farm_line_next_at = 0.0
        if self._farm_dodge is not None and not self._farm_dodge_allowed():
            self._farm_dodge.set_enabled(False)
        name_note = self._range_farm_name or "全部"
        self._log(
            "范围挂机",
            f"{'开启' if enabled else '关闭'}：名称={name_note}，半径={value:g}m",
        )
        self._emit(
            "notice",
            f"范围挂机已{'开启' if enabled else '关闭'}"
            f"（名称={name_note}，半径={value:g}m，超出后走回开启点）",
        )

    def set_farm_elite_mode(self, mode: str) -> None:
        """普通、范围、巡图共用；面板切换后下一 tick 生效。"""
        if mode not in FARM_ELITE_MODES:
            raise ValueError(f"未知的精英处理方式: {mode}")
        with self._state_lock:
            self._auto_farm_elite_mode = mode
            self._auto_farm_next_at = 0.0
            self._auto_farm_idle_logged = False
            if mode != "avoid":
                self._auto_farm_avoiding = False
        if self._farm_dodge is not None and not self._farm_dodge_allowed():
            self._farm_dodge.set_enabled(False)
        self._log("挂机", f"精英处理：{mode}（攻击时自动躲技能并采集训练记录）")

    def set_counter_attack(self, enabled: bool, hits: int = 2) -> None:
        """自动反击开关：记录频道确认被同一玩家打中 ``hits`` 次后反击。"""
        value = int(hits)
        if not 1 <= value <= 5:
            raise ValueError("反击次数必须在 1 到 5 之间")
        with self._state_lock:
            was = bool(self._counter_attack)
            self._counter_attack = bool(enabled)
            self._counter_hits = value
            if not self._counter_attack:
                self._counter_travel_motion = None
                self._reset_counter_observation("自动反击关闭")
        if self._counter_attack != was:
            self._log("挂机", "自动反击：已开启" if self._counter_attack
                      else "自动反击：已关闭")

    def set_farm_loot_drops(self, enabled: bool) -> None:
        """自动拾取地面掉落盒：只捡自己的或队伍共享的，走近自动进包。"""
        with self._state_lock:
            was = bool(self._farm_loot_drops)
            self._farm_loot_drops = bool(enabled)
            self._loot_eligible.clear()
            self._loot_skip.clear()
            self._loot_hold_unit = 0
            self._loot_hold_until = 0.0
            self._loot_move_at = 0.0
            self._loot_pick_at = 0.0
            self._loot_scan_at = 0.0
            self._loot_diag_had_target = False
        if self._farm_loot_drops != was:
            self._log("挂机", "自动拾取掉落盒：已开启（自己的/队伍共享）"
                      if self._farm_loot_drops else "自动拾取掉落盒：已关闭")

    def set_auto_deal(self, enabled: bool, prices: dict[str, float] | None = None) -> None:
        """自动交易（收货模式）：按物品名定价收物品，两段锁定确认。"""
        with self._state_lock:
            was = bool(self._auto_deal)
            self._auto_deal = bool(enabled)
            if prices is not None:
                self._auto_deal_prices = {
                    str(name).strip(): float(value)
                    for name, value in prices.items() if str(name).strip()}
            if not self._auto_deal:
                self._auto_deal_skip.clear()
                self._auto_deal_accept_for = 0
                self._auto_deal_accept_tries = 0
                self._auto_deal_signature = ()
                self._auto_deal_confirm_sent = False
                self._auto_deal_last_deal = None
                self._auto_deal_recorded_for = 0
                self._auto_deal_cancelled_for = 0
        if self._auto_deal != was:
            self._log("自动交易", "已开启（按定价表收物品，未配置=只收不付）"
                      if self._auto_deal else "已关闭")

    def set_auto_deal_prices(self, prices: dict[str, float]) -> None:
        with self._state_lock:
            self._auto_deal_prices = {
                str(name).strip(): float(value)
                for name, value in prices.items() if str(name).strip()}

    def auto_deal_status(self) -> dict[str, Any]:
        """面板/微信读取的自动交易状态（只读，无副作用）。"""
        with self._state_lock:
            deal = dict(self._auto_deal_last_deal or {})
            return {
                "enabled": bool(self._auto_deal),
                "prices": dict(self._auto_deal_prices),
                "unit_id": int(deal.get("unit_id") or 0),
                "name": str(deal.get("name") or ""),
                "request_state": int(deal.get("request_state") or 0),
                "state": int(deal.get("state") or 0),
                "deal_type": int(deal.get("deal_type") or 0),
                "my_lock": bool(deal.get("my_lock")),
                "he_lock": bool(deal.get("he_lock")),
                "my_confirm": bool(deal.get("my_confirm")),
                "he_confirm": bool(deal.get("he_confirm")),
                "due": int(self._auto_deal_last_due),
                "paid": int(self._auto_deal_last_paid),
            }

    def auto_deal_recent(self, limit: int = 10) -> list[dict[str, Any]]:
        from tools import auto_deal_settings

        return list(auto_deal_settings.load_settings().get("last_deals") or [])[:limit]

    def set_range_farm_wander(self, enabled: bool, *, dwell: float | None = None) -> None:
        """游走模式：按本地刷怪点聚成的簇全图轮巡，替代固定挂机点。"""
        value = None
        if dwell is not None:
            value = float(dwell)
            if not math.isfinite(value) or not 0.5 <= value <= 30.0:
                raise ValueError("游走停留时间必须在 0.5 到 30 秒之间")
        with self._state_lock:
            self._range_farm_wander = bool(enabled)
            if value is not None:
                self._range_farm_wander_dwell = value
            self._range_farm_wander_pool = []
            self._range_farm_wander_index = -1
            self._range_farm_wander_map = 0
            self._range_farm_wander_key = None
            self._range_farm_wander_idle_since = 0.0
            self._range_farm_wander_prev_anchor = None
            self._range_farm_wander_pool_dirty = False
            self._range_farm_wander_seen = False
            self._range_farm_encounter = None
            self._range_farm_empty_since = None
            self._range_farm_wander_empty_cycle = 0
            self._range_farm_wander_visited = set()
            self._range_farm_wander_bad = {}
            self._range_farm_wander_stalls = {}
            self._clear_range_farm_pursuit()
            self._range_farm_next_move = 0.0
            self._range_farm_return = None
            if self._range_farm:
                self._range_farm_anchor = None
        self._log("巡图", f"游走模式{'开启' if enabled else '关闭'}（按刷怪簇轮巡）")
        self._emit("notice", f"范围挂机游走已{'开启' if enabled else '关闭'}")

    def set_farm_death_line_switch(self, enabled: bool) -> None:
        with self._state_lock:
            self._farm_death_line_switch = bool(enabled)
            if not enabled:
                self._farm_line_deaths = 0
                self._farm_line_death_at = 0.0
                self._farm_line_switch_pending = False

    def set_range_farm_line_auto(self, enabled: bool, *, interval: float | None = None,
                                 line_max: int | None = None) -> None:
        """定时切线：每隔 ``interval`` 秒随机切到范围内另一条线。

        原来按“整圈无怪”触发，实际巡图簇多、走完一圈很久，几乎不会命中；
        改成按时间切线（默认 2 小时，面板可调）。到点只避开“正在打这只怪”，
        留着打完再切；间隔从本次设置/开启挂机开始重新计时。
        候选线路为 1~``line_max``，每次随机排除当前线和本轮失败过的线路。
        """
        value = None
        if interval is not None:
            value = float(interval)
            if not math.isfinite(value) or not 300.0 <= value <= 43200.0:
                raise ValueError("切线间隔必须在 5 到 720 分钟之间")
        max_line = None
        if line_max is not None:
            if isinstance(line_max, bool):
                raise ValueError("最大线路必须是 2 到 999 之间的整数")
            try:
                max_line = int(line_max)
            except (TypeError, ValueError) as exc:
                raise ValueError("最大线路必须是 2 到 999 之间的整数") from exc
            if not 2 <= max_line <= 999:
                raise ValueError("最大线路必须是 2 到 999 之间的整数")
        with self._state_lock:
            self._range_farm_line_auto = bool(enabled)
            if value is not None:
                self._range_farm_line_interval = value
            if max_line is not None:
                self._range_farm_line_max = max_line
            # 0 = 尚未排期：下一 tick 按当前间隔重新计时，开启后不会立刻切线。
            self._range_farm_line_next_at = 0.0
            interval_note = self._range_farm_line_interval
            max_line_note = self._range_farm_line_max
        self._log(
            "范围挂机",
            f"定时切线{'开启' if enabled else '关闭'}"
            f"（每 {interval_note / 60.0:.0f} 分钟一次，线路在 1~{max_line_note} 中随机并排除当前线，"
            f"正在打的怪会先打完再切）",
        )
        self._emit("notice", f"定时切线已{'开启' if enabled else '关闭'}")

    # ── 自动放心镜道具（挂机页共用）──────────────────────────────

    def set_farm_maintenance(self, *, revive: bool, repair: bool, repair_percent: float,
                             lock: bool, keep: tuple[str, ...], interval: float = 30.0,
                             sell: bool = False, sell_free: int = 10, sell_target: int = 20,
                             keep_names: tuple[str, ...] = (), keep_qualities: tuple[int, ...] = ()) -> None:
        """配置普通、范围挂机和自动副本共用的保障。"""
        percent, seconds = float(repair_percent), float(interval)
        names = tuple(dict.fromkeys(str(x).strip() for x in keep if str(x).strip()))
        if not math.isfinite(percent) or not 0 < percent <= 100:
            raise ValueError('修理耐久阈值必须大于 0 且不超过 100%')
        if not math.isfinite(seconds) or not 5 <= seconds <= 3600:
            raise ValueError('检查间隔必须在 5 到 3600 秒之间')
        item_names = tuple(dict.fromkeys(str(x).strip() for x in keep_names if str(x).strip()))
        qualities = tuple(dict.fromkeys(int(x) for x in keep_qualities))
        if any(x < 1 or x > 10 for x in qualities):
            raise ValueError('装备品质无效')
        if (lock or sell) and not (names or item_names or qualities):
            raise ValueError('启用出售时请至少设置一项保留条件')
        free, target = int(sell_free), int(sell_target)
        if not 0 <= free < target <= 600:
            raise ValueError('出售目标空位必须大于触发空位，且不超过 600')
        with self._state_lock:
            if self._maintenance_uncertain and (revive or repair or lock):
                raise RuntimeError('上次操作结果不明，请核对游戏状态后重新建立会话')
            self._maintenance_settings = {'revive': bool(revive), 'repair': bool(repair),
                'repair_percent': percent, 'lock': bool(lock), 'keep': names, 'interval': seconds,
                'sell': bool(sell), 'sell_free': free, 'sell_target': target,
                'keep_names': item_names, 'keep_qualities': qualities}
            self._maintenance_generation += 1
            self._maintenance_next = 0.0
        self._log('挂机保障', '设置已应用；普通、范围挂机和自动副本运行时共用')

    def _maintenance_running(self) -> bool:
        return bool(self._auto_farm or self._range_farm
                    or (self._mining is not None and self._mining.active)
                    or (self._dungeon is not None and self._dungeon.active))

    def _maintenance_allowed(self, generation: int, scene: int, *, allow_uncertain: bool = False) -> bool:
        with self._state_lock:
            return (not self._stop.is_set() and (allow_uncertain or not self._maintenance_uncertain)
                    and self._maintenance_generation == generation
                    and self._maintenance_running()
                    and self._phase == SessionPhase.READY and self._scene_address == scene)

    def _schedule_farm_maintenance(self, now: float) -> None:
        with self._state_lock:
            settings = dict(self._maintenance_settings)
            if (not self._maintenance_running()
                    or self._phase != SessionPhase.READY or not self._scene_address
                    or (self._maintenance_thread and self._maintenance_thread.is_alive())):
                return
            if self._maintenance_uncertain and not settings['sell'] and (not settings['revive'] or self._revive_uncertain):
                return
            regular = (settings['revive'] or (settings['repair'] and not self._maintenance_uncertain)) and now >= self._maintenance_next
            sale = settings['sell'] and now >= self._sale_next
            # 保障工作流与移动/战斗并行；桥接只在每条请求期间串行。
            # 回执等待由独立保障线程承担，不因赶路推迟整轮检查。
            self._sale_deferred_since = 0.0
            if not regular and not sale:
                return
            if regular:
                self._maintenance_next = now + settings['interval']
            if sale:
                self._sale_next = now + 5.0
            settings['revive'] = settings['revive'] and regular and not self._maintenance_uncertain and not self._revive_uncertain
            settings['repair'] = settings['repair'] and regular and not self._maintenance_uncertain
            settings['sell'] = bool(sale)
            generation, scene = self._maintenance_generation, self._scene_address
            worker = threading.Thread(target=self._run_farm_maintenance,
                                      args=(generation, scene, settings), daemon=True,
                                      name=f'xyjz-maintenance-{self.pid}')
            self._maintenance_thread = worker
            worker.start()

    def _maintenance_log(self, action: str, message: str, *, ok: bool = True) -> None:
        # Maintenance records are shared by all open game processes.  Include
        # the owning PID in the disk log so multi-instance failures can be
        # attributed to the correct character without changing the UI payload.
        detail = f'PID {self.pid} {action}：{message}'
        if ok:
            self._log('挂机保障', detail)
        else:
            self._log('挂机保障', detail, level=logging.WARNING)
        self._emit('result', {'action': f'挂机保障·{action}', 'message': message, 'ok': ok})

    def _clear_revive_uncertainty(self, reason: str) -> None:
        """有存活旁证时解除“复活结果不明”，不用重启助手或重新建立会话。"""
        with self._state_lock:
            if not self._revive_uncertain:
                return
            self._revive_uncertain = False
            self._maintenance_uncertain = False
            self._revive_move_samples = 0
        self._maintenance_log('复活', f'{reason}，已确认角色存活，恢复自动保障')

    def _note_revive_movement(self, previous: Any) -> None:
        """复活后连续有坐标变动也说明角色已经活了，不必等死亡字节刷新。"""
        if not self._revive_uncertain:
            self._revive_move_samples = 0
            return
        current = self._position
        if previous is None or current is None:
            return
        try:
            moved = math.dist(previous, current) >= 0.5
        except (TypeError, ValueError):
            return
        if not moved:
            return
        self._revive_move_samples += 1
        if self._revive_move_samples >= 2:
            self._clear_revive_uncertainty('复活后连续坐标变动')

    def _run_farm_maintenance(self, generation: int, scene: int, settings: dict[str, Any]) -> None:
        """Separate connection keeps slow reads and response waits off the combat loop."""
        from memory.session import ProcessSession
        from memory.xyjz_bridge import XyjzBridge
        from tools.bag_operations import OutcomeUnknown, _index, lock_one_direct, read_role
        from tools.bag_preview import BagReader, BagSnapshotChanged
        from tools.bag_repair_preview import RepairCancelled, dispatch_repair, repair_once, repair_snapshot
        from tools.bag_sell_operations import SaleRejected, prepare_sale_channel, sell_one
        from tools.bag_policy import protection_reasons
        from tools.bag_acquisition import read_system_messages, correlate
        from tools.bag_change_probe import read_bag_identities
        from tools.mail_object_reader import _read, _read_ptr

        pm = bridge = None
        sale_locked = False
        action = '检查'
        allowed = lambda allow_uncertain=False: self._maintenance_allowed(generation, scene, allow_uncertain=allow_uncertain)
        allowed_revive = lambda: (not self._revive_uncertain
                                  and self._maintenance_allowed(generation, scene, allow_uncertain=True))
        try:
            if not ((allowed_revive() if settings.get('revive') else allowed()) or (settings.get('sell') and allowed(True))) or self._bridge_info is None:
                return
            pm = ProcessSession(self.pid).open()
            bridge = XyjzBridge(self.pid, build_id=self._bridge_info.build_id)
            bridge.open()
            bridge.ping()
            reader = BagReader(pm, bridge, reflection=self._task_reflection)
            hero, role_id, role_name = read_role(reader, scene)
            dead = _read(pm, hero + 127, 1)
            if dead not in (b'\x00', b'\x01'):
                raise RuntimeError('角色死亡状态不可读取')
            self._record_death_state(scene, hero, dead)
            if dead == b'\x01':
                self._sale_baseline = None
                if (self._dungeon is not None and self._dungeon.active) or not settings['revive'] or not allowed_revive():
                    return
                action = '复活'
                self._maintenance_log(action, '检测到角色死亡，等待游戏复活界面免费复活')
                try:
                    # 死亡后游戏会先弹出复活倒计时（地图 ReviveTime，红名 RedReviveTime）。
                    # 倒计时结束前发 Revive 会被当作付费立即复活，所以这里轮询桥接状态，
                    # 等倒计时结束、免费复活就绪后才派发；若游戏自动复活则直接确认存活。
                    deadline = None
                    window_missing_since = time.monotonic()
                    wait_logged = False
                    while True:
                        if not allowed_revive():
                            return
                        try:
                            result = json.loads(bridge.revive(scene_address=scene, hero_address=hero))
                        except Exception as exc:
                            raise OutcomeUnknown('复活请求结果未知') from exc
                        if not isinstance(result, dict):
                            raise OutcomeUnknown('复活响应格式无效')
                        if result.get('alive') is True:
                            self._record_death_state(scene, hero, b'\x00')
                            self._maintenance_log(action, '复活成功，已确认角色存活')
                            return
                        if result.get('dispatched') is True:
                            break
                        if 'ready' not in result and 'window' not in result:
                            # 旧版桥接或异常响应：没有状态信息时按未确认派发处理。
                            raise OutcomeUnknown('复活未确认派发')
                        if result.get('ready') is True:
                            raise OutcomeUnknown('复活未确认派发')
                        now_mono = time.monotonic()
                        if result.get('window'):
                            countdown_ms = int(result.get('countdown_ms') or 0)
                            if countdown_ms > 0:
                                limit = now_mono + countdown_ms / 1000.0 + 20.0
                                if deadline is None or limit > deadline:
                                    deadline = limit
                                if not wait_logged:
                                    wait_logged = True
                                    self._maintenance_log(
                                        action,
                                        f'等待游戏复活倒计时，约 {max(1, round(countdown_ms / 1000))} 秒后免费复活')
                            elif deadline is None:
                                deadline = now_mono + 40.0
                        elif now_mono - window_missing_since >= 12.0:
                            raise RuntimeError('未发现游戏复活界面，未发起复活')
                        if deadline is not None and now_mono >= deadline:
                            raise RuntimeError('等待游戏复活界面免费复活超时')
                        time.sleep(.25)
                    for _ in range(30):
                        time.sleep(.2)
                        if read_role(reader, scene) != (hero, role_id, role_name):
                            raise OutcomeUnknown('复活后角色或场景变化')
                        if _read(pm, hero + 127, 1) == b'\x00':
                            self._record_death_state(scene, hero, b'\x00')
                            self._maintenance_log(action, '复活成功，已确认角色存活')
                            return
                    raise OutcomeUnknown('复活结果未确认')
                except OutcomeUnknown:
                    raise
            if settings['repair'] and allowed():
                action = '修理'
                try:
                    snapshot = repair_snapshot(reader, scene, role_name)
                except RuntimeError as exc:
                    self._maintenance_log(action, f'无法检查装备：{exc}', ok=False)
                    snapshot = None
                damaged = bool(snapshot) and any(x['durability'] * 100 <= settings['repair_percent'] * x['maximum']
                              and x['durability'] < x['maximum'] for x in snapshot['equipped'])
                if damaged and not snapshot['hammer_count']:
                    self._maintenance_log(action, '达到修理条件，但背包没有天宫金锤', ok=False)
                if damaged and snapshot['hammer_count']:
                    self._maintenance_log(action, f"装备耐久达到 {settings['repair_percent']:g}% 的修理条件，准备使用天宫金锤")
                    def dispatch(current_scene: int, current: dict) -> None:
                        if not allowed():
                            raise RepairCancelled('自动保障已停止，未发起修理')
                        if not any(x['durability'] * 100 <= settings['repair_percent'] * x['maximum']
                                   and x['durability'] < x['maximum'] for x in current['equipped']):
                            raise RepairCancelled('装备耐久不再满足修理条件，未发起修理')
                        dispatch_repair(reader, current_scene, current)
                    try:
                        repair_once(reader, scene, role_name, dispatch)
                    except OutcomeUnknown as exc:
                        # 单次修理结果不明只跳过本轮，不暂停后续保障。
                        self._maintenance_log(action, f'结果不明，本轮修理已跳过：{exc}', ok=False)
                    else:
                        self._maintenance_log(action, '金锤修理成功，装备耐久已确认')
            if settings.get('sell') and allowed(True):
                action = '出售'
                sale_locked = self._bag_operation_lock.acquire(blocking=False)
                if not sale_locked:
                    # 不更新基线或消费装备候选，下一轮继续处理。
                    return
                if bridge.build_id < 2026112804:
                    raise RuntimeError('消息触发出售需要新版桥，请重启游戏')
                key = (generation, scene, role_id)
                if self._sale_candidates_key != key:
                    self._sale_candidates_key = key
                    self._sale_candidates.clear()
                keep = tuple(settings['keep'])
                keep_names = tuple(settings.get('keep_names', ()))
                keep_qualities = tuple(settings.get('keep_qualities', ()))
                try:
                    messages = read_system_messages(reader, scene)
                    identities = read_bag_identities(reader, scene)
                except BagSnapshotChanged:
                    raise
                except Exception:
                    self._sale_baseline = None
                    raise
                previous = self._sale_baseline
                targets = []
                if previous and previous[0] == key:
                    previous_messages, previous_items = previous[1:]
                    new_ids = set(identities) - set(previous_items)
                    old_message_ids = {entry[0] for entry in previous_messages}
                    new_messages = [entry for entry in messages if entry[0] not in old_message_ids]
                    if new_ids and new_messages:
                        rows = list(_index(reader.inspect(scene, keep)).values())
                        targets = correlate(previous_messages, messages, previous_items, identities, rows)
                self._sale_baseline = (key, messages, identities)
                self._sale_candidates.update((row['item_id'], row) for row in targets)
                # 未派发的候选跨轮保留；只来自获得通知，不扫描出售旧装备。
                self._sale_candidates = {ident: row for ident, row in self._sale_candidates.items()
                                         if ident in identities}
                if not self._sale_channel_ready:
                    if prepare_sale_channel(bridge):
                        self._maintenance_log(action, '已读取迟到或上次会话的出售回执，恢复通知出售')
                    self._sale_channel_ready = True
                for row in list(self._sale_candidates.values()):
                    if not allowed(True):
                        return
                    if not self._sale_channel_ready:
                        # 上一件结果不明时先读回执；等待期间不派发下一件。
                        prepare_sale_channel(bridge)
                        self._sale_channel_ready = True
                    details = '、'.join(attr['name'] for attr in row['attributes']) or '无附加词条'
                    reasons = protection_reasons(row, keep_names, keep_qualities)
                    if row['locked'] or reasons:
                        self._sale_candidates.pop(row['item_id'], None)
                        why = '已锁定' if row['locked'] else '、'.join(reasons)
                        self._maintenance_log(action, f"跳过 {row['name']}（{row['item_id']}；词条：{details}；{why}）")
                        continue
                    self._maintenance_log(action, f"准备出售 {row['name']}（{row['item_id']}；词条：{details}）")
                    try:
                        result = sell_one(reader, scene, row['item_id'], expected_role=role_name,
                                          keep=keep, direct=True, may_dispatch=lambda: allowed(True),
                                          is_protected=lambda item: bool(protection_reasons(item, keep_names, keep_qualities)))
                    except BagSnapshotChanged:
                        # 仅在派发前会抛出快照错误；候选留到下一轮。
                        raise
                    except SaleRejected as exc:
                        self._sale_candidates.pop(row['item_id'], None)
                        self._maintenance_log(action, f"跳过 {row['name']}（{row['item_id']}；{exc}）")
                        continue
                    except OutcomeUnknown as exc:
                        # 此件一旦可能已派发就不自动重发；结果不明只补查回执。
                        self._sale_candidates.pop(row['item_id'], None)
                        self._sale_channel_ready = False
                        self._maintenance_log(action, f"跳过 {row['name']}（{row['item_id']}；结果不明：{exc}）", ok=False)
                        if not allowed():
                            return
                        continue
                    except Exception:
                        self._sale_candidates.pop(row['item_id'], None)
                        raise
                    self._sale_candidates.pop(row['item_id'], None)
                    actual = result['item']
                    attrs = '、'.join(attr['name'] for attr in actual['attributes']) or '无附加词条'
                    self._maintenance_log(action, f"出售成功 {actual['name']}（{actual['item_id']}；词条：{attrs}）")
                    self._clear_revive_uncertainty('出售成功')
        except OutcomeUnknown as exc:
            if action == '复活':
                # 复活结果不明仍暂停，避免重复派发复活请求。
                with self._state_lock:
                    self._maintenance_uncertain = True
                    self._revive_uncertain = True
                self._maintenance_log(action, f'结果不明，自动保障已暂停，请核对游戏状态：{exc}', ok=False)
            else:
                # 修理、出售、锁定单次失败不影响后续保障，下一轮照常继续。
                self._maintenance_log(action, f'结果不明，本轮已跳过，下一轮继续：{exc}', ok=False)
        except BagSnapshotChanged as exc:
            self._maintenance_log(action, f'本轮跳过，下一轮继续：{exc}', ok=False)
        except Exception as exc:
            self._maintenance_log(action, f'本次操作停止：{exc}', ok=False)
        finally:
            if sale_locked:
                self._bag_operation_lock.release()
            if bridge is not None:
                bridge.close()
            if pm is not None:
                pm.close()

    def lock_kept_items_now(self, keep: tuple[str, ...], keep_names: tuple[str, ...] = (),
                            keep_qualities: tuple[int, ...] = ()) -> None:
        """用户主动执行一次背包锁定，和挂机保障共用单个工作线程。"""
        names = tuple(dict.fromkeys(str(x).strip() for x in keep if str(x).strip()))
        item_names = tuple(str(x).strip() for x in keep_names if str(x).strip())
        qualities = tuple(int(x) for x in keep_qualities)
        if any(x < 1 or x > 10 for x in qualities) or not (names or item_names or qualities):
            raise ValueError('请设置有效的保留条件')
        with self._state_lock:
            if self._maintenance_uncertain:
                raise RuntimeError('上次操作结果不明，请核对游戏状态后重新建立会话')
            if self._phase != SessionPhase.READY or not self._scene_address or self._bridge_info is None:
                raise RuntimeError('游戏尚未就绪')
            if self._maintenance_thread and self._maintenance_thread.is_alive():
                raise RuntimeError('挂机保障正在执行，请稍后再试')
            generation, scene = self._maintenance_generation, self._scene_address
            worker = threading.Thread(target=self._run_manual_lock, args=(generation, scene, names, item_names, qualities),
                                      daemon=True, name=f'xyjz-manual-lock-{self.pid}')
            self._maintenance_thread = worker
            worker.start()

    def _run_manual_lock(self, generation: int, scene: int, keep: tuple[str, ...],
                         keep_names: tuple[str, ...] = (), keep_qualities: tuple[int, ...] = ()) -> None:
        from memory.session import ProcessSession
        from memory.xyjz_bridge import XyjzBridge
        from tools.bag_operations import OutcomeUnknown, _index, lock_one_direct, read_role
        from tools.bag_preview import BagReader
        from tools.bag_policy import protection_reasons
        pm = bridge = None
        def allowed() -> bool:
            with self._state_lock:
                return (not self._stop.is_set() and not self._maintenance_uncertain
                        and self._maintenance_generation == generation
                        and self._phase == SessionPhase.READY and self._scene_address == scene)
        try:
            pm = ProcessSession(self.pid).open()
            bridge = XyjzBridge(self.pid, build_id=self._bridge_info.build_id)
            bridge.open()
            bridge.ping()
            reader = BagReader(pm, bridge, reflection=self._task_reflection)
            _, _, role = read_role(reader, scene)
            targets = _index(reader.inspect(scene, keep))
            count = 0
            for item_id, row in targets.items():
                if not allowed():
                    raise RuntimeError('会话或设置已变化，停止锁定')
                reasons = protection_reasons(row, keep_names, keep_qualities)
                if reasons and not row['locked']:
                    self._maintenance_log('锁定', f"准备锁定 {row['name']}（匹配：{'、'.join(reasons)}）")
                    lock_one_direct(reader, scene, item_id, expected_role=role, keep=keep, may_dispatch=allowed,
                                    is_protected=lambda item: bool(protection_reasons(item, keep_names, keep_qualities)))
                    count += 1
                    self._maintenance_log('锁定', f"已锁定 {row['name']}（{item_id}）")
            self._maintenance_log('锁定', f'扫描完成，锁定 {count} 件装备')
        except OutcomeUnknown as exc:
            with self._state_lock:
                self._maintenance_uncertain = True
            self._maintenance_log('锁定', f'结果不明，自动保障已暂停，请核对游戏状态：{exc}', ok=False)
        except Exception as exc:
            self._maintenance_log('锁定', f'扫描停止：{exc}', ok=False)
        finally:
            if bridge is not None:
                bridge.close()
            if pm is not None:
                pm.close()

    def _farm_tick_interval(self) -> float:
        """快速发现新目标；移动途中进一步缩短检查间隔。"""
        if self._farm_encounter_mining is not None and self._farm_encounter_mining.run is not None:
            return 0.15
        if self._mining is not None and self._mining.active and self._mining_io is not None and self._mining_io.route:
            return 0.15
        if self._range_farm and (self._range_farm_move or self._range_farm_return):
            return 0.15
        return 0.2

    def _wander_arrival_distance(self) -> float:
        """游走“已经到簇”的半径：必须真的走到簇中心附近。

        以前直接拿活动半径（例如 32m）判断，角色一进 32m 圈就认为“到过
        这个簇、本簇无怪”，立刻换下一簇；人还在半路，目标就从 A 簇换成
        几十米外的 B 簇，画面就是走两步掉头、再走两步又掉头。
        """
        try:
            radius = float(self._range_farm_range)
        except (TypeError, ValueError):
            radius = 25.0
        return min(6.0, max(3.0, radius * 0.2))

    def _farm_waypoint_arrival_distance(self) -> float:
        """离规划路点多近就切下一个路点。

        固定距离判定，不读移速：中途上马/加速/减速都按同一个提前量
        切换，不依赖移速采样是否及时、是否准确。
        """
        return FARM_WAYPOINT_ADVANCE_DISTANCE

    def _note_farm_path_unstick(self, result: dict[str, Any], now: float) -> None:
        """统计“只能直线推进”的连续次数，并在 A* 持续无返回时告警。

        客户端 A* 一旦失效，回程/追击每 tick 都只能朝目标硬走几米，
        画面就是在同一个点反复挤墙。这里连续出现时打一条日志，配合
        ``find_path`` 的缓存重置排查（重置后仍为空说明 A* 本身不可用）。
        """
        if result.get("unstick"):
            self._farm_unstick_streak += 1
        else:
            self._farm_unstick_streak = 0
            return
        if (self._farm_unstick_streak >= 5
                and now - self._farm_unstick_log_at >= 15.0):
            self._farm_unstick_log_at = now
            self._log("范围挂机",
                      f"寻路：客户端 A* 连续 {self._farm_unstick_streak} 次没有返回路径，"
                      f"只能短距离直线推进（已自动重置寻路缓存重试）")

    def _farm_take_queued_waypoint(self, waypoints: list[Any],
                                   player: tuple[float, float, float]) -> Any:
        """取预规划队列里第一个离角色足够远的路点。

        队列点是规划时按当时情况排好的；中途上马/提速后逐点走会在每个
        点上停一下。这里按“离角色超过切换距离”跳过前面的点，保证下发
        的点始终在角色前方，也不需要读取移速。
        """
        limit = self._farm_waypoint_arrival_distance()
        while waypoints:
            point = waypoints.pop(0)
            try:
                distance = math.hypot(float(point[0]) - float(player[0]),
                                      float(point[2]) - float(player[2]))
            except (TypeError, ValueError, IndexError):
                continue
            if distance >= limit:
                return point
        return None

    def _farm_take_route_waypoint(self, state: dict[str, Any], player: Any,
                                  *, avoid_map_id: int | None = None) -> tuple[Any, bool]:
        """缓存线路保留转角，并用实际位置检查提前衔接是否切入禁行区。"""
        points = state['remaining_waypoints']
        corners = state.get('remaining_corners')
        zones = zones_for_map(avoid_map_id) if avoid_map_id else []
        if not zones and corners is None:
            return self._farm_take_queued_waypoint(points, player), False
        current = (float(player[0]), float(player[2]))
        while points:
            point = points.pop(0)
            corner = bool(corners.pop(0)) if corners else False
            try:
                endpoint = (float(point[0]), float(point[2]))
            except (TypeError, ValueError, IndexError):
                continue
            if any(zone_blocks_move(current, endpoint, zone) for zone in zones):
                # 可能只是从实际当前位置提前接下一段会切角。保留队列，先走完当前段。
                points.insert(0, point)
                if corners is not None:
                    corners.insert(0, corner)
                return None, False
            if math.dist(current, endpoint) >= (0.15 if corner else self._farm_waypoint_arrival_distance()):
                return point, corner
        return None, False

    def _farm_route_arrival_distance(self, state: dict[str, Any], *, player: Any = None) -> float:
        """转角靠近后再转向，直线路段保持提前衔接。"""
        if not state.get('waypoint_is_corner'):
            return self._farm_waypoint_arrival_distance()
        arrival = 0.75
        if player is not None and state.get('remaining_waypoints'):
            # 缓弯不必和直角一样贴到脚下才换点。按转角限制横向偏离
            # 仍不超过原来的 0.75m，提前量最多 1.5m；直角/掉头不放宽。
            corner = state['waypoint']
            following = state['remaining_waypoints'][0]
            incoming = (corner[0] - player[0], corner[1] - player[2])
            outgoing = (following[0] - corner[0], following[2] - corner[1])
            a, b = math.hypot(*incoming), math.hypot(*outgoing)
            if a > 1e-6 and b > 1e-6:
                cosine = sum(x * y for x, y in zip(incoming, outgoing)) / (a * b)
                if cosine > 0:
                    sine = math.sqrt(max(0.0, 1.0 - min(1.0, cosine) ** 2))
                    arrival = max(arrival, min(1.5, b * 0.5, 0.75 / max(sine, 1e-6)))
        return arrival

    @staticmethod
    def _farm_observe_route_speed(state: dict[str, Any], current: tuple[float, float], now: float) -> float:
        """用相邻的实际位置样本估计速度；静止、长时间断帧和跳点都不算高速。"""
        previous = state.get('speed_sample')
        state['speed_sample'] = (current, now)
        if previous is None:
            return 0.0
        elapsed = now - previous[1]
        if not 0.06 <= elapsed <= 0.65:
            return 0.0
        speed = math.dist(current, previous[0]) / elapsed
        return speed if 0.0 <= speed <= 20.0 else 0.0

    def _farm_route_handoff_distance(self, state: dict[str, Any], player: Any, arrival: float,
                                     *, measured_speed: float = 0.0) -> float:
        points = state.get('remaining_waypoints')
        if state.get('waypoint_is_corner') or not state.get('waypoint') or not points:
            return arrival
        from tools.live_pathing import straight_handoff_distance
        return straight_handoff_distance(
            (float(player[0]), float(player[2])), state['waypoint'], points[0],
            arrival=arrival, speed=max(measured_speed, self._speed or 0.0),
            floor=FARM_WAYPOINT_PREFETCH_DISTANCE, lead_seconds=0.5)

    def _farm_sprint_on_route(self, scene: int, hero: int, now: float,
                              state: dict[str, Any], current: tuple[float, float],
                              *, travelled_speed: float, remaining: float, purpose: str) -> None:
        mount = self._farm_mount
        if (mount is None or not hero or travelled_speed < 1.0
                or state.get('unstick') or state.get('escape')):
            return
        from tools.live_pathing import straight_route_runway
        # 当前路点即使是转角，走到它之前仍可能有足够长的直路。
        if state.get('waypoint_is_corner'):
            straight = math.dist(current, state['waypoint'])
        else:
            straight = straight_route_runway(current, state['waypoint'],
                                             state.get('remaining_waypoints') or (),
                                             corners=state.get('remaining_corners') or ())
        runway = min(remaining, straight)
        if runway < FARM_MOUNT_SPRINT_MIN_RUNWAY:
            return
        result = self._farm_action(mount.try_sprint, scene, hero, now)
        if result is not None:
            self._combat_event('farm_mount_sprint', purpose=purpose, requested=bool(result),
                               runway=round(runway, 2), speed_before=round(travelled_speed, 2))
            if result is True:
                mount.sprint_probe = (scene, now, current, travelled_speed, purpose)

    def _farm_sample_sprint_motion(self, now: float) -> None:
        mount = self._farm_mount
        probe = getattr(mount, 'sprint_probe', None)
        if not isinstance(probe, tuple):
            return
        scene, started, origin, speed_before, purpose = probe
        elapsed = now - started
        if scene != self._scene_address or elapsed > 2.0:
            mount.sprint_probe = None
        elif elapsed >= 0.9 and self._position is not None:
            mount.sprint_probe = None
            distance = math.dist(origin, (float(self._position[0]), float(self._position[2])))
            self._combat_event('farm_mount_sprint_motion', purpose=purpose, elapsed=round(elapsed, 2),
                               distance=round(distance, 2), speed_before=round(speed_before, 2),
                               speed_after=round(distance / elapsed, 2))

    def set_guaji_auto_place(
        self,
        enabled: bool,
        *,
        delay_seconds: float = 60.0,
        keep_count: int = 0,
        reuse_existing: bool = True,
    ) -> None:
        """开启/关闭「挂机怪消失后自动放下一张心镜」。

        ``delay_seconds``：连续确认消失后的等待秒数（0~300）。等待是为了让
        旧怪的仇恨彻底释放，避免新怪一出现就把目标拉走。
        ``keep_count``：背包里至少保留这么多张不使用（0~10）。
        ``reuse_existing``：把场上已有的挂机怪当作"正在打的怪"继续复用；
        关闭后只认自动放道具自己召唤出来的怪（掉线重开时不会继承旧怪）。
        """
        delay = float(delay_seconds)
        if not math.isfinite(delay) or not 0.0 <= delay <= 300.0:
            raise ValueError("消失后延迟必须在 0 到 300 秒之间")
        keep = int(keep_count or 0)
        if not 0 <= keep <= 10:
            raise ValueError("保留数量必须在 0 到 10 张之间")
        with self._state_lock:
            was_enabled = self._guaji_place
            changed = (
                not was_enabled
                or self._guaji_place_delay != delay
                or self._guaji_place_keep != keep
                or self._guaji_reuse != bool(reuse_existing)
            )
            self._guaji_place = bool(enabled)
            self._guaji_place_delay = delay
            self._guaji_place_keep = keep
            self._guaji_reuse = bool(reuse_existing)
            if not (enabled and was_enabled):
                # 只有从关闭切到开启时才重置倒计时；面板重建/换图重连等
                # 重复同步不能把"怪已消失"的等待时间清零。
                self._guaji_place_missing_at = 0.0
                self._guaji_place_missing_ticks = 0
                self._guaji_place_retry_at = 0.0
                self._guaji_place_log_at = 0.0
                self._guaji_place_visible = False
                self._guaji_own_ids = set()
                self._guaji_known_ids = set()
                self._guaji_bind_until = 0.0
                self._guaji_bind_expected = False
                self._guaji_last_item = 0
                self._guaji_counts_before = 0
            if not enabled:
                # 关闭后不再保留抢首击窗口，避免影响普通挂机的选怪。
                self._guaji_claim_until = 0.0
            farming = self._auto_farm or self._range_farm
        if enabled and not changed:
            return
        if enabled:
            note = f"开启：消失后等待 {delay:g} 秒，保留 {keep} 张"
            note += f"，{'复用' if reuse_existing else '不复用'}场上已有的怪"
            if not farming:
                note += "；需同时开启普通挂机或范围挂机才会执行"
        else:
            note = "关闭"
        self._log("挂机", f"自动放心镜 {note}")
        self._emit("notice", f"自动放心镜已{'开启' if enabled else '关闭'}")

    # ── 自动任务（正式面板「任务」页）────────────────────────────

    def start_mining(self, names: tuple[str, ...], *, line_auto: bool = False,
                     interval_min: float = 120.0, line_max: int = DEFAULT_LINE_MAX) -> None:
        from app.core.mining import MiningRun
        from tools.mining_catalog import mineral_categories
        self._require_usable()
        candidate = MiningRun(int(self._map_id or 0), names, line_auto, interval_min,
                              line_max=line_max)
        unknown = set(candidate.names).difference(mineral_categories())
        if unknown:
            raise ValueError(f"未知矿物品类：{'、'.join(sorted(unknown))}")
        def check():
            if self._mining is not None and self._mining.active:
                raise RuntimeError("野矿已经运行")
            if self._dungeon is not None and self._dungeon.active:
                raise RuntimeError("请先停止副本，再开启野矿")
            if self._task_runner is not None and self._task_runner.is_running():
                raise RuntimeError("请先停止主线或每日任务，再开启野矿")
            if self._line_worker is not None and self._line_worker.is_alive():
                raise RuntimeError("当前正在换线，请等待线路确认后再开启野矿")
        check()
        with self._state_lock:
            self._mining_generation += 1
            generation = self._mining_generation
        def begin():
            from app.core.mining_io import SessionMiningIO
            from tools.mail_object_reader import _read_i64
            self._require_usable()
            check()
            if generation != self._mining_generation:
                return {"message": "野矿启动已取消"}
            context = self._read_map_component_cheap(self._pm, self._scene_address)
            map_id = int((context or {}).get("map_id") or 0)
            if not map_id:
                raise RuntimeError("当前地图不可确认，未开启野矿")
            scene = self._scene_address
            hero = _read_ptr(self._pm, scene + 104)
            # 先检查桥能力，再初始化读取器；失败不改变当前挂机状态。
            result = json.loads(self._bridge.mining_action(scene_address=scene, probe=True))
            if result.get("available") is not True:
                raise RuntimeError("采矿入口不可用，未开启野矿")
            io = SessionMiningIO(self)
            io.reader.probe(scene, hero)
            snapshot = self._read_farm_snapshot()
            if snapshot is None or snapshot.scene_address != scene:
                raise RuntimeError("场景正在变化，未开启野矿")
            from tools.live_combat import parsed_entities
            checked, unreadable = 0, []
            for _, fields in parsed_entities(snapshot.entities):
                if (fields.get("config_type") == 6 and not fields.get("is_disposed")
                        and not fields.get("is_dead")
                        and int(fields.get("config_id") or 0) in io.by_config):
                    checked += 1
                    state, _ = io.reader.status(scene, hero, fields)
                    if state == "unknown":
                        name = io.by_config.get(int(fields.get("config_id") or 0), "矿物")
                        unreadable.append(f"{name}@{fields.get('position')}："
                                          f"{getattr(io.reader, 'last_error', '') or '原因未知'}")
            if unreadable:
                # 已回收/未初始化的残留矿物单位可能缺少可读 Buff 组件；运行中未知状态
                # 不会点击也不会误判空闲，因此只记录原因，不阻止其他空闲矿点开启。
                self._log("野矿", f"启动预检：{len(unreadable)}/{checked} 个矿物占用状态不可读，"
                                  f"运行中将跳过（{unreadable[0]}）", level=logging.WARNING)
            check()
            with self._state_lock:
                if generation != self._mining_generation or self._stop.is_set():
                    return {"message": "野矿启动已取消"}
                candidate.map_id = map_id
                candidate.scene = scene
                candidate.hero_id = int(_read_i64(self._pm, hero + 16) or 0)
                if not candidate.hero_id:
                    raise RuntimeError("当前角色不可确认，未开启野矿")
                # 操作失败时不安装半启动状态，界面与运行状态保持一致。
                self._bridge.pause_auto_attack(scene_address=scene)
                if self._range_farm_move or self._range_farm_return:
                    io.route = {"previous_farm": True}
                    io.halt(force=True)
                self._auto_farm = self._range_farm = False
                self._reset_farm_life_actions()
                self._farm_line_switch_pending = False
                self._farm_line_switch_retry_at = 0.0
                self._reset_counter_observation("切换到野矿")
                self._counter_scene = 0
                self._auto_farm_last_target = self._auto_farm_last_unit = 0
                if self._farm_dodge is not None:
                    self._farm_dodge.set_enabled(False)
                self._maintenance_generation += 1
                self._maintenance_next = self._sale_next = 0.0
                self._mining, self._mining_io = candidate, io
                io.run = candidate
                self._farm_mount = io.mount
            self._emit("farm_stopped", {"reason": "野矿运行"})
            candidate.publish(io)
            self._log("野矿", f"已开启：地图 {map_id}，品类 {'、'.join(candidate.names)}")
            return {"message": "野矿已开启"}
        self._submit("position", "开启野矿", begin)

    def stop_mining(self) -> None:
        with self._state_lock:
            self._mining_generation += 1
            run, io = self._mining, self._mining_io
            if run is not None:
                run.stop()
            self._maintenance_generation += 1
        if run is None or io is None:
            self._emit("mining", {"active": False, "stage": "已停止", "message": "野矿启动已取消"})
            return
        run.publish(io)
        def halt():
            if self._mining is run:
                io.halt(force=True)
            return {"message": "野矿已停止"}
        self._submit("position", "停止野矿", halt)

    def _tick_mining_cycle(self) -> None:
        run, io = self._mining, self._mining_io
        if run is None or io is None or not run.active:
            return
        self._tick_maintenance()
        now = time.monotonic()
        if now < getattr(io, "retry_at", 0.0):
            return
        try:
            run.tick(io, now)
        except Exception as exc:
            if not run.active:
                run.publish(io)
                return
            io.retry_at = now + 2.0
            try:
                io.halt()
            except Exception:
                pass
            run.stage, run.message = "暂停", f"等待重新检查：{exc}"
            io.log(run.message)
            run.publish(io)

    def start_dungeon(self, map_id: int, point_ids: list[str], *,
                      auto_enter: bool = False, auto_exit: bool = False, radius: float = 25.0,
                      entry_only: bool = False, mapwide_gate: bool = False,
                      speed_target: float | None = None) -> None:
        from app.core.dungeon import DungeonRun, dungeon_catalog, resolve_route
        self._require_usable()
        if self._mining is not None and self._mining.active:
            raise RuntimeError("请先停止野矿，再开启副本")
        if self._dungeon is not None and self._dungeon.active:
            raise RuntimeError("副本正在运行，请先停止")
        if self._task_runner is not None and self._task_runner.is_running():
            raise RuntimeError("请先停止自动任务，再开启副本")
        if not entry_only and (not math.isfinite(radius) or not 5 <= radius <= 100):
            raise ValueError("清怪范围必须在 5 到 100 米之间")
        if speed_target is not None and not SPEED_MIN <= speed_target <= SPEED_MAX:
            raise ValueError(f"速度必须在 {SPEED_MIN:g} 到 {SPEED_MAX:g} 之间")
        point_ids = list(point_ids)
        def begin() -> dict[str, Any]:
            self._require_usable()
            if self._mining is not None and self._mining.active:
                raise RuntimeError("请先停止野矿，再开启副本")
            if self._dungeon is not None and self._dungeon.active:
                raise RuntimeError("副本正在运行")
            if self._task_runner is not None and self._task_runner.is_running():
                raise RuntimeError("自动任务正在运行")
            profile = next((row for row in dungeon_catalog() if row["map_id"] == int(map_id)), None)
            if profile is None:
                raise ValueError("未找到所选副本")
            if entry_only and not profile.get("rush_entry"):
                raise ValueError("该副本不支持抢进模式")
            points = [] if entry_only else resolve_route(map_id, point_ids)
            if auto_exit and not entry_only:
                from memory.xyjz_bridge import CAP_DUNGEON_EXIT
                self._bridge._require_capability(CAP_DUNGEON_EXIT, "清完自动退本（请更新 bridge 后重启游戏）")
            # 配置解析失败时不改变当前挂机设置。
            run = DungeonRun(profile, points, float(radius), bool(auto_enter or entry_only),
                             auto_exit=bool(auto_exit and not entry_only), entry_only=entry_only,
                             mapwide_gate=bool(mapwide_gate and not entry_only),
                             speed_target=None if entry_only else speed_target)
            self._auto_farm = False
            self._range_farm = False
            self._auto_farm_skip.clear()
            self._auto_farm_last_target = 0
            self._auto_farm_last_unit = 0
            self._range_farm_next_move = 0.0
            self._bridge.pause_auto_attack(scene_address=self._scene_address)
            run.stage_at = time.monotonic()
            if self._farm_dodge is not None:
                self._farm_dodge.set_enabled(False)
            with self._state_lock:
                self._dungeon = run
                # 切换运行模式时取消旧保障任务；新副本立即建立通知基线和检查耐久。
                self._maintenance_generation += 1
                self._maintenance_next = 0.0
                self._sale_next = 0.0
            self._emit("farm_stopped", {})
            message = (f"{profile['name']}：正在抢进，无需飞行点；进入后自动停止，交由手动操作"
                       if entry_only else
                       f"{profile['name']}：等待进本并初始化，共 {len(points)} 个点位；手动关闭才结束")
            run.publish(self, message)
            return {"message": "抢进已启动" if entry_only else "副本已开启"}
        self._submit("position", "抢进副本" if entry_only else "开启副本", begin)

    def stop_dungeon(self) -> None:
        def stop() -> dict[str, Any]:
            if self._dungeon is not None and self._dungeon.active:
                self._dungeon.finish(self, "副本已手动停止")
                if self._dungeon_speed_owned:
                    self._slow_event.set()
                with self._state_lock:
                    self._maintenance_generation += 1
            return {"message": "副本已停止"}
        self._submit("position", "停止副本", stop)

    def _dungeon_nav_owner(self) -> str:
        return f"dungeon:{int(self.pid)}"

    def _dungeon_nav_blocked(self) -> bool:
        try:
            from common import nav_lock
            lock = nav_lock.active()
        except Exception:  # noqa: BLE001 — 锁信息读取失败不阻断本地寻路
            return False
        if not isinstance(lock, dict):
            return False
        if lock.get("owner") == self._dungeon_nav_owner():
            return False
        locked_pid = int(lock.get("game_pid") or 0)
        return locked_pid == 0 or locked_pid == int(self.pid)

    def _dungeon_nav_touch(self) -> None:
        try:
            from common import nav_lock
            nav_lock.refresh(self._dungeon_nav_owner(), ttl=15, game_pid=self.pid)
        except Exception:  # noqa: BLE001 — 锁刷新失败不影响移动
            return

    def _release_dungeon_nav(self) -> None:
        try:
            from common import nav_lock
            nav_lock.release(self._dungeon_nav_owner(), game_pid=self.pid)
        except Exception:  # noqa: BLE001
            return

    def _stop_dungeon_travel(self, scene: int) -> None:
        if scene != self._scene_address or not self._position:
            return
        from tools.live_pathing import resolve_move_manager
        try:
            manager = resolve_move_manager(self._pm, self._bridge, scene)
            self._bridge.hero_start_move_by_point(manager_address=manager, target=self._position)
        except Exception as exc:
            self._log("副本", f"副本接战，取消旧路点未确认：{exc}")

    def _dungeon_path_step(self, target: tuple[float, float, float], state: dict[str, Any], *,
                           now: float | None = None, stop_distance: float = 1.5) -> dict[str, Any]:
        """自动副本点位赶路：共享 A* 分段步行，不瞬移。"""
        now = time.monotonic() if now is None else float(now)
        pm, bridge, scene = self._pm, self._bridge, int(self._scene_address or 0)
        player = self._position
        if pm is None or bridge is None or not scene or player is None:
            return {"moved": False, "arrived": False, "failed": False, "reason": "not-ready"}
        px, pz = float(player[0]), float(player[2])
        gx, gz = float(target[0]), float(target[2])
        distance = math.hypot(gx - px, gz - pz)
        if distance <= stop_distance:
            state.clear()
            self._release_dungeon_nav()
            return {"moved": False, "arrived": True, "failed": False, "distance": distance}
        if self._dungeon_nav_blocked():
            return {"moved": False, "arrived": False, "failed": False, "blocked": True,
                    "reason": "nav-blocked", "distance": distance}
        if (state.get("scene") != scene or state.get("goal") is None
                or math.dist(state["goal"], (gx, gz)) > 5.0):
            state.clear()
            state.update(scene=scene, goal=(gx, gz), started_at=now, progress_at=now,
                         position=(px, pz), best_distance=distance, stalls=0, stall_at=0.0,
                         waypoint=None, remaining_waypoints=[], remaining_corners=[],
                         escape=False, escape_point=None, failed=[], backtrack=0,
                         no_path_rounds=0, stall_tries=0)
        current = (px, pz)
        if distance <= float(state.get("best_distance", distance)) - 1.0:
            state["best_distance"] = distance
            state["position"] = current
            state["progress_at"] = now
            state["stalls"] = 0
            state["stall_at"] = 0.0
            if state.get("escape"):
                state["escape"] = False
                state["escape_point"] = None
        waypoint = state.get("waypoint")
        waypoint_distance = math.dist(current, waypoint) if waypoint is not None else float("inf")
        if waypoint is not None:
            previous = state.get("waypoint_distance")
            route_progress = (not state.get("escape") and previous is not None
                              and waypoint_distance <= float(previous) - 0.5)
            # 对比上次确认的进度而非上一帧，连续小步也能累计到阈值。
            if route_progress:
                state["waypoint_distance"] = waypoint_distance
                state.pop("resume_checked", None)
                state["progress_at"] = now
                state["stalls"] = 0
                state["stall_at"] = 0.0
        if now - float(state.get("progress_at", now)) >= 12.0:
            reason = "寻路持续无进展"
            state.clear()
            self._release_dungeon_nav()
            return {"moved": False, "arrived": False, "failed": True,
                    "reason": reason, "distance": distance}
        return_stalls = int(state.get("stalls", 0))
        if now - float(state.get("progress_at", now)) >= 2.0 and now - float(state.get("stall_at", 0.0)) >= 2.0:
            return_stalls += 1
            state["stalls"] = return_stalls
            state["stall_at"] = now
        hero = _read_ptr(pm, scene + 104)
        if not hero:
            return {"moved": False, "arrived": False, "failed": False, "reason": "hero-unavailable"}
        from tools.live_pathing import move_command_accepted, pick_escape_point, resolve_move_manager, step_move_toward
        map_id = int(self._map_id) if self._map_id else None
        failed = list(state.get("failed") or ())
        backtrack = int(state.get("backtrack", 0))
        escape_to = None
        sticky = state.get("escape_point")
        if sticky is not None and math.dist(current, sticky) > 1.5:
            escape_to = (float(sticky[0]), float(sticky[1]))
        elif return_stalls >= 1 or state.get("escape"):
            if state.get("escape") and state.get("waypoint"):
                stale = sticky or state["waypoint"]
                if all(math.dist((float(stale[0]), float(stale[1])), old) > 1.0 for old in failed):
                    failed.append((float(stale[0]), float(stale[1])))
            facing = None
            try:
                facing = float(pm.read_float(hero + 100))
            except Exception:  # noqa: BLE001 — 朝向读不到就按目标方向采样
                facing = None
            escape = None
            try:
                escape = pick_escape_point(pm, bridge, scene, hero, current, (gx, gz),
                                           max(1, return_stalls), facing=facing,
                                           avoid=tuple(failed[-8:]))
            except Exception:  # noqa: BLE001 — 探测失败按无脱困点处理
                escape = None
            if escape is not None:
                ex, ez = float(escape[0]), float(escape[1])
                dx, dz = gx - px, gz - pz
                norm = math.hypot(dx, dz) * math.hypot(ex - px, ez - pz)
                if norm > 1e-6 and (dx * (ex - px) + dz * (ez - pz)) / norm < -0.2:
                    backtrack += 1
                    if backtrack >= 2:
                        escape = None
                else:
                    backtrack = 0
                if escape is not None:
                    escape_to = (ex, ez)
        escape_changed = (escape_to is not None
                          and (sticky is None or math.dist(escape_to, (float(sticky[0]), float(sticky[1]))) > 1.0))
        if escape_to is None and sticky is not None and math.dist(current, sticky) <= 1.5:
            state["escape"] = False
            state["escape_point"] = None
            state["waypoint"] = None
            state["remaining_waypoints"] = []
            state["remaining_corners"] = []
        if escape_changed:
            state["waypoint"] = None
            state["remaining_waypoints"] = []
            state["remaining_corners"] = []
        waypoint = state.get("waypoint")
        speed = self._farm_observe_route_speed(state, current, now)
        arrival = self._farm_route_arrival_distance(state, player=player)
        if state.get("remaining_waypoints"):
            arrival = self._farm_route_handoff_distance(state, player, arrival, measured_speed=speed)
        elif waypoint is not None and math.dist(waypoint, (gx, gz)) <= stop_distance + 0.5:
            # 终段没有下一路点，不能提前 2m 丢掉仍在执行的移动并重复规划。
            arrival = min(arrival, 0.3)
        reached_waypoint = None
        if waypoint is not None and not escape_changed:
            waypoint_distance = math.dist(current, waypoint)
            if waypoint_distance <= arrival:
                next_waypoint, next_corner = self._farm_take_route_waypoint(
                    state, player, avoid_map_id=map_id)
                if next_waypoint is not None:
                    try:
                        manager = resolve_move_manager(pm, bridge, scene)
                        response = bridge.hero_start_move_by_point(
                            manager_address=manager, target=next_waypoint, timeout=8.0)
                        moved = move_command_accepted(response)
                    except Exception as exc:  # noqa: BLE001
                        moved = False
                        state["last_error"] = str(exc)
                    if moved:
                        state["waypoint"] = (float(next_waypoint[0]), float(next_waypoint[2]))
                        state["waypoint_distance"] = math.dist(current, state["waypoint"])
                        state["waypoint_is_corner"] = bool(next_corner)
                        state.pop("resume_checked", None)
                        state["progress_at"] = now
                        state["stalls"] = 0
                        state["stall_at"] = 0.0
                        state["no_path_rounds"] = 0
                        state["failed"] = failed[-8:]
                        self._dungeon_nav_touch()
                        return {"moved": True, "arrived": False, "failed": False,
                                "reason": "cached", "distance": distance,
                                "waypoint": state["waypoint"]}
                    state["waypoint"] = None
                    state["remaining_waypoints"] = []
                    state["remaining_corners"] = []
                else:
                    reached_waypoint = tuple(waypoint)
                    state["waypoint"] = None
            elif now - float(state.get("progress_at", now)) < 2.0:
                # 长路点中途客户端停步时只续一次，不丢后续转角，也不重置脱困计时。
                if (not state.get("escape") and not state.get("resume_checked")
                        and waypoint_distance > 1.5 and now - state["progress_at"] >= 0.7):
                    state["resume_checked"] = True
                    try:
                        from tools.mail_object_reader import _read
                        from tools.skill_dodge import MOVE_ACTIVE_OFFSET
                        manager = resolve_move_manager(pm, bridge, scene)
                        if manager and _read(pm, manager + MOVE_ACTIVE_OFFSET, 1) == bytes(1):
                            response = bridge.hero_start_move_by_point(
                                manager_address=manager, target=(waypoint[0], player[1], waypoint[1]), timeout=8.0)
                            if move_command_accepted(response):
                                self._dungeon_nav_touch()
                                return {"moved": True, "arrived": False, "failed": False,
                                        "reason": "resumed", "distance": distance, "waypoint": waypoint}
                    except Exception as exc:
                        state["last_error"] = str(exc)
                state["failed"] = failed[-8:]
                return {"moved": False, "arrived": False, "failed": False,
                        "reason": "following", "distance": distance,
                        "waypoint": waypoint}
        try:
            result = step_move_toward(
                pm, bridge, scene, hero, player, (gx, gz),
                require_path=True, waypoint_min=1.5 if return_stalls else 0.75,
                route_to_goal=True, dungeon_route=True, max_chunk=30.0, preserve_turns=True,
                recovery_search=True, wall_clearance_map=map_id, avoid_map_id=map_id,
                center_waypoint=False, unstick=0.0, continuous=True, cache_turns=True,
                escape_to=escape_to, reached_waypoint=reached_waypoint,
                # 落脚点留在到达圈内，容忍客户端网格吸附和提前收步。
                stop_distance=max(0.0, stop_distance - 0.75),
                move_speed=(float(self._speed) if self._speed is not None else None))
        except Exception as exc:  # noqa: BLE001
            result = {"moved": False, "reason": f"exception: {exc}"}
        moved_ok = bool(result.get("moved") and result.get("waypoint"))
        if moved_ok:
            waypoint = result["waypoint"]
            state["waypoint"] = (float(waypoint[0]), float(waypoint[2]))
            state["waypoint_distance"] = math.dist(current, state["waypoint"])
            state["remaining_waypoints"] = list(result.get("remaining_waypoints") or ())
            state["remaining_corners"] = list(result.get("remaining_corners") or ())
            state["waypoint_is_corner"] = bool(result.get("waypoint_is_corner"))
            state.pop("resume_checked", None)
            state["escape"] = bool(escape_to)
            state["escape_point"] = (tuple(escape_to) if escape_to else None)
            state["failed"] = failed[-8:]
            state["backtrack"] = backtrack
            state["no_path_rounds"] = 0
            self._dungeon_nav_touch()
        else:
            state["waypoint"] = None
            state["remaining_waypoints"] = []
            state["remaining_corners"] = []
            reason = str(result.get("reason") or "unknown")
            if reason not in ("already-there", "move-inactive", "nav-blocked", "following"):
                state["no_path_rounds"] = int(state.get("no_path_rounds", 0)) + 1
                state["failed"] = failed[-8:]
                state["backtrack"] = backtrack
            rounds = int(state.get("no_path_rounds", 0))
            if now - float(state.get("progress_at", now)) >= 12.0 or (
                    rounds >= 5 and int(state.get("stalls", 0)) >= 1):
                state.clear()
                self._release_dungeon_nav()
                return {"moved": False, "arrived": False, "failed": True,
                        "reason": reason, "distance": distance}
        return {"moved": moved_ok, "arrived": False, "failed": False,
                "reason": str(result.get("reason") or ("ok" if moved_ok else "")),
                "distance": distance, "waypoint": state.get("waypoint")}

    def _dungeon_recover_step(self, goal_xz: tuple[float, float, float] | None,
                              state: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
        """清怪 8 秒无进展时用共享 A* 就近脱困，不瞬移也不跳点。"""
        now = time.monotonic() if now is None else float(now)
        pm, bridge, scene = self._pm, self._bridge, int(self._scene_address or 0)
        player = self._position
        if pm is None or bridge is None or not scene or player is None:
            return {"moved": False, "arrived": False, "failed": False, "reason": "not-ready"}
        px, pz = float(player[0]), float(player[2])
        if state.get("scene") != scene:
            state.clear()
            state.update(scene=scene, started_at=now, attempts=0, failed=[], path={},
                         escape_goal=None)
        if now - float(state.get("started_at", now)) >= 15.0:
            state.clear()
            self._release_dungeon_nav()
            return {"moved": False, "arrived": False, "failed": True, "reason": "脱困超时"}
        escape = state.get("escape_goal")
        if escape is not None and math.hypot(px - float(escape[0]), pz - float(escape[1])) <= 1.5:
            state.clear()
            self._release_dungeon_nav()
            return {"moved": False, "arrived": True, "failed": False, "reason": "escaped"}
        if self._dungeon_nav_blocked():
            return {"moved": False, "arrived": False, "failed": False,
                    "blocked": True, "reason": "nav-blocked"}
        if escape is None:
            hero = _read_ptr(pm, scene + 104)
            if not hero:
                return {"moved": False, "arrived": False, "failed": False, "reason": "hero-unavailable"}
            from tools.live_pathing import pick_escape_point
            facing = None
            try:
                facing = float(pm.read_float(hero + 100))
            except Exception:  # noqa: BLE001
                facing = None
            if goal_xz is not None:
                ref = (float(goal_xz[0]), float(goal_xz[2]))
            else:
                yaw = math.radians(facing if facing is not None and math.isfinite(facing) else 0.0)
                ref = (px + math.sin(yaw) * 5.0, pz + math.cos(yaw) * 5.0)
            attempts = int(state.get("attempts", 0))
            try:
                escape = pick_escape_point(pm, bridge, scene, hero, (px, pz), ref,
                                           max(1, attempts + 1), facing=facing,
                                           avoid=tuple(state.get("failed") or ())[-8:])
            except Exception:  # noqa: BLE001
                escape = None
            if escape is None:
                state["attempts"] = attempts + 1
                if state["attempts"] >= 3:
                    reason = "无可走脱困点"
                    state.clear()
                    self._release_dungeon_nav()
                    return {"moved": False, "arrived": False, "failed": True, "reason": reason}
                return {"moved": False, "arrived": False, "failed": False, "reason": "no-escape"}
            escape = (float(escape[0]), float(escape[1]))
            state["escape_goal"] = escape
            state["path"] = {}
        path_state = state.setdefault("path", {})
        result = self._dungeon_path_step(
            (float(escape[0]), float(player[1]) if len(player) > 1 else 0.0, float(escape[1])),
            path_state, now=now, stop_distance=1.0)
        if result.get("arrived"):
            state.clear()
            self._release_dungeon_nav()
            return {"moved": True, "arrived": True, "failed": False,
                    "reason": "escaped", "distance": result.get("distance", 0.0)}
        if result.get("failed"):
            failed = list(state.get("failed") or ())
            old = state.get("escape_goal")
            if old is not None and all(math.dist(old, point) > 1.0 for point in failed):
                failed.append((float(old[0]), float(old[1])))
            state["attempts"] = int(state.get("attempts", 0)) + 1
            state["escape_goal"] = None
            state["path"] = {}
            state["failed"] = failed[-8:]
            self._release_dungeon_nav()
            if state["attempts"] >= 3:
                reason = str(result.get("reason") or "无可行路线")
                state.clear()
                return {"moved": False, "arrived": False, "failed": True, "reason": reason}
            return {"moved": False, "arrived": False, "failed": False, "reason": "retry-escape"}
        return result

    def _dungeon_dodge_step(self, pm: Any, bridge: Any, before: tuple[float, float, float],
                            target_xz: tuple[float, float], scene_address: int,
                            hero: int) -> dict[str, Any] | None:
        """技能躲避步行钩子：共享 A* 前进，无路返回 None 交给短直步兜底。"""
        if not scene_address or not hero:
            return None
        if self._dungeon_nav_blocked():
            return {"moved": False, "reason": "nav-blocked"}
        from tools.live_pathing import step_move_toward
        tx, tz = float(target_xz[0]), float(target_xz[1])
        map_id = int(self._map_id) if self._map_id else None
        try:
            result = step_move_toward(
                pm, bridge, int(scene_address), int(hero), before, (tx, tz),
                # 躲避目标已包含安全余量；普通追怪的提前刹车会让人停在圈内。
                require_path=True, dungeon_route=True, stop_distance=0.0, max_chunk=30.0, waypoint_min=0.3,
                preserve_turns=True, recovery_search=True, wall_clearance_map=map_id,
                avoid_map_id=map_id, center_waypoint=False, unstick=0.0,
                continuous=False, cache_turns=False, route_to_goal=False,
                move_speed=(float(self._speed) if self._speed is not None else None))
        except Exception:  # noqa: BLE001
            return None
        moved = bool(result.get("moved") and result.get("waypoint"))
        if not moved:
            if result.get("reason") == "move-inactive" and result.get("waypoint"):
                return result
            return None
        self._dungeon_nav_touch()
        return result

    def current_map_id(self) -> int:
        """当前已初始化地图 ID（0=未识别），供自动任务换图后复用。"""
        with self._state_lock:
            return int(self._map_id or 0)

    def remote_exchange(self, kind: str, config_id: int, count: int, bound: bool) -> str:
        """Send one selected remote exchange request; do not retry unknown outcomes."""
        self._require_usable()
        from tools.remote_catalog import load_remote_catalog
        if kind not in ("gem", "books"):
            raise ValueError("该商品暂不支持远程兑换")
        row = next((item for item in load_remote_catalog(kind) if item["id"] == config_id), None)
        if not row or not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= row["limit"]:
            raise ValueError("商品或兑换次数无效")
        bridge, scene = self._bridge, self._scene_address
        if not bridge or not scene:
            raise RuntimeError("尚未连接游戏场景")
        result = json.loads(bridge.remote_synthesis(scene_address=scene, config_id=config_id,
                                                   count=count, bound=bound))
        if result.get("state") != "dispatched":
            raise RuntimeError("请求结果不明，请查看游戏后再操作")
        self._log("远程操作", f"已发送 {row['name']} × {count} 兑换请求；结果请查看游戏")
        return row["name"]

    def record_grocery_npc(self) -> tuple[int, int]:
        """Record the grocery NPC currently loaded in the scene."""
        self._require_usable()
        from tools.remote_npc_ids import GROCERS, record_id
        from tools.mail_object_reader import _read_i32, _read_i64
        from tools.task_live_reader import read_scene_task_state
        scene, map_id = self._scene_address, self.current_map_id()
        config = GROCERS.get(map_id)
        if not config or not scene or self._pm is None or self._task_layout is None:
            raise RuntimeError("请在清河村或无双城，等待杂货商加载后记录")
        snapshot = read_scene_task_state(self._pm, self._task_layout, scene=scene)
        if not snapshot:
            raise RuntimeError("当前场景单位数据不可读取")
        candidates = []
        for entity in snapshot.entities:
            fields = json.loads(entity["fields"])
            if (fields.get("kind") == "NPC" and fields.get("config_id") == config
                    and not fields.get("is_disposed")):
                address = int(entity["address"], 0)
                # Units 字典可能保留指向复用对象的旧键；NPC 身份取对象自身的 Entity.Id。
                unit_id = _read_i64(self._pm, address + 16)
                if _read_i32(self._pm, address + 188) == config and unit_id and unit_id > 0:
                    candidates.append(unit_id)
        if len(candidates) != 1:
            raise RuntimeError("当前场景没有唯一的杂货商，请靠近直至加载后再记录")
        if self._scene_address != scene or self.current_map_id() != map_id:
            raise RuntimeError("读取时场景已变化，请重新记录")
        record_id(map_id, config, candidates[0])
        return map_id, candidates[0]

    def remote_grocery_buy(self, config_id: int, count: int) -> str:
        self._require_usable()
        from tools.remote_catalog import load_remote_catalog
        from tools.remote_npc_ids import lookup_id
        row = next((item for item in load_remote_catalog("grocery") if item["id"] == config_id), None)
        if not row or not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 999:
            raise ValueError("商品或购买数量无效")
        bridge, scene = self._bridge, self._scene_address
        if not bridge or not scene:
            raise RuntimeError("尚未连接游戏场景")
        npc_map, npc_config = {9004: (108, 1160072), 9104: (101, 1160073)}[row["shop_id"]]
        if self.current_map_id() == npc_map:
            try:
                self.record_grocery_npc()
            except RuntimeError:
                pass
        npc_id = lookup_id(npc_map, npc_config)
        if not npc_id:
            raise RuntimeError("尚未记录对应杂货商，请到商人所在地图加载后点击记录杂货商")
        if self._scene_address != scene:
            raise RuntimeError("游戏场景已变化，请重新操作")
        result = json.loads(bridge.remote_grocery_buy(scene_address=scene, config_id=config_id,
                                                    count=count, npc_id=npc_id))
        if result.get("state") != "dispatched":
            raise RuntimeError("请求结果不明，请查看游戏后再操作")
        self._log("远程操作", f"已发送 {row['name']} × {count} 购买请求（使用记录的 NPC ID）；结果请查看游戏")
        return row["name"]

    def start_daily_tasks(self, settings: dict[str, Any]) -> int:
        """启动每日任务；与主线任务、副本共享运行互斥。"""
        self._require_usable()
        if self._mining is not None and self._mining.active:
            raise RuntimeError("请先停止野矿，再开启每日任务")
        if self._dungeon is not None and self._dungeon.active:
            raise RuntimeError("请先停止副本，再开启每日任务")
        if self._task_runner is not None and self._task_runner.is_running():
            raise RuntimeError("请先停止正在运行的任务")
        if not any(settings.get("selected", {}).values()):
            raise ValueError("请至少选择一项每日任务")
        from tools.daily_tasks import DailyGameActions, DailyTaskRunner
        from tools.daily_exchange_history import ExchangeHistory
        if self._pm is None or self._bridge is None:
            raise RuntimeError("尚未连接游戏")
        run_id = getattr(self, "_daily_run_id", 0) + 1
        self._daily_run_id = run_id
        def publish(data: dict[str, Any]) -> None:
            if data.get("key") and data.get("status") in ("运行中", "失败", "挂起", "完成", "跳过", "已停止"):
                from tools.daily_tasks import TASKS
                detail = str(data.get("detail") or "")
                self._log("每日任务", f"{TASKS.get(data['key'], data['key'])}：{data['status']} {detail}".strip())
            self._emit("daily_tasks", {**data, "run_id": run_id})
            if data.get("finished"):
                self._log("每日任务", "本次执行结束")
        runner = DailyTaskRunner(settings, self.current_map_id,
                                 publish)
        if not hasattr(self, "_daily_exchange_history"):
            self._daily_exchange_history = ExchangeHistory()
        runner.actions = DailyGameActions(pm=self._pm, bridge=self._bridge,
                                         scene_provider=lambda: self._scene_address,
                                         stop=runner.stop_event,
                                         log=lambda message: self._log("每日任务", message),
                                         battle_items=settings.get("battle_items", {}),
                                         privilege_items=settings.get("privilege_items", {}),
                                         history=self._daily_exchange_history,
                                         identity=lambda: "session",
                                         map_id=self.current_map_id)
        self._task_runner = runner
        self._log("每日任务", "开始执行")
        runner.start()
        return run_id

    def start_task_automation(
        self,
        *,
        auto_mainline: bool,
        auto_attack: bool,
        task_config_id: int = 0,
    ) -> None:
        """开启自动任务：自动主线可选；不选时只处理指定的一个任务。"""
        self._require_usable()
        if self._mining is not None and self._mining.active:
            raise RuntimeError("请先停止野矿，再开启自动任务")
        if self._dungeon is not None and self._dungeon.active:
            raise RuntimeError("请先停止副本，再开启自动任务")
        if self._task_runner is not None and self._task_runner.is_running():
            raise RuntimeError("请先停止正在运行的任务")
        pm, bridge = self._pm, self._bridge
        if pm is None or bridge is None:
            raise RuntimeError("尚未连接游戏")
        self.stop_task_automation()
        from tools.task_automation import TaskAutomationRunner

        self._farm_recovery = None
        self._farm_meditation_context = None
        runner = TaskAutomationRunner(
            pm=pm,
            bridge=bridge,
            log=self._task_log,
            auto_mainline=auto_mainline,
            auto_attack=auto_attack,
            task_config_id=task_config_id,
            map_id_provider=self.current_map_id,
            on_tasks=self._task_publish,
            recover_between_targets=self._task_recover_between_targets,
            meditate_when_idle=self._task_meditate_when_idle,
            on_attack=self._task_meditation_attack,
            on_finished=self._task_meditation_finished,
        )
        self._task_runner = runner
        runner.start()
        scope = "自动主线" if auto_mainline else f"只做任务 {task_config_id or '当前'}"
        attack = "，自动攻击任务怪" if auto_attack else ""
        with self._state_lock:
            farming = self._auto_farm or self._range_farm
        if farming:
            attack += "；挂机自动暂停"
        self._log("自动任务", f"开启（{scope}{attack}）")
        self._emit("notice", f"自动任务已开启（{scope}{attack}）")

    def stop_task_automation(self) -> None:
        """停止自动任务线程（幂等）。"""
        runner = self._task_runner
        if runner is not None:
            runner.stop()
            if runner.is_running():
                self._log("自动任务", "正在停止：等待当前游戏调用结束，挂机继续暂停")
                self._emit("notice", "任务正在停止，请等待当前游戏调用结束")
            else:
                if self._task_runner is runner:
                    self._task_runner = None
                self._log("自动任务", "已停止")
                self._emit("notice", "自动任务已停止")

    def _task_log(self, message: str) -> None:
        """自动任务线程日志：同时写磁盘日志与界面事件。"""
        self._log("自动任务", message)
        self._emit("notice", message)

    def _task_publish(
        self, rows: list[dict[str, Any]], can_get: list[int]
    ) -> None:
        """自动任务线程每轮把任务列表推给界面，让「任务」页实时刷新。"""
        self._emit("tasks", {"rows": rows, "can_get": can_get})

    def read_tasks(self) -> None:
        """读取当前已接任务与可接任务（结果通过 ``result`` 事件返回）。"""
        self._require_usable()
        pm = self._pm
        bridge = self._bridge
        if pm is None or bridge is None:
            raise RuntimeError("尚未连接游戏")

        def fn() -> dict[str, Any]:
            from tools.npc_dialog_config import load_npc_tasks
            from tools.task_live_reader import (
                layout_from_reflection,
                read_bound_task_state,
                read_live_task_state,
                read_player_tasks,
                read_task_can_get,
            )

            layout = self._task_layout
            if layout is None:
                layout = layout_from_reflection(bridge.task_reflect())
                self._task_layout = layout
            snapshot = None
            if self._scene_address:
                snapshot = read_bound_task_state(
                    pm,
                    layout,
                    scene=self._scene_address,
                    unit_component=self._unit_component_address,
                    task_component=self._task_component_address,
                )
            if snapshot is None:
                snapshot = read_live_task_state(pm, layout)
                self._scene_address = snapshot.scene_address
                self._unit_component_address = snapshot.unit_component_address
                self._task_component_address = snapshot.task_component_address
            if not snapshot.scene_address:
                raise RuntimeError("未定位到 GameScene，请确认角色已进入地图")
            catalog = load_npc_tasks()
            rows = read_player_tasks(
                pm, snapshot.scene_address, catalog["by_id"], diagnose=True
            )
            for row in rows:
                meta = catalog["by_id"].get(int(row.get("config_id") or 0), {})
                row["objective"] = meta.get("objective") or ""
                row["npc_id"] = int(meta.get("npc_id") or 0)
            # 任务状态字段诊断：字段表只反射一次，原始值随每次刷新返回，
            # 用于确认 TaskBaseInfo 里真正表示“已完成/进度”的偏移。
            fields_text = self._task_field_text
            if fields_text is None:
                fields_text = ""
                try:
                    reflection = json.loads(bridge.reflect_class("Sining.TaskBaseInfo"))
                    fields_text = "；".join(
                        f"{field.get('name')}@{field.get('offset')}"
                        for field in reflection.get("fields") or []
                    )
                except Exception:  # noqa: BLE001
                    fields_text = ""
                self._task_field_text = fields_text
            return {
                "rows": rows,
                "can_get": read_task_can_get(pm, snapshot.scene_address),
                "fields": fields_text,
            }

        self._submit("task", "读取任务", fn)

    # ── 内部：注入与初始化 ────────────────────────────────────

    def _worker_loop(self) -> None:
        try:
            self._inject_and_initialize()
        except Exception as exc:
            disk_log_exception(f"会话 PID {self.pid}", exc)
            self._log("注入", f"PID {self.pid} 注入/初始化失败：{exc}")
            with self._state_lock:
                self._phase = SessionPhase.STALE
                self._stale_fields = frozenset({"all"})
                self._emit_state_locked()
            from app.core.build_profile import panel_hotkey
            self._emit("notice", f"初始化失败：{exc}；请重启游戏后按 {panel_hotkey()} 重试")
            return
        # 通知必须反映真实可用状态：地图已读到才说“功能可用”，
        # 否则只是“已注入，等待进入角色”，避免误导按钮可用。
        with self._state_lock:
            if self._map_id is not None:
                self._emit("notice", "初始化完成，功能可用")
            else:
                self._emit("notice", "已注入，等待进入角色后自动初始化")
        next_pos = time.monotonic()
        next_slow = time.monotonic()
        next_farm = time.monotonic()
        if self._slow_thread is None or not self._slow_thread.is_alive():
            self._slow_thread = threading.Thread(
                target=self._slow_loop,
                name=f"xyjz-slow-{self.pid}",
                daemon=True,
            )
            self._slow_thread.start()
        while not self._stop.is_set():
            try:
                self._drain_ops()
                encounter_mining = self._farm_encounter_mining
                if (encounter_mining is not None and encounter_mining.run is not None
                        and not self._farm_encounter_mining_allowed()):
                    encounter_mining.cancel("遇矿挖矿已关闭或挂机状态变化")
                self._observe_real_mount_state()
                now = time.monotonic()
                if now >= next_pos:
                    self._tick_position()
                    door_walking = (self._dungeon is not None and self._dungeon.active
                                    and self._dungeon.stage == "waiting" and bool(self._dungeon.door_path))
                    interval = self._tick_interval("position")
                    if ((self._range_farm and (self._range_farm_move or self._range_farm_return))
                            or (self._mining is not None and self._mining.active)
                            or (encounter_mining is not None and encounter_mining.run is not None)):
                        interval = min(interval, 0.15)
                    next_pos = now + (min(interval, 0.1) if door_walking else interval)
                if now >= next_slow or self._take_relocate_request():
                    # 地图/速度刷新可能卡 0.5~5s，放到后台线程，主循环继续选怪/攻击。
                    self._slow_event.set()
                    interval = self._tick_interval("slow")
                    if time.monotonic() < self._map_fast_rebind_until:
                        interval = min(interval, 0.25)
                    next_slow = time.monotonic() + interval
                if now >= next_farm and self._dungeon is not None and self._dungeon.active:
                    door_walking = self._dungeon.stage == "waiting" and bool(self._dungeon.door_path)
                    rush_entry = (self._dungeon.profile.get("rush_entry") and
                                  self._dungeon.auto_enter and self._dungeon.stage == "waiting")
                    next_farm = now + (0.08 if self._dungeon.boss_fight else
                                       0.1 if door_walking or rush_entry else 0.25)
                    self._tick_dungeon_cycle()
                if now >= next_farm:
                    with self._state_lock:
                        farming = self._auto_farm or self._range_farm
                    # 先推进下一次时间，避免 tick 抛异常时原地忙循环。
                    next_farm = time.monotonic() + self._farm_tick_interval()
                    if self._mining is not None and self._mining.active:
                        self._tick_mining_cycle()
                    elif farming:
                        self._tick_farm_cycle()
            except Exception as exc:
                # 单次 tick 异常（例如 bridge 超时）不能杀死会话线程，
                # 否则面板看起来还是就绪，但所有操作都不会再被执行。
                message = f"{type(exc).__name__}: {exc}"
                if message != self._tick_error:
                    self._tick_error = message
                    disk_log_exception("会话tick", exc)
                now = time.monotonic()
                next_pos = now + 1.0
                next_slow = now + 1.0
            self._stop.wait(0.05)
        self._drain_ops()

    def _inject_and_initialize(self) -> None:
        from memory.session import ProcessSession
        from memory.xyjz_bridge import ensure_bridge

        with self._state_lock:
            self._phase = SessionPhase.INJECTING
            self._emit_state_locked()
        started = time.monotonic()
        bridge, info = ensure_bridge(self.pid, log=lambda message: self._log("注入", message))
        self._bridge = bridge
        self._bridge_info = info
        self._log("注入", f"PID {self.pid} bridge build={info.build_id}，握手耗时 {time.monotonic() - started:.1f}s")
        pm = ProcessSession(self.pid, allow_writes=True).open()
        self._pm = pm
        with self._state_lock:
            self._phase = SessionPhase.INITIALIZING
            self._emit_state_locked()

        reflection_started = time.monotonic()
        self._task_reflection = bridge.task_reflect()
        self._flight_reflection = bridge.flight_reflect()
        self._task_layout = layout_from_reflection(self._task_reflection)
        try:
            from tools.live_combat import resolve_monster_owner_component_class

            self._farm_owner_component_class = resolve_monster_owner_component_class(bridge)
        except Exception:  # 旧桥接仍可通过组件的完整类名读取归属。
            self._farm_owner_component_class = 0
        try:
            from tools.live_camera import _camera_layout

            self._camera_layout_info = _camera_layout(self._flight_reflection)
        except RuntimeError as exc:
            self._camera_layout_info = None
            self._log("视高", f"CameraSmoothFollow 反射缺失，视高功能禁用：{exc}", level=logging.WARNING)

        try:
            from tools.live_movement import _move_control_class

            self._hero_move_manager_class = _move_control_class(
                bridge.move_control_reflect(), "HeroMoveControlManager"
            )
        except Exception as exc:
            self._log("移动", f"HeroMoveControlManager 反射失败：{exc}", level=logging.WARNING)

        self._log("初始化", f"运行时反射完成 {time.monotonic() - reflection_started:.1f}s")

        # 磁盘地址缓存命中时恢复场景/地图/镜头/移动绑定，跳过全进程扫描。
        cache_started = time.monotonic()
        self._restore_cached_addresses(pm, bridge)
        cache_elapsed = time.monotonic() - cache_started

        # 注入后默认初始化：立即读取地图、镜头基线、坐标。
        tick_started = time.monotonic()
        self._tick_slow()
        slow_elapsed = time.monotonic() - tick_started
        tick_started = time.monotonic()
        self._tick_position()
        position_elapsed = time.monotonic() - tick_started
        self._log(
            "初始化",
            f"缓存恢复 {cache_elapsed:.1f}s，慢 tick {slow_elapsed:.1f}s，坐标 tick {position_elapsed:.1f}s，"
            f"总计 {time.monotonic() - started:.1f}s",
        )
        with self._state_lock:
            if self._map_id is None:
                self._phase = SessionPhase.WAITING_ROLE
            else:
                self._phase = SessionPhase.READY
            self._emit_state_locked()

    # ── 内部：地址缓存（磁盘持久化）──────────────────────────

    def _persist_addresses(self) -> None:
        base = self._game_base()
        if not base:
            return
        addresses: dict[str, Any] = {}
        with self._state_lock:
            if self._scene_address:
                addresses["scene_address"] = self._scene_address
            if self._map_component_address:
                addresses["map_component_address"] = self._map_component_address
            if self._map_component_class:
                addresses["map_component_class"] = self._map_component_class
            camera = self._camera_binding
            if camera is not None:
                addresses["camera_address"] = int(getattr(camera, "address", 0) or 0)
                addresses["camera_class"] = int(getattr(camera, "class_address", 0) or 0)
                addresses["camera_distance_offset"] = int(getattr(camera, "distance_offset", 0) or 0)
                addresses["camera_height_offset"] = int(getattr(camera, "height_offset", 0) or 0)
            binding = self._position_binding
            if binding is not None:
                addresses["move_manager"] = int(getattr(binding, "manager", 0) or 0)
                addresses["move_transform"] = int(getattr(binding, "transform", 0) or 0)
                addresses["move_controller"] = int(getattr(binding, "character_controller", 0) or 0)
                try:
                    addresses["move_speed"] = float(getattr(binding, "speed", 0.0) or 0.0)
                    addresses["move_gravity"] = float(getattr(binding, "gravity", 0.0) or 0.0)
                except (TypeError, ValueError):
                    pass
        if addresses:
            address_cache.store_addresses(self.pid, base, addresses)

    def _restore_cached_addresses(self, pm: Any, bridge: Any) -> None:
        base = self._game_base()
        if not base:
            return
        cached = address_cache.load_addresses(self.pid, base)
        if not cached:
            self._log("缓存", "无可用地址缓存，首次定位将按热区/分片逐段扫描")
            return
        restored = 0
        scene = int(cached.get("scene_address") or 0)
        if scene and self._task_layout is not None and _valid_game_scene(pm, scene, self._task_layout):
            self._scene_address = scene
            remember_object(pm, scene)
            restored += 1
        cls = int(cached.get("map_component_class") or 0)
        comp = int(cached.get("map_component_address") or 0)
        if cls and comp and _read_ptr(pm, comp) == cls:
            self._map_component_class = cls
            self._map_component_address = comp
            remember_object(pm, comp)
            restored += 1
        cam_addr = int(cached.get("camera_address") or 0)
        cam_cls = int(cached.get("camera_class") or 0)
        dist_off = int(cached.get("camera_distance_offset") or 0)
        height_off = int(cached.get("camera_height_offset") or 0)
        if cam_addr and cam_cls and _read_ptr(pm, cam_addr) == cam_cls:
            try:
                fresh = read_camera_view_at(
                    pm,
                    CameraBinding(cam_addr, cam_cls, 0, dist_off, height_off, 0.0, 0.0),
                )
                if fresh is not None:
                    self._camera_binding = fresh
                    remember_object(pm, cam_addr)
                    with self._state_lock:
                        self._camera_height = fresh.height
                        self._camera_distance = fresh.distance
                        if self._camera_baseline is None:
                            self._camera_baseline = fresh.height
                        if self._camera_distance_baseline is None:
                            self._camera_distance_baseline = fresh.distance
                    restored += 1
            except Exception:
                self._camera_binding = None
        mgr = int(cached.get("move_manager") or 0)
        transform = int(cached.get("move_transform") or 0)
        controller = int(cached.get("move_controller") or 0)
        speed = float(cached.get("move_speed") or 0.0)
        gravity = float(cached.get("move_gravity") or 0.0)
        if mgr and self._hero_move_manager_class and _read_ptr(pm, mgr) == self._hero_move_manager_class:
            try:
                candidate = HeroMoveBinding(mgr, transform, controller, (0.0, 0.0, 0.0), speed, gravity)
                fresh = self._validate_position_binding(pm, bridge, candidate)
                if fresh is not None:
                    self._position_binding = fresh
                    remember_object(pm, mgr)
                    restored += 1
            except Exception:
                self._position_binding = None
        if restored:
            self._log("缓存", f"地址缓存命中，跳过全进程扫描（{restored} 项）")
        else:
            self._log("缓存", "地址缓存已失效（场景地址变动），回退全进程扫描")

    # ── 内部：实时状态机 ──────────────────────────────────────

    def _tick_interval(self, group: str) -> float:
        with self._state_lock:
            streak = int(self._fail_streak.get(group, 0))
            # 地图加载期间持续重试缓存地址和注册表；堆扫描有独立冷却。
            if group == "slow" and ("map" in self._stale_fields or self._phase == SessionPhase.TRANSITION):
                return 0.5
        base = POSITION_INTERVAL if group == "position" else SLOW_INTERVAL
        return min(base * (2 ** min(streak, 3)), MAX_INTERVAL)

    @staticmethod
    def _navigation_locked_by_other() -> bool:
        """dev 面板的自动任务/NPC 导航是否占用了寻路锁。

        占用期间只暂停「会移动」的挂机行为（追怪/回挂机点/躲技能），普通挂机
        的站桩攻击不受影响，否则玩家会看到“开启挂机却完全不打怪”。
        """
        return bool(FeatureSession._navigation_lock_owner())

    @staticmethod
    def _navigation_lock_owner(game_pid: int | None = None) -> str:
        """返回占用寻路的来源；未占用返回空串。"""
        from common.nav_lock import active

        lock = active()
        if not lock:
            return ""
        locked_game = int(lock.get("game_pid") or 0)
        if game_pid and locked_game and locked_game != int(game_pid):
            return ""
        owner = str(lock.get("owner") or "")
        # ``auto_task`` 只表示“自动任务循环在跑”，实际移动时另用 npc_navigation
        # 加锁；旧版本 dev 面板会一直刷新它，不能让它长期挡住宿主挂机。
        if owner in ("range_farm", "auto_task"):
            return ""
        return owner or "其他"

    def _combat_event(self, event: str, **fields: Any) -> None:
        if not verbose_diagnostics():
            return
        try:
            if self._combat_recorder is None:
                from app.core.combat_capture import CombatRecorder
                self._combat_recorder = CombatRecorder(self.pid)
            context = {"map_id": self._map_id, "scene": self._scene_address, "player": self._position}
            context.update(fields)
            self._combat_recorder.note(event, **context)
        except Exception:  # noqa: BLE001 — 采集失败不能影响挂机。
            pass

    def _combat_sample(self, snapshot: Any, hero: int, now: float, *, dungeon: Any = None) -> None:
        if not verbose_diagnostics():
            return
        try:
            if self._combat_recorder is None:
                from app.core.combat_capture import CombatRecorder
                self._combat_recorder = CombatRecorder(self.pid)
            recorder = self._combat_recorder
            boss = bool(dungeon is not None and dungeon.boss_fight)
            if now - recorder.last_sample < (0.25 if boss else 1.0):
                return
            recorder.last_sample = now
            from tools.live_combat import parsed_entities, read_unit_health
            try:
                health = read_unit_health(self._pm, hero) if hero else None
            except Exception:  # noqa: BLE001 — 无血量仍保存位置和战斗状态。
                health = None
            if health is not None and (health[1] <= 0 or not 0 <= health[0] <= health[1]):
                health = None
                recorder.last_health = None
            identity = (int(snapshot.scene_address), int(hero))
            if identity != recorder.health_identity:
                recorder.last_health = None
                recorder.health_identity = identity
            health_drop = None
            if health is not None and recorder.last_health is not None and health[0] < recorder.last_health[0]:
                health_drop = (recorder.last_health, health)
            if health is not None:
                recorder.last_health = health
            nearby = []
            for row, fields in parsed_entities(snapshot.entities):
                pos = fields.get("position")
                if fields.get("config_type") != 3 or not pos or self._position is None:
                    continue
                distance = math.hypot(float(pos[0]) - self._position[0], float(pos[2]) - self._position[2])
                if distance <= 25:
                    uid = int(fields.get("unit_id") or 0)
                    nearby.append({"unit_id": uid, "config_id": fields.get("config_id"),
                                   "name": row.get("name"), "position": pos, "distance": round(distance, 3),
                                   "dead": fields.get("is_dead"),
                                   "health": getattr(dungeon, "last_health", {}).get(uid) if dungeon else None})
            nearby.sort(key=lambda item: item["distance"])
            if health_drop is not None:
                previous, current = health_drop
                self._combat_event("player_health_drop", previous=previous,
                                   health=current, stage=getattr(dungeon, "stage", None))
            dodge = getattr(dungeon, "dodge", None)
            if dodge is None:
                dodge = getattr(self, "_farm_dodge", None)
            if health_drop is not None and dodge is not None and self._position is not None:
                observe = getattr(dodge, "observe_damage", None)
                if callable(observe) and not getattr(dodge, "samples_own_health", False):
                    try:
                        previous, current = health_drop
                        observe(self._position, previous[0], current[0], current[1])
                    except Exception:  # noqa: BLE001 — 自校准失败不能影响采集。
                        pass
            zones = list(dodge._zones.values()) if dodge is not None else []
            self._combat_event("sample", mode="dungeon" if dungeon else "farm", boss=boss,
                               stage=getattr(dungeon, "stage", None), hero_health=health,
                               target_id=self._auto_farm_last_target, target_health=self._auto_farm_hp,
                               nearby=nearby[:12], zones=zones,
                               landing=getattr(dungeon, "dodge_landing_target", None),
                               pull_target=getattr(dungeon, "step_out_target", None),
                               dropped=recorder.dropped)
        except Exception:  # noqa: BLE001 — 只读采集不得打断战斗。
            pass

    def _tick_maintenance(self) -> None:
        """挂机和副本共享保障调度，检查与回执等待由独立线程处理。"""
        try:
            self._schedule_farm_maintenance(time.monotonic())
        except Exception as exc:  # noqa: BLE001
            with self._state_lock:
                self._maintenance_next = time.monotonic() + 30.0
            try:
                disk_log_exception("挂机保障调度", exc)
                self._maintenance_log('调度', f'本次检查未启动：{exc}', ok=False)
            except Exception:  # noqa: BLE001 — 日志故障也不能阻断战斗。
                pass

    def _tick_dungeon_cycle(self) -> None:
        run = self._dungeon
        if run is None or not run.active:
            return
        self._tick_maintenance()
        try:
            # 位置和慢速扫描可能耗时；副本截止时间必须用调用时的时钟。
            run.tick(self, time.monotonic())
        except Exception as exc:
            run.hold(self, str(exc), time.monotonic())

    def _tick_farm_cycle(self) -> None:
        """保障调度失败只影响保障，不阻断本轮战斗。"""
        self._tick_maintenance()
        try:
            self._tick_farm()
        except _FarmDodgePriority:
            pass

    def set_local_fashion_reapply_callback(
        self, callback: Callable[[bool], None] | None
    ) -> None:
        """本地时装在真实上马/下马状态变化时回调一次，不做循环轮询。"""
        self._local_fashion_reapply_callback = callback

    def _on_real_mount_state_changed(self, mounted: bool) -> None:
        mounted = bool(mounted)
        if mounted == self._observed_real_mount:
            return
        self._observed_real_mount = mounted
        callback = self._local_fashion_reapply_callback
        if callback is None:
            return
        try:
            callback(mounted)
        except Exception:  # noqa: BLE001
            pass

    def _observe_real_mount_state(self) -> None:
        """复用会话已有循环观察真实骑乘状态变化，只在上下马切换时通知一次。"""
        if self._phase != SessionPhase.READY:
            return
        pm, scene = self._pm, int(self._scene_address or 0)
        if pm is None or not scene or self._local_fashion_reapply_callback is None:
            return
        now = time.monotonic()
        if now < self._mount_observe_at:
            return
        self._mount_observe_at = now + 0.5
        try:
            from tools.mail_object_reader import _read_ptr
            from tools.task_mount import TaskMount

            if self._mount_observer is None:
                self._mount_observer = TaskMount(
                    pm,
                    self._bridge,
                    self._stop,
                    lambda _message: None,
                    on_mount_changed=self._on_real_mount_state_changed,
                )
            hero = int(_read_ptr(pm, scene + 104) or 0)
            if not hero:
                return
            self._mount_observer._state(scene, hero)
        except Exception:  # noqa: BLE001
            pass

    def _farm_mount_controller(self) -> Any:
        """按需创建坐骑控制：上下马走同一个确认/退避状态机。"""
        if self._farm_mount is None and self._pm is not None and self._bridge is not None:
            from tools.task_mount import FarmMount
            self._farm_mount = FarmMount(
                self._pm, self._bridge, self._stop,
                lambda message: self._log('范围挂机', f'PID {self.pid} {message}'),
                on_mount_changed=self._on_real_mount_state_changed)
        return self._farm_mount

    def _farm_mount_for_journey(self, scene: int, hero: int, key: tuple[Any, ...],
                                distance: float, radius: float, now: float,
                                *, attack_limited: bool = True) -> bool:
        """赶路上马：默认只在超出攻击距离时上马（追击怪）。

        没怪的正常赶路（返程/复活回挂机点/地图找门）传 ``attack_limited=False``：
        只要不是马上就到，就按正常寻路骑马，不套用攻击距离。
        上马由 ``FarmMount`` 逐 tick 自行确认和退避重试；已经派发的确认
        不能因为目标进入攻击距离而取消（再按一次 E 会变成下马）。
        返回 True 表示正在等上马确认，调用方本 tick 不要下发起步，
        否则走动会打断上马，赶路只能一直步行。
        """
        mount = self._farm_mount
        if mount is not None and mount.pending:
            # 上马结果待确认：继续确认，此时距离再近也不能再按键。
            self._farm_action(mount.tick, scene, hero, now)
            return bool(mount.pending)
        if attack_limited:
            threshold = max(1.0, float(self._farm_remote_attack_range or 8.0))
            if self._pm is not None and self._bridge is not None:
                threshold = max(
                    threshold,
                    float(self._farm_attack_distance(self._pm, self._bridge, scene, hero)),
                )
            # 追怪：30m 内的追击不上下马。上马/下马各要读条 1~3 秒，读条
            # 期间不能攻击，怪走到面前也要干等几秒才出手；实测经常刚上马
            # 2 秒就下马打怪，纯属“停一下再走”。步行追 30m 以内反而更顺。
            threshold = max(threshold, 30.0)
        else:
            # 巡图簇间赶路超过 20m 就骑马；固定点返程仍按 12m 处理。
            threshold = (FARM_MOUNT_WANDER_DISTANCE if self._range_farm_wander
                         else FARM_MOUNT_JOURNEY_DISTANCE)
        if distance <= threshold:
            # 攻击范围（含边界）内一律不骑马，避免骑着马贴脸打架。
            return False
        mount = self._farm_mount_controller()
        if mount is None:
            return False
        self._farm_action(mount.tick, scene, hero, now)
        return bool(getattr(mount, "pending", None))

    def _farm_mount_tick(self, scene: int, hero: int, key: tuple[Any, ...],
                         distance: float, radius: float, now: float,
                         *, attack_limited: bool = True) -> bool:
        """按 1s 节流确认赶路坐骑。

        缓存路点行进期间会提前 return，若只在重新规划时才检查坐骑，
        整段缓存路线都不会确认/重试上马（远路一直步行的实际反馈）。

        返回 True 表示上马还在读条/确认中：调用方本 tick 不能下发移动，
        否则走动会打断上马，表现为「边读条边走」和反复「上马请求未确认」。
        """
        mount = self._farm_mount
        if mount is not None and mount.pending:
            # 待确认期间不按 1s 节流跳过，继续按 FarmMount 自己的节奏确认。
            self._farm_action(mount.tick, scene, hero, now)
            return bool(mount.pending)
        if now < self._farm_mount_at:
            return False
        self._farm_mount_at = now + FARM_MOUNT_TICK_INTERVAL
        return self._farm_mount_for_journey(scene, hero, key, distance, radius, now,
                                            attack_limited=attack_limited)

    def _farm_attack_distance(self, pm: Any, bridge: Any, scene: int, hero: int) -> float:
        """当前普攻距离（远程用面板设置，近战按实测 3m 收窄）。"""
        try:
            from tools.live_combat import current_attack_range

            value, label = current_attack_range(pm, bridge, scene, hero)
        except Exception:  # noqa: BLE001 — 攻击距离读不到就按远程设置兜底
            with self._state_lock:
                return float(self._farm_remote_attack_range)
        if label == "远程":
            with self._state_lock:
                return float(self._farm_remote_attack_range)
        if "近战" in label:
            return min(float(value), 3.0)
        return float(value)

    def _read_farm_first_hurt_owner(self, pm: Any, fields: dict[str, Any], scene: int) -> str | None:
        from tools.live_combat import read_monster_first_hurt_owner

        if fields.get("_lost_observation"):
            return None
        try:
            return read_monster_first_hurt_owner(
                pm, int(str(fields.get("unit_address") or "0"), 0),
                int(fields.get("unit_id") or 0), scene=scene,
                component_class=self._farm_owner_component_class,
            )
        except Exception:  # noqa: BLE001 — 没读到归属就照常选怪
            return None

    @staticmethod
    def _farm_first_hurt_observation(owner: str | None) -> dict[str, Any]:
        return {"status": "unreadable" if owner is None else ("owned" if owner else "empty"),
                "owner": owner, "source": "UMonsterComponent.OwnerName"}

    def _farm_foreign_first_hurt(self, role: str, row: dict[str, Any], unit_id: int,
                                owner: str | None, now: float) -> str:
        if not owner or (role and "\ufffd" not in role and owner == role):
            return ""
        if now >= self._farm_first_hurt_log_at:
            self._farm_first_hurt_log_at = now + 3.0
            self._log("挂机", f"跳过 {row.get('name') or '怪物'}（ID {unit_id}）：首伤归属 {owner}")
            self._combat_event("farm_first_hurt_owner_skip", target_id=unit_id,
                               target_name=row.get("name"), owner=owner,
                               source="UMonsterComponent.OwnerName")
        return owner

    def _farm_release_attack_target(self, bridge: Any, scene: int, unit_id: int) -> None:
        if not unit_id or unit_id != self._auto_farm_last_target:
            return
        try:
            self._farm_action(bridge.pause_auto_attack, scene_address=scene, timeout=1.0)
        except _FarmDodgePriority:
            raise
        except Exception:  # noqa: BLE001 — 尝试换到其他目标
            pass
        self._auto_farm_last_target = 0
        self._auto_farm_last_unit = 0
        self._auto_farm_hp = None
        self._farm_mounted_opening = None
        self._farm_last_hit_release()
        if self._pm is not None:
            self._farm_clear_target(self._pm, scene, time.monotonic(), force=True)

    def _farm_target_value(self, pm: Any, scene: int, fields: dict[str, Any],
                           role: str, owner: str | None, distance: float,
                           attack_range: float, now: float) -> TargetValue:
        from tools.live_combat import read_unit_health

        unit_id = int(fields.get('unit_id') or 0)
        if unit_id and (unit_id == self._auto_farm_last_target or (role and owner == role)):
            # 已接战的怪、或已确认是自己的首伤，不能因为被打残就换掉。
            return TargetValue('engaged')

        def read_health() -> tuple[int, int] | None:
            try:
                address = int(str(fields.get('unit_address') or '0'), 0)
                return read_unit_health(pm, address) if address else None
            except Exception:  # noqa: BLE001 — 单个单位读取失败时保留原选怪逻辑。
                return None

        return self._farm_target_values.evaluate(
            scene, unit_id, now, in_range=distance <= attack_range,
            read_health=None if fields.get('_lost_observation') else read_health,
        )

    def _note_farm_target_value(self, row: dict[str, Any], unit_id: int,
                                decision: TargetValue, distance: float, now: float) -> None:
        if now < self._farm_target_value_log_at:
            return
        self._farm_target_value_log_at = now + 3.0
        name = row.get('name') or '怪物'
        hp = f'，生命 {decision.health[0]}/{decision.health[1]}' if decision.health else ''
        self._log('挂机', f'暂不打 {name}（ID {unit_id}，{distance:.1f}m{hp}）：{decision.reason}')
        self._combat_event('farm_target_value_deferred', target_id=unit_id, target_name=name,
                           decision=decision.state, distance=distance, health=decision.health,
                           previous_hp=decision.previous_hp)

    def _farm_target_blocked_by_zone(self, position: Any, zones: list[dict[str, Any]],
                                     distance: float, attack_range: float) -> bool:
        if not zones or not position_in_zones(position, zones):
            return False
        # 河岸禁行圈只放行贴脸原地攻击：同时在起手线和最小补位距离内，
        # 怪一走远便不再入选。用户自设禁区即使重叠，仍独立生效。
        if not self._range_farm_wander or distance > min(3.0, attack_range - 1.0):
            return True
        return position_in_zones(position, [z for z in zones if not z.get('allow_point_blank')])

    def _farm_named_target(self, player: tuple[float, float, float], scene: int,
                           radius: float, *, snapshot: Any = None,
                           route_anchor: tuple[float, float] | None = None,
                           attack_distance: float = 0.0,
                           contested_ids: set[int] | None = None,
                           ) -> tuple[float, float, float] | None:
        """返回范围内最近的名称匹配活怪 ``(x, z, 距离)``。

        全图挂机的目的就是找勾选的指定怪：看到指定怪就把活动中心挪到它
        身上，而不是继续按刷怪簇满地图轮巡；返程途中也要先打身边的指定怪。
        ``snapshot`` 由调用方传入时复用同一 tick 已读到的场景快照，
        不再重复读一遍整场景单位。
        """
        if snapshot is None:
            try:
                snapshot = self._read_farm_snapshot()
            except Exception:  # noqa: BLE001 — 快照读不到就按“附近没怪”处理
                return None
        if snapshot is None or snapshot.scene_address != scene:
            return None
        from tools.live_combat import name_tier, parsed_entities, parse_name_tiers, unit_distance

        tiers = parse_name_tiers(self._range_farm_name)
        best: tuple[float, float, float] | None = None
        best_meta: tuple[int, int, str, tuple[float, float, float], bool] | None = None
        best_rank: tuple[bool, bool, float] | None = None
        seen: list[tuple[int, str]] = []
        now = time.monotonic()
        pm = self._pm
        hero = _read_ptr(pm, scene + 104) if pm is not None else 0
        role = _read_utf16(pm, _read_ptr(pm, hero + 112)) if hero else ""
        avoid_zones = zones_for_map(self._map_id) if self._map_id else []
        for row, fields in parsed_entities(snapshot.entities):
            if fields.get("config_type") != 3 or fields.get("is_dead") or fields.get("is_disposed"):
                continue
            name = str(row.get("name") or "")
            config_id = int(fields.get("config_id") or 0)
            if name and config_id:
                seen.append((config_id, name))
            elite = self._is_farm_elite(self._pm, fields, name=name)
            if elite:
                if self._auto_farm_elite_mode != "fight":
                    continue
                fields = self._farm_live_elite_fields(self._pm, fields, scene, now)
            elif name_tier(name, tiers) is None:
                continue
            unit_id = int(fields.get('unit_id') or 0)
            position = fields.get("position")
            distance = unit_distance(player, position)
            if distance is None or distance > radius:
                continue
            if self._farm_target_blocked_by_zone(position, avoid_zones, distance, attack_distance):
                continue
            if (self._auto_farm_skip.get(unit_id, 0.0) > now
                    or (self._range_farm_retry_blocked.get(unit_id, 0.0) > now
                        and distance > attack_distance)):
                continue
            if elite and distance > attack_distance:
                continue
            in_range = distance <= attack_distance
            if route_anchor is not None and distance > attack_distance + FARM_ROUTE_NEARBY_APPROACH:
                dx, dz = route_anchor[0] - player[0], route_anchor[1] - player[2]
                rx, rz = position[0] - player[0], position[2] - player[2]
                seg = math.hypot(dx, dz)
                if rx * dx + rz * dz < 0:
                    # 远怪才要求顺路；侧后方近怪先停下处理。
                    continue
                if seg > 1e-6 and abs(rx * dz - rz * dx) / seg > FARM_ROUTE_CORRIDOR_DETOUR:
                    # 偏离去簇路线太远：不为了路边怪横向拐过去再掉头回来。
                    continue
            rank = (not in_range, False, distance)
            if best_rank is not None and rank >= best_rank:
                continue
            if not elite:
                owner = self._read_farm_first_hurt_owner(pm, fields, scene)
                if self._farm_foreign_first_hurt(role, row, unit_id, owner, now):
                    if contested_ids is not None and unit_id:
                        contested_ids.add(unit_id)
                    continue
                decision = self._farm_target_value(pm, scene, fields, role, owner,
                                                   distance, attack_distance, now)
                if decision.reason:
                    if contested_ids is not None and unit_id and decision.state == 'dropping':
                        contested_ids.add(unit_id)
                    self._note_farm_target_value(row, unit_id, decision, distance, now)
                    continue
                rank = (not in_range, decision.state == 'wounded', distance)
                if best_rank is not None and rank >= best_rank:
                    continue
            best_rank = rank
            best = (float(position[0]), float(position[2]), float(distance))
            best_meta = (
                unit_id,
                config_id,
                name,
                (float(position[0]), float(position[1]), float(position[2])),
                bool(elite),
            )
        if seen:
            # 记住名称→config_id：游走靠它把「只打名称」映射到本地刷怪点。
            self._learn_monster_names(seen)
        if best is not None and best_meta is not None:
            unit_id, config_id, name, position, elite = best_meta
            if self._range_farm_pursuit in (None, (unit_id, scene)):
                self._remember_range_farm_target(scene, unit_id, {'config_id': config_id, 'position': position},
                                                 name, elite, now)
        return best

    def _remember_range_farm_target(self, scene: int, unit_id: int, fields: dict[str, Any],
                                    name: str, elite: bool, now: float) -> None:
        self._range_farm_last_target = {
            'scene': scene, 'unit_id': unit_id, 'config_id': int(fields.get('config_id') or 0),
            'name': name, 'position': tuple(fields['position'][:3]), 'elite': elite, 'seen_at': now,
        }

    def _learn_monster_names(self, pairs: Any) -> None:
        """记录名称→config_id；新点位留到安全的巡图轮次边界使用。"""
        from tools.monster_points import name_tokens, remember_config_names

        added = remember_config_names(pairs)
        if (not added or not self._range_farm_wander
                or (self._dungeon is not None and self._dungeon.active)):
            return
        tokens = name_tokens(self._range_farm_name)
        if not tokens or not any(token in name.lower() for _config_id, name in added
                                 for token in tokens):
            return
        self._wander_points_changed()

    def _wander_points_changed(self) -> None:
        """学习点位不能打断追怪、返程或清空本轮访问记录。"""
        with self._state_lock:
            self._range_farm_wander_pool_dirty = True
            if self._range_farm_wander_pool and self._range_farm_anchor is not None:
                return
            self._range_farm_wander_key = None
        position = self._position
        if position is not None:
            self._wander_start(position)

    def _farm_watch_observe(self, now: float) -> None:
        """Log the named nearby players without changing farming behavior."""
        if self._dungeon is not None and self._dungeon.active:
            return
        if now < self._farm_watch_next_scan:
            return
        self._farm_watch_next_scan = now + 1.0
        try:
            from tools.live_combat import parsed_entities
            snapshot = self._read_farm_snapshot()
            if snapshot is None or not snapshot.entities:
                return
            names = set()
            for row, fields in parsed_entities(snapshot.entities):
                name = fields.get("unit_name")
                if fields.get("config_type") == 1 and name in ("异常数据巡视", "异常数据监测"):
                    names.add(name)
            found = frozenset(names)
            if found and (found != self._farm_watch_names or now >= self._farm_watch_log_at):
                self._log("挂机观察", f"场景中识别到玩家：{'、'.join(sorted(found))}（仅记录，不影响挂机）")
                self._farm_watch_log_at = now + 30.0
            elif self._farm_watch_names and not found:
                self._log("挂机观察", "当前场景快照中未再识别到目标玩家")
            self._farm_watch_names = found
        except Exception:  # noqa: BLE001 — observation must never interrupt farming.
            return

    # ── 游走：全图刷怪簇轮巡 ─────────────────────────────────────

    def _wander_refresh_pool(self, current: tuple[float, float]) -> list[tuple[float, float]]:
        """按当前地图刷新刷怪簇，并按最近邻把簇串成一条巡回路（带缓存）。

        设置了「只打名称」时只去这些怪自己的刷怪点：名称→config_id 由
        离线单位名表加运行时看到的怪补全，填两种怪就是两组刷怪点的并集；
        本图还没有对应点位记录时才退回全图簇轮巡。
        """
        from tools.monster_points import config_ids_for_names, wander_clusters

        with self._state_lock:
            map_id = int(self._map_id or 0)
            radius = float(self._range_farm_wander_radius)
            name_filter = str(self._range_farm_name or "")
            cached = list(self._range_farm_wander_pool)
            cached_key = self._range_farm_wander_key
        config_ids = config_ids_for_names(name_filter)
        key = (map_id, tuple(sorted(config_ids)))
        if cached and cached_key == key:
            return cached
        if not map_id:
            return cached
        clusters = wander_clusters(map_id, radius, config_ids=config_ids or None)
        filtered = bool(config_ids)
        if filtered and len(clusters) < 3:
            # 名称点位太少（例如只学到一片区域）：只在 1~2 个簇之间轮巡会
            # 很快“整圈无怪”并触发切线，人物就在原地站街。点位不足时回退
            # 全图簇轮巡，learned 点仍然参与，看到该怪再自动补点。
            reason = (f"还没有「{name_filter}」的刷怪点记录" if not clusters
                      else f"只筛出 {len(clusters)} 个「{name_filter}」刷怪簇，点位太少")
            self._log("巡图",
                      f"游走：地图 {map_id} {reason}，先按全图簇轮巡（看到该名称的怪会自动记住）")
            clusters = wander_clusters(map_id, radius)
            filtered = False
            key = (map_id, ())
        pool = [tuple(cluster["center"]) for cluster in clusters]
        # 密度优先：hits >= 2（同一片看到过多只怪）的簇排前面，同一档内再按
        # 最近邻串成巡回路线，避免为了稀疏单只怪点跨图跑。
        hits = {tuple(cluster["center"]): int(cluster.get("hits") or 0)
                for cluster in clusters}
        ordered: list[tuple[float, float]] = []
        remaining = list(pool)
        position = current
        while remaining:
            dense = [point for point in remaining if hits.get(point, 0) >= 2]
            candidates = dense or remaining
            point = min(candidates, key=lambda p: math.dist(p, position))
            remaining.remove(point)
            ordered.append(point)
            position = point
        with self._state_lock:
            self._range_farm_wander_pool = ordered
            self._wander_cluster_positions = {tuple(c["center"]): tuple(c.get("positions") or (c["center"],))
                                              for c in clusters}
            self._range_farm_wander_map = map_id
            self._range_farm_wander_key = key
            self._range_farm_wander_pool_dirty = False
        if filtered and ordered:
            self._log("巡图",
                      f"游走：按「{name_filter}」筛出 {len(ordered)} 个刷怪簇，"
                      f"只在这些点之间轮巡")
        return ordered

    def _wander_start(self, player: Any) -> tuple[float, float]:
        """游走起点：取离角色最近的簇作为第一个挂机点。"""
        self._wander_search.reset()
        current = (float(player[0]), float(player[2]))
        with self._state_lock:
            if self._range_farm_wander_pool_dirty:
                self._range_farm_wander_key = None
        pool = self._wander_refresh_pool(current)
        if not pool:
            with self._state_lock:
                self._range_farm_anchor = current
            return current
        with self._state_lock:
            self._range_farm_anchor = pool[0]
            self._range_farm_wander_index = 0
            self._range_farm_wander_idle_since = 0.0
            self._range_farm_wander_prev_anchor = None
            self._range_farm_wander_seen = False
            self._range_farm_encounter = None
            self._range_farm_empty_since = None
            self._range_farm_wander_empty_cycle = 0
            self._range_farm_wander_visited = {0}
            self._range_farm_wander_bad = {}
            self._range_farm_wander_stalls = {}
            self._range_farm_wander_arrived = False
            self._range_farm_return = None
            self._clear_range_farm_pursuit()
            self._range_farm_next_move = 0.0
        self._log("巡图", f"游走：本图 {len(pool)} 个刷怪簇，从最近的簇 "
                              f"({pool[0][0]:.0f},{pool[0][1]:.0f}) 开始")
        return pool[0]

    def _wander_advance(self, now: float, *, counted: bool = True,
                        mark_unreachable: bool = True) -> None:
        """当前簇一段时间无怪：换到最近的“本圈还没去过”的簇。

        ``counted=False`` 用于簇本身不可达（隔崖/隔墙）的跳过：要换簇，
        但不能算进“整圈无怪”，并把该簇临时拉黑，避免下一圈又第一个挑它。
        ``mark_unreachable=False`` 用于在当前位置绕路脱困仍无进展的局部卡住：
        只换一个簇尝试，不把原目标簇记为不可达——人卡在原地不代表目标簇到不了。

        以前按预排的巡回顺序走下一个簇（``index + 1``），但一路追怪/返程后
        角色位置早就变了，顺序里的下一个常常在身后几十米，于是“走两步就往
        回走”。改成挑最近的簇以后又出现了新问题：只有两个簇互相最近时会在
        A→B→A→B 之间反复横跳，10 个簇里另外 8 个一直去不到。所以按“本轮
        未访问”过滤，一圈走完再重置。
        """
        self._wander_search.reset()
        with self._state_lock:
            pool = list(self._range_farm_wander_pool)
            if not pool:
                return
            old_anchor = self._range_farm_anchor
            index = int(self._range_farm_wander_index)
            if old_anchor in pool:
                index = pool.index(old_anchor)
            seen = bool(self._range_farm_wander_seen)
            cycle = int(self._range_farm_wander_empty_cycle)
            if seen:
                cycle = 0
            elif counted:
                cycle += 1
            position = self._position
            visited = set(self._range_farm_wander_visited)
            if 0 <= index < len(pool):
                visited.add(index)
            bad = {center: until for center, until in self._range_farm_wander_bad.items()
                   if until > now}
            self._range_farm_wander_bad = bad
            if not counted and mark_unreachable and 0 <= index < len(pool):
                bad[tuple(pool[index])] = now + FARM_CLUSTER_UNREACHABLE_SECONDS

            def cooldown_until(center: tuple[float, float]) -> float:
                # 刷新学习点位会让同一簇的中心略有移动，不能借此绕过避让。
                return max((until for point, until in bad.items() if math.dist(center, point) <= 1.0),
                           default=0.0)

            candidates = [k for k in range(len(pool))
                          if k not in visited and cooldown_until(pool[k]) <= now]
            if not candidates:
                # 本圈走完：开新一圈，清空访问记录；不可达的簇继续避开。
                if self._range_farm_wander_pool_dirty:
                    previous = pool[index] if 0 <= index < len(pool) else None
                    current = ((float(position[0]), float(position[2]))
                               if position is not None else previous or pool[0])
                    self._range_farm_wander_key = None
                    refreshed = self._wander_refresh_pool(current)
                    if refreshed:
                        pool = refreshed
                        index = pool.index(previous) if previous in pool else -1
                        # 新簇表的大小、中心可能改变，旧的空簇计数不能沿用。
                        cycle = 0
                    else:
                        self._range_farm_wander_pool = pool
                        self._range_farm_wander_pool_dirty = True
                visited = {index} if index >= 0 else set()
                # 新一圈开始时不要把“刚离开的上一簇”算作候选：它通常还是空的，
                # 走过去会在前视确认无怪后立刻再次换簇，形成 180° 来回掉头。
                prev_anchor = self._range_farm_wander_prev_anchor
                if prev_anchor is not None:
                    for k, center in enumerate(pool):
                        if math.hypot(float(center[0]) - float(prev_anchor[0]),
                                      float(center[1]) - float(prev_anchor[1])) <= 1.0:
                            visited.add(k)
                            break
                candidates = [k for k in range(len(pool))
                              if k not in visited and cooldown_until(pool[k]) <= now]
            retry_at = 0.0
            if not candidates:
                # 行进偏好可以放宽，但只要有健康簇，就不回到受阻簇。
                candidates = [k for k in range(len(pool)) if k != index and cooldown_until(pool[k]) <= now]
                if not candidates and index >= 0 and cooldown_until(pool[index]) <= now:
                    candidates = [index]
                if not candidates:
                    # 全部受阻时，限频复探最早受阻的簇，避免两个死点间立即来回切。
                    earliest = min(range(len(pool)), key=lambda k: cooldown_until(pool[k]))
                    candidates = [earliest]
                    retry_at = min(now + FARM_CLUSTER_REPROBE_SECONDS, cooldown_until(pool[earliest]))
                    if counted and now < self._range_farm_next_move < retry_at:
                        # 前视再次判空时保留已有复探时刻，不能每轮都往后推。
                        retry_at = self._range_farm_next_move
            prev_anchor = self._range_farm_wander_prev_anchor
            heading = None
            if position is not None and old_anchor is not None:
                px, pz = float(position[0]), float(position[2])
                hx, hz = float(old_anchor[0]) - px, float(old_anchor[1]) - pz
                if math.hypot(hx, hz) > 2.0:
                    heading = (hx, hz)
                elif prev_anchor is not None:
                    hx = float(old_anchor[0]) - float(prev_anchor[0])
                    hz = float(old_anchor[1]) - float(prev_anchor[1])
                    if math.hypot(hx, hz) > 1.0:
                        heading = (hx, hz)
            if position is not None and len(pool) > 1:
                px, pz = float(position[0]), float(position[2])
                heading_len = math.hypot(*heading) if heading else 0.0

                def _wander_cos(k: int) -> float:
                    dx, dz = float(pool[k][0]) - px, float(pool[k][1]) - pz
                    distance_k = math.hypot(dx, dz)
                    if heading_len <= 1e-6 or distance_k <= 1e-6:
                        return 0.0
                    return ((dx * heading[0] + dz * heading[1])
                            / (distance_k * heading_len))

                def _wander_score(k: int) -> float:
                    dx, dz = pool[k][0] - px, pool[k][1] - pz
                    distance_k = math.hypot(dx, dz)
                    if heading_len > 1e-6 and distance_k > 1e-6:
                        cos = _wander_cos(k)
                        if cos < -0.2:
                            # 反向的簇加惩罚：同一片区域来回掉头比多走几米更拖时间。
                            distance_k *= 1.0 - 0.6 * cos
                    return distance_k

                # 只把真正在身后的簇留作备选：以前只按距离加 1.6 倍上限的惩罚，
                # 侧后方近一点的空簇仍会压过前方候选，出现“走两步就掉头、再走
                # 两步又掉头”。只要前方还有本圈未去的簇，就先继续向前扫。
                choices = candidates
                if heading_len > 1e-6:
                    forward = [k for k in candidates if _wander_cos(k) >= -0.2]
                    if forward:
                        choices = forward
                index = min(choices, key=_wander_score)
            else:
                index = candidates[0] if candidates else 0
            self._range_farm_wander_visited = visited
            self._range_farm_wander_index = index
            self._range_farm_wander_empty_cycle = cycle
            self._range_farm_wander_seen = False
            self._range_farm_encounter = None
            self._range_farm_empty_since = None
            self._range_farm_wander_idle_since = 0.0
            self._range_farm_wander_arrived = False
            self._range_farm_wander_prev_anchor = (
                (float(old_anchor[0]), float(old_anchor[1])) if old_anchor is not None else None)
            self._range_farm_anchor = pool[index]
            self._range_farm_return = None
            self._range_farm_retry = None
            self._range_farm_retry_target = 0
            self._range_farm_move = None
            self._range_farm_pursuit = None
            self._range_farm_last_target = None
            self._range_farm_next_move = retry_at
        if retry_at:
            self._log('巡图', f'所有簇暂时受阻，{retry_at - now:.0f} 秒后再探 '
                              f'({pool[index][0]:.0f},{pool[index][1]:.0f})')
        else:
            cause = '本簇无怪' if counted else '跳过受阻簇'
            self._log('巡图', f'游走：{cause}，前往 ({pool[index][0]:.0f},{pool[index][1]:.0f})，'
                              f'连续空簇 {cycle}/{len(pool)}')

    def _clear_range_farm_pursuit(self) -> None:
        """清掉追怪过程中的临时状态，避免旧追击/路点在新目标或新锚点下继续生效。"""
        self._range_farm_pursuit = None
        self._range_farm_last_target = None
        self._range_farm_move = None
        self._range_farm_retry = None
        self._range_farm_retry_target = 0

    def _abandon_farm_target(self, player: Any, anchor: Any, now: float,
                             *, reason: str, mark_unreachable: bool = True) -> None:
        """放弃当前走不到的挂机目标：游走换簇，固定范围挂机改以当前位置为点。"""
        try:
            ax, az = float(anchor[0]), float(anchor[1])
        except (TypeError, ValueError, IndexError):
            ax, az = float(player[0]), float(player[2])
        if self._range_farm_wander:
            if mark_unreachable:
                detail = '暂时跳过簇'
                escalate = False
            else:
                key = (ax, az)
                with self._state_lock:
                    previous = self._range_farm_wander_stalls.get(key)
                    escalate = (previous is not None
                                and now - previous <= FARM_CLUSTER_STALL_REPEAT_SECONDS)
                    self._range_farm_wander_stalls[key] = now
                    if escalate:
                        self._range_farm_wander_bad[key] = now + FARM_CLUSTER_UNREACHABLE_SECONDS
                detail = ('同一处再次走不动，暂时跳过簇' if escalate
                          else '先改去其他簇尝试（不判该簇不可达）')
            self._log('巡图', f'游走：{reason}，{detail} ({ax:.0f},{az:.0f})')
            self._range_farm_return = None
            self._range_farm_move = None
            self._wander_advance(now, counted=False, mark_unreachable=mark_unreachable)
            return
        self._log("巡图", f"{reason}，挂机点 ({ax:.0f},{az:.0f}) 不可达，改以当前位置为挂机点")
        with self._state_lock:
            self._range_farm_anchor = (float(player[0]), float(player[2]))
        self._range_farm_return = None
        self._range_farm_move = None

    def _may_dispatch_death_line_switch(self) -> bool:
        with self._state_lock:
            return (self._farm_death_line_switch and self._farm_line_deaths >= 2
                    and (self._range_farm or self._auto_farm) and not self._farm_death_active)

    def _switch_farm_line(self, reason: str, *, after_death: bool = False) -> bool:
        """发起随机切线；是否真的切成功要等后续回读确认。

        游戏侧的切线是异步的：派发成功不代表切过去了。这里只负责发起，
        并把目标线和确认截止时间记下来，由 ``_check_farm_line_switch``
        回读线路决定成败——失败要保留“连续死亡”计数，下次死亡继续切。
        """
        now = time.monotonic()
        with self._state_lock:
            if after_death and (not self._farm_death_line_switch or self._farm_line_deaths < 2
                                or not (self._range_farm or self._auto_farm)):
                return False
            if self._farm_line_switch_target:
                return False   # 上一次还在等确认，不重复派发
            if self._farm_death_active:
                # 死亡/躺尸状态不能切线：游戏会直接忽略请求。等复活后再说。
                self._farm_line_switch_retry_at = now + 3.0
                return False
            revive_at = float(self._farm_revive_at or 0.0)
            if revive_at and now - revive_at < 5.0:
                # 刚复活就切线常被游戏忽略：等 5 秒再派发。
                self._farm_line_switch_retry_at = revive_at + 5.0
                return False
            pm = self._pm
            scene = self._scene_address
        line = 0
        try:
            context = self._read_map_component_cheap(pm, scene) if pm and scene else None
            line = int((context or {}).get("line") or 0)
        except Exception:  # noqa: BLE001 — 读不到线路就按 1 线处理
            line = 0
        state = self._farm_line_state()
        if after_death and not self._may_dispatch_death_line_switch():
            return False
        send = self.switch_line
        if after_death:
            send = lambda target: self.switch_line(target, may_dispatch=self._may_dispatch_death_line_switch)
        dispatched = state.start(now, line, send,
                                 lambda message: self._log("范围挂机", f"{reason}，{message}"))
        self._save_farm_line_state(state)
        return dispatched

    def _farm_line_state(self) -> Any:
        with self._state_lock:
            return LineSwitch(target=self._farm_line_switch_target,
                              deadline=self._farm_line_switch_deadline,
                              attempts=self._farm_line_switch_attempts,
                              retry_at=self._farm_line_switch_retry_at,
                              check_at=self._farm_line_check_at,
                              line_min=DEFAULT_LINE_MIN,
                              line_max=int(self._range_farm_line_max or DEFAULT_LINE_MAX),
                              tried=set(self._farm_line_switch_tried),
                              exhausted=bool(self._farm_line_switch_exhausted))

    def _save_farm_line_state(self, state: Any) -> None:
        with self._state_lock:
            self._farm_line_switch_target = state.target
            self._farm_line_switch_deadline = state.deadline
            self._farm_line_switch_attempts = state.attempts
            self._farm_line_switch_retry_at = state.retry_at
            self._farm_line_check_at = state.check_at
            self._farm_line_switch_tried = set(state.tried)
            self._farm_line_switch_exhausted = bool(state.exhausted)

    def _check_farm_line_switch(self, now: float) -> None:
        """与野矿共用换线确认、随机排除和退避重试；保留巡图死亡策略。"""
        state = self._farm_line_state()
        if not state.target or now < state.check_at:
            return
        pm, scene = self._pm, self._scene_address
        try:
            context = self._read_map_component_cheap(pm, scene) if pm and scene else None
            line = int((context or {}).get("line") or 0)
        except Exception:
            line = 0
        result = state.check(now, line, lambda message: self._log("范围挂机", message))
        self._save_farm_line_state(state)
        if result == "confirmed":
            with self._state_lock:
                self._farm_line_deaths = 0
                self._farm_line_death_at = 0.0

    def _auto_switch_line(self, now: float) -> None:
        """定时随机切线：默认两小时一次，到点就切。

        唯一会让步的是“正在打这只怪”：留着打完再切，免得一顿打一半被切图
        打断；除此之外不再判断附近有没有怪。
        """
        with self._state_lock:
            if not self._range_farm_line_auto:
                return
            interval = float(self._range_farm_line_interval)
            next_at = float(self._range_farm_line_next_at)
            if next_at <= 0.0:
                # 刚开启/刚改间隔：从现在开始计时，不立刻切线。
                self._range_farm_line_next_at = now + interval
                return
            if now < next_at:
                return
            if self._auto_farm_last_target:
                return   # 正在打怪：这只看完再切
            self._range_farm_line_next_at = now + interval
            self._range_farm_wander_empty_cycle = 0
        if self._switch_farm_line("定时切线"):
            self._log("范围挂机", f"下一轮定时切线在 {interval / 60.0:.0f} 分钟后")

    def _note_farm_death(self) -> None:
        """同一条线连续死亡 2 次：复活后补一次切线。

        切线的指令要等角色活着、场景 READY 才能发，所以这里只记一笔，
        真正切换放在检测到“已复活”时执行（``_record_death_state``）。
        """
        now = time.monotonic()
        with self._state_lock:
            if not self._farm_death_line_switch or not (self._range_farm or self._auto_farm):
                return
            if self._farm_line_death_at and now - self._farm_line_death_at >= 1800.0:
                # 半小时没死过：上一次死亡不算“连续”。
                self._farm_line_deaths = 0
            self._farm_line_death_at = now
            self._farm_line_deaths += 1
            deaths = self._farm_line_deaths
            if deaths < 2:
                return
            self._farm_line_switch_pending = True
        self._log("范围挂机", f"本线连续死亡 {deaths} 次，复活后切线换线")
        self._combat_event("farm_line_switch_due", deaths=deaths)

    def _log_slow_bridge_commands(self) -> None:
        """把桥接里“等待命令锁/执行”过久的命令打到日志，定位卡顿来源。

        这些记录只表示单条通道上的等待和执行时间，超过阈值才会输出。
        """
        from memory.xyjz_bridge import take_slow_commands

        try:
            entries = take_slow_commands(pid=self.pid)
        except Exception:  # noqa: BLE001 — 诊断失败不影响挂机
            return
        for entry in entries:
            if int(entry.get("pid") or 0) != int(self.pid):
                continue
            note = str(entry.get("note") or "")[:40]
            phase = '持锁' if entry.get('lock_scope') == 'command_guard' else '执行'
            self._log("性能",
                      f"PID {self.pid} 桥接命令「{entry.get('name')}」等锁 {entry.get('wait')}s、"
                      f"{phase} {entry.get('cost')}s"
                      + (f"（{note}）" if note else ""))

    def _tick_farm(self) -> None:
        """挂机入口：范围挂机先判断是否走出挂机点，其余交给普通挂机内核。"""
        if self._farm_death_active:
            # 复活由保障线程处理；躺尸时不能继续追怪/出手并重建旧战斗状态。
            return
        with self._state_lock:
            range_enabled = self._range_farm
            auto_enabled = self._auto_farm
            range_value = self._range_farm_range
            anchor = self._range_farm_anchor
        if range_enabled:
            self._farm_sample_sprint_motion(time.monotonic())
        if not (range_enabled or auto_enabled):
            if self._farm_dodge is not None and self._farm_dodge._enabled:
                self._farm_dodge.set_enabled(False)
            return
        self._farm_watch_observe(time.monotonic())
        self._log_slow_bridge_commands()
        dodge = self._farm_dodge
        if dodge is not None and (dodge.active or dodge.casting):
            return
        completed = float(getattr(dodge, "last_escape_completed", 0.0) or 0.0)
        if completed > getattr(self, "_farm_escape_seen_at", 0.0):
            self._farm_escape_seen_at = completed
            self._auto_farm_attack_at = 0.0
            # 躲避暂停的几秒不能计作攻击无伤害，结束后重新观察。
            self._auto_farm_hp_at = completed
            # 躲避会改变位置并接管移动，旧路线起点和移动命令都不再可信。
            self._range_farm_move = None
            self._range_farm_return = None
            self._range_farm_retry = None
            self._range_farm_retry_target = 0
            self._range_farm_next_move = 0.0
        now_tick = time.monotonic()
        if self._farm_heal_pending:
            try:
                self._observe_farm_heal(now_tick)
            except Exception:  # noqa: BLE001 — 无法回读不能阻断挂机。
                pending = self._farm_heal_pending
                if pending and now_tick >= pending['deadline']:
                    self._farm_heal_pending = None
        # 监测避让优先于巡逻/切线：来人时站街或停手，别继续满图走。
        if self._watch_guard_tick(now_tick, range_enabled=range_enabled):
            return
        if self._tick_farm_encounter_mining(now_tick):
            return
        # 切线确认与失败重派（异步切线只有回读线路才算成功）。
        try:
            self._check_farm_line_switch(now_tick)
        except Exception as exc:  # noqa: BLE001 — 确认失败不影响打怪
            self._log("范围挂机", f"切线确认异常：{exc}", level=logging.WARNING)
        with self._state_lock:
            retry_at = float(self._farm_line_switch_retry_at or 0.0)
        with self._state_lock:
            line_auto_enabled = bool(self._range_farm_line_auto)
        death_due = self._may_dispatch_death_line_switch()
        if retry_at and now_tick >= retry_at and (death_due or line_auto_enabled):
            with self._state_lock:
                self._farm_line_switch_retry_at = 0.0
            try:
                if death_due:
                    self._switch_farm_line("本线连续死亡 2 次", after_death=True)
                else:
                    self._switch_farm_line("定时切线")
            except Exception as exc:  # noqa: BLE001
                self._log("范围挂机", f"切线重试异常：{exc}", level=logging.WARNING)
        # 定时切线：默认两小时一次，到点就切（正在打的怪先打完）。
        if self._range_farm_line_auto:
            try:
                self._auto_switch_line(now_tick)
            except Exception as exc:  # noqa: BLE001 — 切线失败不影响打怪
                self._log("范围挂机", f"定时切线异常：{exc}", level=logging.WARNING)
        runner = self._task_runner
        if runner is not None and runner.is_running():
            if self._farm_dodge is not None:
                self._farm_dodge.set_enabled(False)
            # 自动任务自己会寻路/攻击，挂机同时跑会互相抢目标与移动。
            now = time.monotonic()
            if now - self._range_farm_log_at >= 5.0:
                self._range_farm_log_at = now
                self._log("挂机", "自动任务运行中，挂机暂停")
            return
        owner = self._navigation_lock_owner(self.pid)
        if owner:
            if self._farm_dodge is not None:
                self._farm_dodge.set_enabled(False)
            if not range_enabled:
                # 普通挂机不移动，寻路被占用时照常站桩打怪。
                self._tick_auto_farm()
                return
            if not self._nav_pause_logged:
                self._nav_pause_logged = True
                self._log("范围挂机", f"{owner} 占用寻路，暂停移动，只打攻击范围内的怪")
                self._emit(
                    "notice",
                    f"「{owner}」正在寻路：范围挂机暂停移动，只打攻击范围内的怪",
                )
            self._tick_auto_farm(patrol=True, allow_move=False)
            return
        if self._nav_pause_logged:
            self._nav_pause_logged = False
            self._log("范围挂机", "寻路占用结束，恢复移动")
            self._emit("notice", "寻路占用结束，范围挂机恢复移动")
        if not range_enabled:
            self._tick_auto_farm()
            return
        pm = self._pm
        bridge = self._bridge
        player = self._position
        with self._state_lock:
            scene = self._scene_address
        if pm is None or bridge is None or player is None or not scene:
            return
        # 一次 tick 只读一次当前场景单位快照（直接读 SceneEntitiesDict 绑定的
        # UnitComponent），给找指定怪、附近怪、选怪分支复用；以前每个分支
        # 各读一遍，单位多时一次 tick 要读 2~3 遍，看怪明显变慢。
        snapshot = None
        try:
            snapshot = self._read_farm_snapshot()
        except Exception:  # noqa: BLE001 — 读失败就让下层各自重试
            snapshot = None
        if self._farm_revive_recovery_pending:
            # 同图复活也要先按现有血量阈值恢复，再从复活点重新规划返程。
            if snapshot is None or snapshot.scene_address != scene:
                return
            hero = _read_ptr(pm, scene + 104)
            if not hero:
                return
            if self._farm_recover_between_targets(pm, bridge, snapshot, hero, 0, time.monotonic()):
                return
            self._farm_revive_recovery_pending = False
        # 出圈只暂时改变站位：短时间内接回原精英，不把它当新远怪丢掉返程。
        now_rejoin = time.monotonic()
        if snapshot is not None and self._farm_elite_rejoining(self._auto_farm_last_target, now_rejoin):
            from tools.live_combat import parsed_entities, unit_distance
            for row, fields in parsed_entities(snapshot.entities):
                if (int(fields.get("unit_id") or 0) != self._auto_farm_last_target
                        or fields.get("is_dead") or fields.get("is_disposed")
                        or not self._is_farm_elite(pm, fields, name=str(row.get("name") or ""))):
                    continue
                current = self._farm_live_elite_fields(pm, fields, scene, now_rejoin)
                hero = _read_ptr(pm, scene + 104)
                attack_distance = self._farm_attack_distance(pm, bridge, scene, hero)
                rejoin_distance = unit_distance(player, current.get("position"))
                if rejoin_distance is not None and rejoin_distance <= attack_distance + 8.0:
                    self._tick_auto_farm(patrol=True, snapshot=snapshot, local_only=True)
                    return
        if (self._farm_meditation_enabled and snapshot is not None and snapshot.scene_address == scene
                and self._farm_recover_between_targets(
                    pm, bridge, snapshot, _read_ptr(pm, scene + 104), self._auto_farm_last_target,
                    time.monotonic())):
            return
        # 范围挂机在没有遇到怪时会直接巡图/返程，此前不会进入打怪内核，
        # 导致面前的掉落盒也完全不检查。拾取独立于选怪，在这里先处理。
        if snapshot is not None and self._farm_loot_drops:
            try:
                hero = _read_ptr(pm, snapshot.scene_address + 104)
                if hero and self._loot_drops_tick(
                        pm, bridge, snapshot, time.monotonic(), hero, player):
                    return
            except _FarmDodgePriority:
                raise
            except Exception as exc:  # noqa: BLE001 — 拾取失败不影响正常挂机
                if time.monotonic() - self._auto_farm_move_error_at >= 10.0:
                    self._auto_farm_move_error_at = time.monotonic()
                    self._log("拾取", f"范围挂机拾取异常：{exc}", level=logging.WARNING)
        anchor_xz = anchor
        if self._range_farm_wander:
            with self._state_lock:
                stale = int(self._range_farm_wander_map) != int(self._map_id or 0)
            if stale:
                anchor_xz = None
        if anchor_xz is None:
            if self._range_farm_wander:
                anchor_xz = self._wander_start(player)
            else:
                anchor_xz = (float(player[0]), float(player[2]))
                with self._state_lock:
                    self._range_farm_anchor = anchor_xz
        distance = math.hypot(
            float(player[0]) - anchor_xz[0], float(player[2]) - anchor_xz[1]
        )
        if distance > 500.0:
            # 切图/瞬移后旧挂机点已无意义，直接以当前位置作为新挂机点。
            self._range_farm_return = None
            if self._range_farm_wander:
                with self._state_lock:
                    self._range_farm_wander_pool = []
                    self._range_farm_anchor = None
                self._wander_start(player)
            else:
                with self._state_lock:
                    self._range_farm_anchor = (float(player[0]), float(player[2]))
            self._tick_auto_farm(patrol=True, snapshot=snapshot)
            return
        # 巡图目的地始终保留；路边战斗只拥有临时活动中心。
        encounter = self._range_farm_encounter if self._range_farm_wander else None
        if encounter and encounter['scene'] != scene:
            self._range_farm_encounter = encounter = None
            self._clear_range_farm_pursuit()
        named_target = None
        # 仅复用本帧的判断，下一帧照常复查；一次读到残血不代表有人在打。
        contested_ids: set[int] = set()
        if self._range_farm_wander and snapshot is not None:
            from tools.scene_search import SEARCH_LOOKAHEAD
            hero = _read_ptr(pm, scene + 104)
            attack_distance = self._farm_attack_distance(pm, bridge, scene, hero)
            named_target = self._farm_named_target(
                player, scene, SEARCH_LOOKAHEAD, snapshot=snapshot,
                route_anchor=anchor_xz, attack_distance=attack_distance, contested_ids=contested_ids)
            if named_target is not None:
                # 临时战斗圈必须同时容纳起点和怪；以怪为圆心时，
                # 16~20m 外的怪会让角色起点落在 15m 圈外，A* 必然拒绝。
                # 圈心跟随当前角色与怪的中点移动：怪走开或角色推进后，
                # 固定中点会让目标落到 15m 圈外，出现“追击→超出范围→停止”
                # 反复抵消移动、原地打转。
                anchor_now = (
                    (float(player[0]) + named_target[0]) / 2.0,
                    (float(player[2]) + named_target[1]) / 2.0)
                if encounter is None:
                    encounter = {'scene': scene, 'anchor': anchor_now}
                    self._range_farm_encounter = encounter
                    # 出手时再停当前路线；追怪则在新路点被接受后接管。
                    self._range_farm_empty_since = None
                    self._range_farm_wander_idle_since = 0.0
                    self._combat_event('farm_encounter_start', anchor=anchor_now,
                                       route_anchor=anchor_xz, distance=round(named_target[2], 2),
                                       attack_range=attack_distance)
                else:
                    encounter['anchor'] = anchor_now
                # 就在当前簇附近打怪：这一簇确实有怪。打完别因为“没在本簇
                # 选过怪”又走回簇中心干站 2 秒，确认无怪后直接换下一簇。
                if (math.hypot(float(player[0]) - anchor_xz[0],
                               float(player[2]) - anchor_xz[1])
                        <= max(self._wander_arrival_distance(), min(20.0, range_value))):
                    self._range_farm_wander_seen = True
        if encounter is not None:
            self._range_farm_idle_return = False
            self._tick_auto_farm(patrol=True, snapshot=snapshot,
                                 combat_anchor=encounter['anchor'],
                                 lost_target=self._range_farm_last_target)
            if self._range_farm_idle_return:
                self._range_farm_encounter = None
                # 保留 empty_since：打怪期间已经连续确认过 0.4 秒无目标，
                # 下一 tick 可直接换簇，不用再重新等一遍确认。
                self._range_farm_next_move = 0.0
                # 路边战斗结束必须连旧追击/路点一起清掉，否则下一 tick 会拿新
                # 锚点误判“超出范围”，下发停止指令把返程 A* 移动抵消。
                self._clear_range_farm_pursuit()
                self._combat_event('farm_encounter_end', route_anchor=anchor_xz)
            return
        changed_cluster = False
        if self._range_farm_wander and snapshot is None:
            self._wander_search.reset()
        if self._range_farm_wander and snapshot is not None:
            from tools.live_combat import name_tier, parsed_entities, parse_name_tiers
            tiers = parse_name_tiers(self._range_farm_name)
            positions = self._wander_cluster_positions.get(tuple(anchor_xz), ())
            avoid_zones = zones_for_map(self._map_id) if self._map_id else []
            present = any(
                fields.get('config_type') == 3 and not fields.get('is_dead') and not fields.get('is_disposed')
                and int(fields.get('unit_id') or 0) not in contested_ids
                and (name_tier(row.get('name', ''), tiers) is not None
                     or (self._auto_farm_elite_mode == 'fight'
                         and self._is_farm_elite(pm, fields, name=row.get('name', ''))))
                and any(math.hypot(pos[0] - x, pos[2] - z) <= attack_distance
                        for x, z in positions)
                for row, fields in parsed_entities(snapshot.entities)
                if (pos := fields.get('position')) and len(pos) >= 3 and not position_in_zones(pos, avoid_zones))
            # 只用当前簇附近的怪取消判空；簇外的同名怪不会令路线继续奔向空簇。
            if self._wander_search.missing(
                    (self._map_id, tuple(anchor_xz), self._range_farm_name),
                    positions, (player[0], player[2]), snapshot, time.monotonic(), present=present):
                # 保障和反击仍有优先权，不能为了提前换簇压住恢复。
                self._range_farm_idle_return = False
                self._tick_auto_farm(patrol=True, snapshot=snapshot)
                if not self._range_farm_idle_return or (
                        self._farm_dodge is not None and (self._farm_dodge.active or self._farm_dodge.casting)):
                    return
                self._log('巡图', '行进中连续确认前方怪簇无候选，不再走到簇中心')
                self._wander_advance(time.monotonic())
                next_anchor = self._range_farm_anchor
                if next_anchor is None or next_anchor == anchor_xz:
                    return
                anchor_xz = next_anchor
                distance = math.hypot(player[0] - anchor_xz[0], player[2] - anchor_xz[1])
                changed_cluster = True
        route_goal = anchor_xz
        arrive_radius = (self._wander_arrival_distance()
                         if self._range_farm_wander else range_value)
        if self._range_farm_wander:
            from tools.monster_points import wander_approach_point
            approach = wander_approach_point(self._map_id, anchor_xz)
            # 到达圈也必须在原挂机范围内。岸边落脚要靠近指定位置，不能
            # 用普通簇的 6 米容差把之前卡住的石角也算作到达。
            if approach != anchor_xz and math.dist(approach, anchor_xz) + 2.0 <= range_value:
                route_goal, arrive_radius = approach, 2.0
        uses_shore_approach = route_goal != anchor_xz
        route_distance = math.hypot(player[0] - route_goal[0], player[2] - route_goal[1])
        reached_route_goal = route_distance <= arrive_radius
        if changed_cluster and reached_route_goal:
            return
        if distance <= range_value and not changed_cluster:
            if self._range_farm_wander and reached_route_goal:
                # 到达巡图落脚点后，允许按原来的怪簇中心和范围找怪。
                self._range_farm_wander_arrived = True
            self._range_farm_idle_return = bool(self._range_farm_return)
            self._tick_auto_farm(patrol=True, snapshot=snapshot)
            if self._farm_dodge is not None and (self._farm_dodge.active or self._farm_dodge.casting):
                return
            if self._range_farm_wander and self._range_farm_idle_return:
                # 到了簇里却没怪：停留一小会儿再轮到下一簇，避免刚落地
                # 快照还没刷新就判空。
                now = time.monotonic()
                empty = self._range_farm_empty_since
                if (self._range_farm_wander_seen and snapshot is not None
                        and (self._range_farm_wander_arrived
                             or distance <= max(arrive_radius, min(20.0, range_value)))
                        and empty is not None and empty[0] == scene
                        and now - empty[1] >= 0.4):
                    self._wander_advance(now)
                    return
                if reached_route_goal:
                    if self._range_farm_wander_idle_since <= 0:
                        self._range_farm_wander_idle_since = now
                    elif now - self._range_farm_wander_idle_since >= self._range_farm_wander_dwell:
                        self._wander_advance(now)
                        return
                else:
                    # 还没走到落脚点，继续沿当前巡图路线走。
                    self._range_farm_wander_idle_since = 0.0
            else:
                self._range_farm_wander_idle_since = 0.0
            if not self._range_farm_idle_return or route_distance <= 2.0:
                # 落脚点已到：战斗/等待在岸上继续，不能再往原簇中心补一步。
                self._range_farm_return = None
                return
        if distance > range_value and not changed_cluster:
            hero = _read_ptr(pm, scene + 104)
            attack_distance = self._farm_attack_distance(pm, bridge, scene, hero)
            nearby = (named_target if named_target is not None
                      and named_target[2] <= attack_distance else None)
            if nearby is None:
                nearby = self._farm_named_target(player, scene, attack_distance,
                                                 snapshot=snapshot, attack_distance=attack_distance)
            if nearby is not None:
                # 指定怪就在攻击距离内：先打完再回挂机点，不能当着怪往回走。
                self._tick_auto_farm(patrol=True, allow_move=False, local_only=True,
                                     snapshot=snapshot)
                return
        now = time.monotonic()
        # 准备赶路不代表已经脱离：被攻击上不了马、仍卡在附近时照常反击。
        # 必须在等待上马的提前 return 之前检查，不能只重试坐骑而一直挨打。
        if self._counter_attack and snapshot is not None and snapshot.scene_address == scene:
            try:
                hero = _read_ptr(pm, scene + 104)
                attack_distance = self._farm_attack_distance(pm, bridge, scene, hero)
                if self._counter_attack_tick(pm, bridge, snapshot, now, attack_distance,
                                             "挂机反击", hero, player, travelling=True):
                    self._range_farm_idle_return = False
                    return
            except _FarmDodgePriority:
                raise
            except Exception as exc:  # noqa: BLE001 — 反击读取失败不阻断寻路。
                if now - self._auto_farm_move_error_at >= 10.0:
                    self._auto_farm_move_error_at = now
                    self._log("挂机", f"赶路反击检查异常：{exc}", level=logging.WARNING)
        # 返程/没怪赶路按正常寻路处理：不套用攻击距离，只要不是马上就到就骑马。
        # 放在缓存路点提前 return 之前，整段缓存路线也会持续确认/重试上马。
        if route_distance > FARM_MOUNT_JOURNEY_DISTANCE:
            try:
                hero = _read_ptr(pm, scene + 104)
            except Exception:  # noqa: BLE001 — 角色读取失败等下一 tick
                hero = 0
            if hero:
                if self._farm_mount_tick(scene, hero, ('return', scene), route_distance, range_value,
                                         now, attack_limited=False):
                    # 上马读条中：先别下发移动，走动会打断上马。
                    return
        returning = self._range_farm_return
        return_stalls = 0
        current = (float(player[0]), float(player[2]))
        motion_probe = (current, now)
        if returning and returning['scene'] == scene:
            # 进展看最终目标或已验证 A* 路点是否真的接近，忽略脚下抖动；
            # unstick/escape 只看最终目标，避免顶在崖边来回挪动清掉停滞。
            goal_now = route_goal
            goal_distance = math.hypot(current[0] - goal_now[0], current[1] - goal_now[1])
            saved_goal = returning.get('goal')
            goal_changed = saved_goal is None or math.dist(goal_now, saved_goal) > 5.0
            if goal_changed:
                returning['goal'] = goal_now
                returning['best_distance'] = goal_distance
                returning['position'] = current
                returning['progress_at'] = now
                returning['stalls'] = 0
            elif goal_distance <= float(returning.get('best_distance', goal_distance)) - 1.0:
                returning['best_distance'] = goal_distance
                returning['position'] = current
                returning['progress_at'] = now
                returning['stalls'] = 0
            waypoint_distance = math.dist(current, returning['waypoint'])
            previous_waypoint_distance = returning.get('waypoint_distance', math.dist(
                returning.get('position', current), returning['waypoint']))
            route_progress = (not returning.get('unstick') and not returning.get('escape')
                              and waypoint_distance <= previous_waypoint_distance - 0.5)
            if route_progress:
                returning['waypoint_distance'] = waypoint_distance
                returning['progress_at'] = now
                returning['stalls'] = 0
                returning['worse_since'] = 0.0
            if self._range_farm_wander:
                if not goal_changed:
                    motion_probe = returning.get('motion_probe', motion_probe)
                # 只有实际走出一段且沿路推进（或确实靠近簇）才重置这条预算。
                # 缓存路点换点、A* 回执、往回脱困都不能假装角色已经走过去。
                if (math.dist(current, motion_probe[0]) >= FARM_CLUSTER_PROGRESS_DISTANCE
                        and (route_progress or goal_distance <= math.dist(motion_probe[0], goal_now) - 1.0)):
                    motion_probe = (current, now)
                returning['motion_probe'] = motion_probe
                if now - motion_probe[1] >= FARM_CLUSTER_STALL_SECONDS:
                    self._combat_event('farm_cluster_stalled', anchor=anchor_xz, distance=distance,
                                       origin=motion_probe[0], waypoint=returning['waypoint'],
                                       stalls=returning.get('stalls', 0), stalled_for=round(now - motion_probe[1], 2))
                    # 在路上绕路/脱困 9 秒仍无路线进展，只能说明当前位置走不动，
                    # 不能据此断定目标簇隔崖/隔墙不可达；换簇试，但别把它拉黑 10 分钟。
                    self._abandon_farm_target(player, anchor_xz, now,
                                              reason='绕路脱困后仍无进展', mark_unreachable=False)
                    return
            # 没有沿已验证路径前进，且持续偏离历史最近距离 25m 以上，
            # 才判定绕行失效；正常沿 A* 绕障碍时可以暂时远离终点。
            if (not route_progress and now - returning['progress_at'] >= 2.0
                    and goal_distance > float(returning.get('best_distance', goal_distance)) + 25.0):
                if not returning.get('worse_since'):
                    returning['worse_since'] = now
                elif now - float(returning['worse_since']) >= 4.0:
                    self._abandon_farm_target(player, anchor_xz, now,
                                              reason="绕行越走越远")
                    return
            else:
                returning['worse_since'] = 0.0
            route_speed = self._farm_observe_route_speed(returning, current, now)
            arrival = self._farm_route_arrival_distance(returning, player=player)
            advance = self._farm_route_handoff_distance(returning, player, arrival, measured_speed=route_speed)
            if self._range_farm_wander and returning.get('waypoint_is_corner'):
                leg_origin = returning.get('leg_origin')
                if leg_origin is not None and math.dist(current, leg_origin) < 0.4:
                    # 刚发出贴身拐角、本人还没起步时，不能用缓弯的提前量跳到拐角另一面。
                    advance = min(advance, 0.75)
            if (waypoint_distance > advance and now - returning['progress_at'] < 2.0):
                if route_progress and snapshot is not None and snapshot.scene_address == scene:
                    self._farm_sprint_on_route(scene, hero, now, returning, current,
                                               travelled_speed=route_speed,
                                               remaining=goal_distance - (arrive_radius if self._range_farm_wander else 0.0),
                                               purpose='return')
                return
            if (math.dist(current, returning['waypoint']) <= advance
                    and returning.get('remaining_waypoints')):
                from tools.live_pathing import resolve_move_manager
                next_waypoint, next_corner = self._farm_take_route_waypoint(
                    returning, player, avoid_map_id=self._map_id)
                if (next_waypoint is None and returning.get('remaining_waypoints')
                        and waypoint_distance > arrival and now - returning['progress_at'] < 2.0):
                    return
                if next_waypoint is not None:
                    try:
                        manager = resolve_move_manager(pm, bridge, scene)
                        response = self._farm_action(bridge.hero_start_move_by_point, manager_address=manager,
                                                     target=next_waypoint, timeout=8.0)
                        from tools.live_pathing import move_command_accepted
                        if not move_command_accepted(response):
                            raise RuntimeError('移动回执 active=0')
                        self._combat_event('farm_path_segment', purpose='return', source='cached',
                                           target=next_waypoint, distance=math.dist(current, (next_waypoint[0], next_waypoint[2])),
                                           previous_distance=waypoint_distance, arrival=advance,
                                           corner=next_corner, queued=len(returning.get('remaining_waypoints') or ()),
                                           speed=self._speed, measured_speed=round(route_speed, 2))
                        returning.update(waypoint=(next_waypoint[0], next_waypoint[2]),
                                         position=current, progress_at=now, leg_origin=current,
                                         escape_banned=False, waypoint_is_corner=next_corner,
                                         waypoint_distance=math.dist(current, (next_waypoint[0], next_waypoint[2])))
                        return
                    except _FarmDodgePriority:
                        raise
                    except Exception as exc:
                        returning['remaining_waypoints'] = []
                        self._log('范围挂机', f'预规划路点发送失败，将重新寻路：{exc}', level=logging.WARNING)
            if math.dist(current, returning['waypoint']) <= arrival:
                self._range_farm_next_move = min(self._range_farm_next_move, now)
            if now - returning['progress_at'] >= 2.0:
                return_stalls = returning.get('stalls', 0) + 1
                if (self._range_farm_wander and self._range_farm_idle_return
                        and snapshot is not None and snapshot.scene_address == scene
                        and route_distance <= max(arrive_radius, min(8.0, range_value))
                        and (returning.get('unstick') or returning.get('escape'))
                        and not returning.get('remaining_waypoints')):
                    # 近处暂时没可打的怪，且脱困路点两秒未带来有效进展。
                    # 这个簇记为不可达，不算清空；别在簇边重复顶墙再等一轮。
                    self._combat_event('farm_cluster_stalled_nearby', anchor=anchor_xz,
                                       distance=distance, stalled_for=round(now - returning['progress_at'], 2))
                    self._abandon_farm_target(player, anchor_xz, now, reason="簇边脱困后仍无进展")
                    return
        else:
            self._range_farm_return = None
            returning = None
        failed_escapes = list(returning.get('failed') or []) if returning else []
        backtrack = int((returning or {}).get('backtrack', 0))
        escape_banned = bool((returning or {}).get('escape_banned'))
        if now >= self._range_farm_next_move:
            result = None
            try:
                from tools.live_pathing import pick_escape_point, step_move_toward

                hero = _read_ptr(pm, scene + 104)
                # 返程上马已由上面的 _farm_mount_tick 统一节流确认。
                # 返程卡住时先找一个客户端 A* 确认可达的脱困点：只朝挂机点
                # 直线硬顶（unstick）会在被碰撞体卡住时反复顶同一面墙。
                # 桥头/窄道一旦判定“后退会来回掉头”，在恢复正常 A* 路径前
                # 不再选脱困点，只朝目标小步推进。
                escape_to = None
                sticky_escape = (returning or {}).get('escape_point')
                if (not escape_banned and sticky_escape is not None
                        and not (self._range_farm_wander and return_stalls)
                        and math.dist(current, sticky_escape) > 1.5):
                    # 上一步选的脱困点还没走到：先把它走完。否则下一步又按目标
                    # 重新规划，就会出现“往东脱困 2m → 往西回目标 2m”每 0.4 秒
                    # 掉头一次（远处看就是原地左右摇）。
                    escape_to = sticky_escape
                elif not escape_banned and (return_stalls >= 1
                                            or (returning and returning.get('unstick'))):
                    if returning and returning.get('escape') and returning.get('waypoint'):
                        stale = sticky_escape or returning['waypoint']
                        if all(math.dist(stale, old) > 1.0 for old in failed_escapes):
                            failed_escapes.append(stale)
                    try:
                        facing = float(pm.read_float(hero + 100))
                    except Exception:  # noqa: BLE001 — 朝向读不到就按目标方向采样
                        facing = None
                    escape_to = pick_escape_point(
                        pm, bridge, scene, hero,
                        (float(player[0]), float(player[2])), route_goal,
                        max(1, return_stalls), facing=facing,
                        avoid=tuple(failed_escapes[-8:]))
                if escape_to is not None and escape_to is not sticky_escape:
                    # 桥头/窄道：脱困点选到目标反方向时，会出现“前进 1.5m →
                    # 后退 2.5m”来回掉头。同一目标连续两次反向后退后彻底
                    # 停用后退脱困，只保留朝目标的小步推进；仍走不过去交给
                    # no_path_rounds 判不可达换目标。
                    dx = float(route_goal[0]) - float(player[0])
                    dz = float(route_goal[1]) - float(player[2])
                    ex = float(escape_to[0]) - float(player[0])
                    ez = float(escape_to[1]) - float(player[2])
                    norm = math.hypot(dx, dz) * math.hypot(ex, ez)
                    if norm > 1e-6 and (dx * ex + dz * ez) / norm < -0.2:
                        backtrack += 1
                        if backtrack >= 2:
                            escape_to = None
                            backtrack = 0
                            escape_banned = True
                            self._combat_event('farm_escape_disabled', anchor=anchor_xz)
                    else:
                        backtrack = 0
                result = self._farm_action(step_move_toward, pm, bridge, scene, hero, player, route_goal,
                                           require_path=True, waypoint_min=1.5 if return_stalls else 0.75,
                                           route_to_goal=self._range_farm_wander,
                                           max_chunk=60.0 if self._range_farm_wander else 30.0,
                                           preserve_turns=True,
                                           recovery_search=True,
                                           wall_clearance_map=self._map_id,
                                           avoid_map_id=self._map_id,
                                           # 落霞山等主图：路点向道路中心偏移，避免一路
                                           # 贴着墙/桥栏走（挤墙）。仅 151 生效。
                                           center_waypoint=not uses_shore_approach or route_distance > 10.0,
                                           # 直线兜底步长放大到 4m：1.5m 小步在开阔地
                                           # 每 0.3 秒走一点点，看起来一顿一顿。
                                           unstick=0.0 if uses_shore_approach and route_distance <= 10.0 else 4.0,
                                           continuous=True, cache_turns=True,
                                           escape_to=escape_to,
                                           reached_waypoint=(returning['waypoint'] if returning
                                               and math.dist((float(player[0]), float(player[2])), returning['waypoint'])
                                               <= (1.2 if returning.get('unstick')
                                                   else self._farm_waypoint_arrival_distance())
                                               else None),
                                           move_speed=(float(self._speed) if self._speed is not None else None))
                if result.get('moved') and result.get('waypoint'):
                    self._combat_event('farm_path_segment', purpose='return',
                                       source=('unstick' if result.get('unstick')
                                               else 'escape' if escape_to
                                               else 'direct' if result.get('direct') else 'planned'),
                                       target=result['waypoint'], remaining=result.get('remaining_waypoints', ()),
                                       planned_to_goal=bool(result.get('planned_to_goal')),
                                       corner=bool(result.get('waypoint_is_corner')),
                                       speed=self._speed)
                moved_ok = bool(result.get('moved') and result.get('waypoint'))
                self._note_farm_path_unstick(result, now)
                if moved_ok and not result.get('unstick') and not escape_to and not return_stalls:
                    # 恢复正常 A* 路线且没有停滞：解除后退脱困禁令。
                    escape_banned = False
                # 连续多少轮只能 unstick/escape（客户端 A* 从当前位置根本
                # 规划不到目标）：多层地图上下层不通、隔崖时会出现，
                # 不能一直原地脱困。
                no_path = (not moved_ok) or bool(result.get('unstick')) or bool(escape_to)
                previous_rounds = int((returning or {}).get('no_path_rounds', 0))
                no_path_rounds = previous_rounds + 1 if no_path else 0
                # 重新规划会替换整个 return 记录：进度判定依赖的“历史最近
                # 距离/目标/绕远计时”必须继承，否则每次规划后都被清零。
                previous = returning or {}
                keep_goal = route_goal
                keep_best = previous.get('best_distance')
                if keep_best is None:
                    keep_best = route_distance
                keep_worse = previous.get('worse_since', 0.0)
                # progress_at 只随真实进展推进，重规划本身不能覆盖；否则
                # 2 秒停滞判定永远到不了，会在桥头原地无限脱困。
                keep_progress_at = previous.get('progress_at', now)
                if result.get('moved') and result.get('waypoint'):
                    waypoint = result['waypoint']
                    self._range_farm_return = {'scene': scene, 'position': (float(player[0]), float(player[2])),
                                               'waypoint': (float(waypoint[0]), float(waypoint[2])),
                                               'waypoint_distance': math.dist((float(player[0]), float(player[2])),
                                                                              (float(waypoint[0]), float(waypoint[2]))),
                                               'remaining_waypoints': list(result.get('remaining_waypoints') or ()),
                                               'remaining_corners': list(result.get('remaining_corners') or ()),
                                               'waypoint_is_corner': bool(result.get('waypoint_is_corner')),
                                               'unstick': bool(result.get('unstick')),
                                               'escape': bool(escape_to),
                                               'escape_point': (tuple(escape_to) if escape_to else None),
                                               'failed': failed_escapes[-8:],
                                               'no_path_rounds': no_path_rounds,
                                               'goal': keep_goal,
                                               'best_distance': keep_best,
                                               'worse_since': keep_worse,
                                               'backtrack': backtrack,
                                               'escape_banned': escape_banned,
                                               'progress_at': keep_progress_at, 'stalls': return_stalls,
                                               'motion_probe': motion_probe, 'leg_origin': current}
                else:
                    self._range_farm_return = {'scene': scene, 'position': (float(player[0]), float(player[2])),
                                               'waypoint': route_goal,
                                               'escape_point': None,
                                               'failed': failed_escapes[-8:],
                                               'no_path_rounds': no_path_rounds,
                                               'goal': keep_goal,
                                               'best_distance': keep_best,
                                               'worse_since': keep_worse,
                                               'backtrack': backtrack,
                                               'escape_banned': escape_banned,
                                               'progress_at': keep_progress_at, 'stalls': return_stalls,
                                               'motion_probe': motion_probe}
                if not result.get("moved") and result.get("reason") != "already-there":
                    if now - self._range_farm_log_at >= 5.0:
                        self._range_farm_log_at = now
                        self._log("范围挂机", f"PID {self.pid} 返回挂机点没有有效路径：{result.get('reason')}，"
                                  f"角色=({player[0]:.1f},{player[2]:.1f})，挂机点={anchor_xz}，"
                                  f"受阻次数={return_stalls}，稍后重试", level=logging.WARNING)
            except Exception as exc:  # noqa: BLE001
                if now - self._range_farm_log_at >= 5.0:
                    self._range_farm_log_at = now
                    self._log("范围挂机", f"走回挂机点失败：{exc}", level=logging.WARNING)
            with self._state_lock:
                # 回程无路时逐步退避，避免反复向游戏发起高开销寻路。
                failed = not (result and result.get('moved'))
                if result and result.get('reason') in ('already-there', 'move-inactive'):
                    # 到点或移动未启动时尽快重查位置和路径；不能套用无路的
                    # 5 秒退避，也不能把 active=0 当成已经开始移动。
                    failed = False
                self._range_farm_next_move = now + (min(30.0, 5.0 * 2 ** min(return_stalls, 3))
                                                    if failed else 0.3)
            # 走不到的目标不要无限脱困：连续多轮只能 unstick/escape，且距
            # 目标 2 秒以上没有实质缩短，就认定这个点从当前位置不可达。
            no_path_rounds = int((self._range_farm_return or {}).get('no_path_rounds', 0))
            if failed and return_stalls >= 1 and distance <= 4.0:
                # 已经站在挂机点旁边（差 1~3 米，常被木桩/石头顶住）：
                # 直接把当前位置当成挂机点，别再贴着障碍硬挤那两米。
                with self._state_lock:
                    self._range_farm_anchor = (float(player[0]), float(player[2]))
                    self._range_farm_return = None
                self._log("范围挂机",
                          f"挂机点附近有障碍（还差 {distance:.1f}m），就地作为挂机点")
                return
            if failed and self._range_farm_wander and return_stalls >= 1:
                # 连续两次走不过去：这个簇多半隔崖/隔墙不可达，换下一簇；
                # 不计入“整圈无怪”，避免因不可达簇误触切线。
                self._abandon_farm_target(player, anchor_xz, now, reason="没有可达路径")
            elif no_path_rounds >= 5 and return_stalls >= 1:
                self._abandon_farm_target(player, anchor_xz, now, reason="连续脱困无进展")
        if now - self._range_farm_log_at >= 3.0:
            self._range_farm_log_at = now
            self._log(
                "范围挂机",
                f"PID {self.pid} {'无目标' if distance <= range_value else '超出范围'}，距挂机点 {distance:.1f}m（半径 {range_value:g}m），A* 走回挂机点；"
                f"角色=({player[0]:.1f},{player[2]:.1f})，挂机点={anchor_xz}，"
                + (f"岸上落脚点={route_goal}，" if uses_shore_approach else "") + f"受阻次数={return_stalls}",
            )

    def _observe_farm_heal(self, now: float) -> None:
        pending = self._farm_heal_pending
        if not pending:
            return
        if self._scene_address != pending['scene']:
            self._farm_heal_pending = None
            return
        hero, skill_id = pending['hero'], pending['skill_id']
        cast = pending['casts'].read(hero)
        buffs = pending['buffs'].read(hero)
        if ((cast and cast.get('skill_id') == skill_id)
                or any(buff.get('config_id') in pending['buff_ids'] for buff in buffs)):
            self._farm_heal_pending = None
            self._farm_heal_next_at = max(self._farm_heal_next_at, pending['sent_at'] + pending['cooldown'])
            self._log('挂机', f"PID {self.pid} 一气吞元功已确认施放（技能 {skill_id}，目标 {pending['target']}）")
        elif now >= pending['deadline']:
            self._farm_heal_pending = None
            self._farm_heal_next_at = max(self._farm_heal_next_at, now + 4.0)
            if now - self._farm_heal_failure_at >= 20.0:
                self._farm_heal_failure_at = now
                self._log('挂机', f"PID {self.pid} 一气吞元功未确认（技能 {skill_id}，目标 {pending['target']}），稍后重试")

    def _tick_farm_heal(self, pm: Any, bridge: Any, scene: int, hero: int, now: float,
                        target: int, target_name: str) -> bool:
        """一气吞元功需要攻击目标；期间没目标就交给打坐或正常选怪。"""
        if (not self._farm_heal_enabled or self._farm_recovery or self._farm_meditation_context
                or self._farm_heal_pending or now < self._farm_heal_next_at or not (hero and target)):
            return False
        self._farm_heal_next_at = now + 0.4
        try:
            from tools.live_combat import read_unit_health
            from tools.skill_runtime import BuffReader, SkillStartReader

            health = read_unit_health(pm, hero)
            if not health:
                return False
            current, maximum = health
            if not (0 < current <= maximum and current * 100 < maximum * self._farm_heal_threshold):
                return False
            casts, buffs = SkillStartReader(pm), BuffReader(pm)
            casts.read(hero)
            buffs.read(hero)

            def cast() -> dict | None:
                if (not self._farm_heal_enabled or not (self._auto_farm or self._range_farm)
                        or (self._dungeon is not None and self._dungeon.active)
                        or self._scene_address != scene or self._bridge is not bridge):
                    return None
                return bridge.cast_farm_heal(scene_address=scene, target_address=target)

            result = self._farm_action(cast)
            if not result:
                return False
            finished = time.monotonic()
            if result.get('dispatched') is True:
                skill_id = int(result['skill_id'])
                info = _farm_skill_catalog().skill(skill_id)
                self._farm_heal_pending = {
                    'scene': scene, 'hero': hero, 'skill_id': skill_id, 'target': target_name,
                    'sent_at': finished, 'deadline': finished + 2.5,
                    'cooldown': max(1.0, float(result.get('skill_cd_ms') or 45000) / 1000),
                    'casts': casts, 'buffs': buffs, 'buff_ids': set(getattr(info, 'self_buffs', ())),
                }
                self._farm_heal_next_at = finished + 2.5
                return True
            cooldown = float(result.get('cooldown_ms') or 0) / 1000
            self._farm_heal_next_at = finished + min(5.0, max(2.0, cooldown))
            reason = result.get('reason')
            if reason and reason != 'cooldown' and finished - self._farm_heal_failure_at >= 20.0:
                self._farm_heal_failure_at = finished
                detail = {'skill_not_equipped_or_unreadable': '武学槽未装备或暂不可读',
                          'target_unavailable': '当前锁定的敌人已失效',
                          'skill_state_unreadable': '技能冷却状态无法确认'}.get(reason, reason)
                self._log('挂机', f'PID {self.pid} 一气吞元功未请求：{detail}')
        except _FarmDodgePriority:
            raise
        except Exception as exc:  # noqa: BLE001 — 技能失败不能阻断挂机。
            self._farm_heal_next_at = time.monotonic() + 30.0
            self._log('挂机', f'PID {self.pid} 一气吞元功暂不可用：{exc}', level=logging.WARNING)
        return False

    def _begin_farm_meditation(self, pm: Any, bridge: Any, scene: int, hero: int,
                               now: float, *, task: bool,
                               already_sitting: bool | None = None) -> bool | None:
        from tools.skill_runtime import read_meditation_state

        if already_sitting is None:
            already_sitting = read_meditation_state(pm, hero) is True
        if not already_sitting and self._farm_meditation_animation_busy(
                pm, scene, hero, now):
            return None
        if not already_sitting:
            binding = self._position_binding
            manager = int(binding.manager) if binding is not None else 0
            kwargs: dict[str, Any] = {'scene_address': scene}
            if (not task and manager and self._scene_address == scene and self._hero_move_manager_class
                    and _read_ptr(pm, manager) == self._hero_move_manager_class):
                kwargs['manager_address'] = manager
            self._farm_action(bridge.meditate, **kwargs)
        self._farm_meditation_confirmed = already_sitting
        self._farm_meditation_confirm_by = now + 2.5
        if not task:
            self._clear_range_farm_pursuit()
            self._range_farm_return = None
            self._range_farm_next_move = 0.0
            self._range_farm_idle_return = False
        return already_sitting

    def _farm_meditation_animation_busy(self, pm: Any, scene: int, hero: int, now: float) -> bool:
        """打坐前等待出手/施法/移动动作结束；动作读不到时不阻塞。"""
        attack_at = float(self._auto_farm_attack_at or 0.0)
        if attack_at and now - attack_at < FARM_MEDITATION_SETTLE_SECONDS:
            return True
        try:
            from tools.skill_runtime import AnimationReader

            context = (id(pm), int(scene or 0), int(hero))
            if self._farm_attack_feedback_context != context:
                self._farm_attack_feedback_reader = AnimationReader(pm)
                self._farm_attack_feedback_context = context
                self._farm_attack_idle_observation = None
            info = self._farm_attack_feedback_reader.read(int(hero))
        except Exception:  # noqa: BLE001 — 读不到动作按可尝试处理，由 Buff 回读兜底。
            return False
        if not info:
            return False
        names = ' '.join(str(info.get(key) or '').lower() for key in ('anim_name', 'wait_name'))
        if any(word in names for word in ('attack', 'skill', 'cast')):
            return True
        if int(info.get('type_state') or 0) not in (0, 1):
            return True
        return bool(info.get('wait_name'))

    @staticmethod
    def _farm_meditation_retry_delay(reason: str) -> float:
        if reason in ("未检测到打坐 Buff", "打坐状态已解除"):
            return FARM_MEDITATION_RETRY_SECONDS
        return FARM_MEDITATION_STALL_RETRY_SECONDS

    def _farm_meditation_state_error(self, pm: Any, hero: int, now: float) -> str | None:
        from tools.skill_runtime import read_meditation_state

        sitting = read_meditation_state(pm, hero)
        if sitting is True:
            if not self._farm_meditation_confirmed:
                self._farm_meditation_confirmed = True
                self._log("挂机", f"PID {self.pid} 已确认打坐（Buff 2172011）")
            return None
        if self._farm_meditation_confirmed:
            return "打坐状态已解除" if sitting is False else None
        if now >= self._farm_meditation_confirm_by:
            return "未检测到打坐 Buff" if sitting is False else "无法读回打坐状态"
        return None

    def _farm_meditate_if_needed(self, pm: Any, bridge: Any, scene: int, hero: int,
                                 *, enabled_by_default: bool = False) -> None:
        """无怪时请求打坐，等客户端确认状态后再继续等回血。

        挂机页的打坐按阈值判断：生命高于阈值时无怪就直接换簇，不能坐下
        用打坐上下文压住巡图；坐下后生命 8 秒没有增长就放弃本次打坐。
        """
        from tools.live_combat import read_unit_health

        with self._state_lock:
            enabled = enabled_by_default or self._farm_meditation_enabled
            threshold = 50.0 if enabled_by_default else self._farm_meditation_threshold
        if not enabled:
            return
        context = (int(scene), int(hero))
        try:
            health = read_unit_health(pm, hero)
        except Exception:  # noqa: BLE001 — 生命读取失败不影响挂机。
            return
        if health and health[1] > 0 and health[0] >= health[1]:
            self._farm_meditation_context = None
            return
        if not health or not (0 < health[0] < health[1]):
            return
        if not enabled_by_default and health[0] * 100 >= health[1] * threshold:
            # 高于阈值：先游走去下一簇；否则打坐上下文会让巡图一直判不空。
            self._farm_meditation_context = None
            return
        now = time.monotonic()
        if self._farm_meditation_context == context:
            reason = self._farm_meditation_state_error(pm, hero, now)
            if health[0] < self._farm_meditation_hp:
                reason = "生命下降"
            elif health[0] > self._farm_meditation_hp:
                self._farm_meditation_hp = int(health[0])
                self._farm_meditation_progress_at = now
            elif now - self._farm_meditation_progress_at >= 8.0:
                reason = reason or "生命 8 秒未增长"
            if reason:
                self._farm_meditation_context = None
                self._farm_meditation_retry_at = now + self._farm_meditation_retry_delay(reason)
                self._log("挂机", f"PID {self.pid} {reason}（生命 {health[0]}/{health[1]}），继续挂机")
            return
        if now < self._farm_meditation_retry_at:
            return
        try:
            already_sitting = self._begin_farm_meditation(pm, bridge, scene, hero, now, task=enabled_by_default)
        except _FarmDodgePriority:
            self._farm_meditation_context = None
            raise
        except Exception as exc:  # noqa: BLE001
            self._farm_meditation_retry_at = now + 8.0
            self._log("挂机", f"打坐请求失败：{exc}", level=logging.WARNING)
        else:
            if already_sitting is None:
                if now - self._farm_meditation_wait_log_at >= 3.0:
                    self._farm_meditation_wait_log_at = now
                    self._log(
                        "挂机",
                        f"PID {self.pid} 生命 {health[0]}/{health[1]} 低于阈值，等待当前动作结束后打坐",
                    )
                return
            self._farm_meditation_context = context
            self._farm_meditation_hp = int(health[0])
            self._farm_meditation_progress_at = now
            hint = "" if enabled_by_default else f" 低于 {threshold:g}%"
            action = "已在打坐" if already_sitting else "已调用打坐入口，等待状态确认"
            self._log("挂机", f"PID {self.pid} 无怪且生命 {health[0]}/{health[1]}{hint}，{action}")

    def _farm_recover_between_targets(self, pm: Any, bridge: Any, snapshot: Any,
                                      hero: int, previous_target: int, now: float,
                                      *, enabled_by_default: bool = False) -> bool:
        """上一个目标结束后低血量先回血；异常或受伤时恢复战斗。"""
        from tools.live_combat import parsed_entities, read_unit_health

        with self._state_lock:
            enabled = enabled_by_default or self._farm_meditation_enabled
            threshold = 50.0 if enabled_by_default else self._farm_meditation_threshold
        context = (int(snapshot.scene_address), int(hero))
        recovery = self._farm_recovery
        if not enabled or not hero or (recovery and recovery["context"] != context):
            self._farm_recovery = None
            return False
        if not recovery and now < self._farm_meditation_retry_at:
            return False
        if not recovery and previous_target:
            # 快照中上个目标仍存活时不能中断当前战斗；消失或死亡才进入下一阶段。
            for _row, fields in parsed_entities(snapshot.entities):
                if (int(fields.get("unit_id") or 0) == previous_target
                        and not fields.get("is_dead")
                        and not fields.get("is_disposed")):
                    return False
        try:
            health = read_unit_health(pm, hero)
        except Exception:  # noqa: BLE001
            health = None
        if not health or not (0 < health[0] <= health[1]):
            self._farm_recovery = None
            return False
        current, maximum = health
        if recovery:
            if current * 100 >= maximum * recovery.get("target_percent", 80):
                self._farm_recovery = None
                self._farm_meditation_context = None
                self._log("挂机", f"生命恢复至 {current}/{maximum}，继续攻击")
                return False
            reason = self._farm_meditation_state_error(pm, hero, now)
            if current < recovery["health"]:
                reason = "生命下降"
            elif now - recovery["progress_at"] >= 8:
                reason = reason or "生命长时间未增长"
            if reason:
                self._farm_recovery = None
                self._farm_meditation_context = None
                self._farm_meditation_retry_at = now + self._farm_meditation_retry_delay(reason)
                self._log("挂机", f"PID {self.pid} {reason}（生命 {current}/{maximum}），退出等待")
                return False
            if current > recovery["health"]:
                recovery["progress_at"] = now
            recovery["health"] = current
            return True
        if current * 100 >= maximum * threshold:
            return False
        # 承接空场分支的同一次打坐请求，避免再次调用取消已经生效的打坐。
        started = self._farm_meditation_context != context
        if started:
            from tools.skill_runtime import read_meditation_state

            already_sitting = read_meditation_state(pm, hero) is True
            if not already_sitting and self._farm_meditation_animation_busy(
                    pm, snapshot.scene_address, hero, now):
                if now - self._farm_meditation_wait_log_at >= 3.0:
                    self._farm_meditation_wait_log_at = now
                    self._log(
                        "挂机",
                        f"PID {self.pid} 生命 {current}/{maximum} 低于 {threshold:g}%，等待当前动作结束后打坐",
                    )
                return True
            try:
                if not enabled_by_default and not already_sitting and self._farm_mount is not None:
                    if self._farm_action(self._farm_mount.ensure_dismounted, snapshot.scene_address, hero, now,
                                         interrupt_mount=True):
                        return True
                already_sitting = self._begin_farm_meditation(
                    pm, bridge, snapshot.scene_address, hero, now,
                    task=enabled_by_default, already_sitting=already_sitting)
            except _FarmDodgePriority:
                raise
            except Exception as exc:  # noqa: BLE001
                self._farm_meditation_retry_at = now + 8.0
                self._log("挂机", f"低血量打坐请求失败：{exc}", level=logging.WARNING)
                return False
            if already_sitting is None:
                return True
            self._farm_meditation_context = context
        target_percent = max(80.0, threshold)
        self._farm_recovery = {"context": context, "progress_at": now, "health": current,
                               "target_percent": target_percent}
        self._auto_farm_last_target = 0
        self._auto_farm_last_unit = 0
        self._auto_farm_hp = None
        if started:
            action = "已在打坐" if already_sitting else "已调用打坐入口，等待状态确认"
            self._log("挂机", f"PID {self.pid} 生命 {current}/{maximum} 低于 {threshold:g}%，{action}，目标 {target_percent:g}%")
        return True

    def _task_recover_between_targets(self, snapshot: Any, hero: int, previous_target: int) -> bool:
        if self._pm is None or self._bridge is None:
            return False
        return self._farm_recover_between_targets(
            self._pm, self._bridge, snapshot, hero, previous_target, time.monotonic(),
            enabled_by_default=True,
        )

    def _task_meditate_when_idle(self, scene: int, hero: int) -> None:
        if self._pm is not None and self._bridge is not None:
            self._farm_meditate_if_needed(self._pm, self._bridge, scene, hero,
                                         enabled_by_default=True)

    def _task_meditation_attack(self) -> None:
        # 攻击会打断打坐；下一次目标结束时允许重新请求。
        self._farm_meditation_context = None

    def _task_meditation_finished(self) -> None:
        self._farm_recovery = None
        self._farm_meditation_context = None

    def current_selected_monster_name(self) -> str | None:
        """读取游戏当前选中的怪物名称，供挂机设置面板快速加入名称过滤。

        顺手记录「名称 → config_id」：面板点「+」时就把这只怪的刷怪点
        关联好，游走不用等真正打到它才知道该去哪些点。
        """
        info = self._current_selected_unit(3)
        if info is None:
            return None
        name, config_id = info
        if name and config_id:
            try:
                from tools.monster_points import remember_config_names

                remember_config_names([(config_id, name)])
            except Exception:  # noqa: BLE001 — 记录失败不影响名称读取
                pass
        return name

    def current_selected_player_name(self) -> str | None:
        """读取游戏当前选中的玩家名称，供 PK 名单使用。"""
        info = self._current_selected_unit(1)
        return info[0] if info else None

    def enemy_names(self) -> list[str]:
        """读取关系列表里的仇人名字，供 PK 名单刷新使用。"""
        pm, bridge = self._pm, self._bridge
        if pm is None or bridge is None:
            return []
        with self._state_lock:
            scene = int(self._scene_address or 0)
        if not scene:
            return []
        from tools.relation_reader import read_enemy_names

        if not self._relation_class:
            try:
                data = json.loads(bridge.reflect_class("RelationItemComponent"))
                self._relation_class = int(str(data.get("class_address") or "0"), 0)
            except Exception:  # noqa: BLE001 — 反射失败时只走场景注册表。
                self._relation_class = 0
        return read_enemy_names(pm, scene, self._relation_class)

    def _current_selected_unit(self, config_type: int) -> tuple[str, int] | None:
        pm = self._pm
        if pm is None:
            return None
        try:
            with self._state_lock:
                scene = int(self._scene_address or 0)
                layout = self._task_layout
            if not scene:
                return None
            from tools.live_combat import find_select_component
            from tools.mail_object_reader import _read_ptr
            from tools.task_live_reader import read_scene_task_state

            hero = int(_read_ptr(pm, scene + 104) or 0)
            direct_read_used = False
            # 点击“+”的瞬间，游戏可能还没把选中目标写进组件；短重试几次。
            for attempt in range(4):
                component = find_select_component(pm, scene)
                selected = int(_read_ptr(pm, component + 88) or 0) if component else 0
                if selected:
                    snapshot = None
                    if layout is not None and not direct_read_used:
                        snapshot = read_scene_task_state(pm, layout, scene=scene)
                        direct_read_used = True
                    if snapshot is None:
                        snapshot = self._read_farm_snapshot()
                    info = self._match_selected_entity(snapshot, selected, config_type, hero)
                    if info:
                        return info
                if attempt < 3:
                    time.sleep(0.05)
        except Exception:  # noqa: BLE001 — 面板快捷读取失败不影响挂机。
            return None
        return None

    @staticmethod
    def _match_selected_entity(
        snapshot: Any,
        selected: int,
        config_type: int,
        hero: int,
    ) -> tuple[str, int] | None:
        """按选中指针找实体，返回 ``(名称, config_id)``。"""
        for row in getattr(snapshot, "entities", ()) or ():
            try:
                fields = json.loads(str(row.get("fields") or "{}"))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            try:
                address = int(str(fields.get("unit_address") or row.get("address") or "0"), 0)
            except (TypeError, ValueError):
                continue
            if address != selected:
                continue
            actual_type = int(fields.get("config_type") or 0)
            unit_type = int(fields.get("unit_type") or 0)
            kind = str(fields.get("kind") or "")
            if config_type == 1:
                if address == hero:
                    return None
                if actual_type != 1 and unit_type != 1000 and kind not in ("角色", "玩家"):
                    return None
            else:
                if actual_type == 1 or unit_type == 1000 or kind in ("角色", "玩家"):
                    return None
                if actual_type != config_type and kind != "怪物":
                    return None
            name = str(
                fields.get("unit_name")
                or row.get("name")
                or fields.get("config_name")
                or ""
            ).strip()
            if not name:
                return None
            return name, int(fields.get("config_id") or 0)
        return None

    def _read_farm_snapshot(self) -> Any:
        pm, layout = self._pm, self._task_layout
        if pm is None or layout is None:
            return None
        from tools.task_live_reader import read_bound_task_state, read_live_task_state, read_scene_task_state

        with self._state_lock:
            scene = self._scene_address
            unit_component = self._unit_component_address
            task_component = self._task_component_address
        snapshot = None
        if scene and unit_component:
            snapshot = read_bound_task_state(
                pm,
                layout,
                scene=scene,
                unit_component=unit_component,
                task_component=task_component,
            )
        if snapshot is None and scene:
            # 过图重建组件时先从当前场景注册表重绑定，不受全堆扫描冷却影响。
            snapshot = read_scene_task_state(pm, layout, scene=scene)
        if snapshot is None:
            # 缓存地址失效时才允许全进程解析，且必须限速：0.9s 一次的
            # 1 GiB 分片扫描会打满游戏内存带宽，表现为越跑越卡直至卡死。
            if not self._scan_guard("units"):
                return
            snapshot = read_live_task_state(pm, layout)
        if not snapshot.scene_address:
            return
        if not snapshot.unit_component_address:
            return None
        with self._state_lock:
            self._scene_address = snapshot.scene_address
            self._unit_component_address = snapshot.unit_component_address
            self._task_component_address = snapshot.task_component_address
        self._observe_scene_points(snapshot)
        return snapshot

    def _observe_scene_points(self, snapshot: Any) -> None:
        """挂机/副本共用的只读采点，复用场景快照，不增加扫描或游戏动作。"""
        with self._state_lock:
            dungeon_active = self._dungeon is not None and self._dungeon.active
            if not (self._auto_farm or self._range_farm or dungeon_active
                    or (self._mining is not None and self._mining.active)):
                return
            pm, scene, cached_map = self._pm, self._scene_address, int(self._map_id or 0)
        if pm is None or not scene or snapshot.scene_address != scene:
            return
        if not self._scene_points_lock.acquire(blocking=False):
            return
        try:
            now = time.monotonic()
            context_key = (scene, cached_map)
            if self._scene_points_context == context_key and now < self._scene_points_next_at:
                return
            self._scene_points_context = context_key
            self._scene_points_next_at = now + 1.0
            # 快照读取可能先于慢线程过图回读：用属于本场景的地图组件确认归属，
            # 不把旧 _map_id 当作新场景的地图；无法确认时跳过这次采集。
            context = self._read_map_component_cheap(pm, scene)
            map_id = int((context or {}).get("map_id") or 0)
            if not map_id or self._scene_address != scene or self._pm is not pm:
                return
            from tools.live_combat import parsed_entities
            entities = parsed_entities(snapshot.entities)
            try:
                from app.core.dungeon import remember_gate_positions, transfer_units
                if self._scene_points_gates is None:
                    self._scene_points_gates = transfer_units()
                if remember_gate_positions(map_id, (fields for _row, fields in entities),
                                           self._scene_points_gates):
                    self._log("采点", f"地图 {map_id}：已记录新发现的副本入口点")
            except Exception:  # noqa: BLE001 — 门点失败不影响怪点和战斗。
                pass
            try:
                from tools.collection_points import remember_mineral_positions
                added = remember_mineral_positions(
                    map_id, ({**fields, "name": row.get("name") or ""}
                             for row, fields in entities))
                if added:
                    self._log("采点", f"地图 {map_id}：已记录 {added} 个新发现的矿点")
            except Exception:  # noqa: BLE001 — 矿点失败不影响门点、怪点和当前动作。
                pass
            monsters = [(row, fields, 0.0) for row, fields in entities
                        if fields.get("config_type") == 3 and not fields.get("is_dead")
                        and not fields.get("is_disposed")]
            if monsters:
                try:
                    self._learn_monster_names(
                        (int(fields.get("config_id") or 0),
                         str(row.get("name") or fields.get("unit_name") or ""))
                        for row, fields, _distance in monsters)
                except Exception:  # noqa: BLE001 — 名称映射失败不影响采点。
                    pass
                # 副本不依赖挂机名称设置，采本图普通怪；挂机沿用名称过滤。
                self._record_farm_point(pm, monsters, map_id, collect_all=dungeon_active)
        except Exception:  # noqa: BLE001 — 观察失败不得打断快照或当前动作。
            pass
        finally:
            self._scene_points_lock.release()

    def _record_farm_point(self, pm: Any, monsters: list[Any], map_id: int,
                           *, collect_all: bool = False) -> None:
        """把普通怪所在区域聚成中心点；副本采集可不限定挂机名称。

        挂机只记名称过滤命中的普通怪，副本采集当前地图的普通怪；两者都
        排除精英/BOSS。同一片 20m 内的同类怪只写簇中心。
        """
        name_filter = str(self._auto_farm_name if self._auto_farm and not self._range_farm
                          else self._range_farm_name).strip()
        if not map_id or not monsters or (not collect_all and not name_filter):
            return
        from tools.live_combat import name_tier, parse_name_tiers
        from tools.monster_points import remember_learned_point

        tiers = parse_name_tiers(name_filter)
        groups: dict[int, tuple[str, list[tuple[float, float, float]]]] = {}
        for row, fields, _distance in monsters:
            if fields.get("is_dead") or fields.get("is_disposed"):
                continue
            if int(fields.get("config_type") or 0) != 3:
                continue
            config_id = int(fields.get("config_id") or 0)
            position = fields.get("position")
            name = str(row.get("name") or fields.get("unit_name") or "")
            if config_id < 100_000 or not position or len(position) < 3:
                continue
            if not collect_all and name_tier(name, tiers) is None:
                continue
            if self._is_farm_elite(pm, fields, name=name):
                continue
            try:
                point = (float(position[0]), float(position[1]), float(position[2]))
            except (TypeError, ValueError):
                continue
            if all(math.isfinite(value) for value in point):
                groups.setdefault(config_id, (name, []))[1].append(point)
        recorded: list[tuple[str, list[float]]] = []
        now_ts = time.monotonic()
        for config_id, (name, points) in groups.items():
            # 同一只怪每 5 秒最多采样一次：否则 hits 每个 tick 都涨，密度
            # 就失去意义了。
            sample_key = (map_id, config_id)
            if now_ts - self._farm_point_sample_at.get(sample_key, -math.inf) < 5.0:
                continue
            self._farm_point_sample_at[sample_key] = now_ts
            for center, count in _cluster_centers(points, 20.0):
                if remember_learned_point(map_id, config_id, name, center,
                                          observed=count):
                    recorded.append((name, center))
        if not recorded:
            return
        if self._range_farm_wander and not collect_all:
            self._wander_points_changed()
        for name, center in recorded:
            self._log("巡图",
                      f"采到「{name}」的刷怪点 ({center[0]:.1f}, {center[2]:.1f})，"
                      f"已固化到地图 {map_id} 的点位")

    def _counter_riding_away(self, scene: int, hero: int, player: Any, now: float) -> bool:
        """只读确认实际骑马移动；上马读条、失败、原地受阻均保留反击资格。"""
        try:
            mount = self._farm_mount_controller()
            mounted = bool(scene and hero and player is not None and mount is not None
                           and mount.is_mounted(scene, hero))
        except Exception:  # noqa: BLE001 — 无法确认骑乘不能据此停用反击。
            mounted = False
        if not mounted:
            self._counter_travel_motion = None
            return False
        position = (float(player[0]), float(player[2]))
        motion = self._counter_travel_motion
        if (motion is None or motion['scene'] != scene or motion['hero'] != hero
                or now < motion['sampled_at']
                or now - motion['sampled_at'] > 2 * COUNTER_TRAVEL_PROGRESS_SECONDS):
            self._counter_travel_motion = {
                'scene': scene, 'hero': hero, 'position': position,
                'sampled_at': now, 'progress_at': None}
            return False
        elapsed = now - motion['sampled_at']
        travelled = math.dist(position, motion['position'])
        if travelled >= COUNTER_TRAVEL_PROGRESS_DISTANCE and elapsed > 0:
            # 忽略在原地缓慢抖动；跨多个慢 tick 的旧位移也不能证明还在离开。
            if elapsed <= COUNTER_TRAVEL_PROGRESS_SECONDS:
                motion['progress_at'] = now
            motion['position'], motion['sampled_at'] = position, now
        elif elapsed >= COUNTER_TRAVEL_PROGRESS_SECONDS:
            motion['position'], motion['sampled_at'] = position, now
        progressed_at = motion['progress_at']
        return (progressed_at is not None
                and now - progressed_at < COUNTER_TRAVEL_PROGRESS_SECONDS)

    def _reset_counter_observation(self, reason: str = "挂机状态切换") -> None:
        self._counter_seen.clear()
        self._counter_hit_records = None
        self._counter_check_at = 0.0
        self._end_counter(reason)

    def _counter_attack_tick(self, pm: Any, bridge: Any, snapshot: Any, now: float,
                             range_value: float, range_label: str, hero: int,
                             player: Any, *, travelling: bool = False) -> bool:
        """Only new in-game damage records can nominate a current scene player."""
        with self._state_lock:
            if (not self._counter_attack or snapshot is None or self._farm_death_active
                    or self._watch_guard_mode in ("near", "question")):
                self._counter_travel_motion = None
                return False
            threshold = max(1, int(self._counter_hits or 2))
        from tools.counter_hit_records import CounterHitRecords, read_counter_hit_rows
        from tools.live_combat import is_player_unit, parsed_entities, select_and_attack, unit_distance
        from tools.mail_object_reader import _read_i64

        scene = int(getattr(snapshot, "scene_address", 0) or 0)
        hero_unit_id = int(_read_i64(pm, hero + 16) or 0) if hero else 0
        if not scene or not hero_unit_id:
            self._end_counter("本机身份读取失败")
            return False
        if (self._counter_scene, self._counter_hero_id) != (scene, hero_unit_id):
            self._counter_scene, self._counter_hero_id = scene, hero_unit_id
            self._reset_counter_observation("场景或角色已切换")

        hits = []
        if now >= self._counter_check_at:
            self._counter_check_at = now + COUNTER_RECORD_INTERVAL
            if self._counter_hit_records is None:
                self._counter_hit_records = CounterHitRecords()
            cursor = self._counter_hit_records
            try:
                rows = read_counter_hit_rows(pm, bridge, self._task_layout, scene)
                if self._counter_hit_records is not cursor:
                    return False  # 读记录期间挂机或场景已重置。
                hits = cursor.consume(rows)
            except Exception as exc:  # 读取失败时保留游标，下一轮再读。
                if now >= self._counter_record_error_at:
                    self._counter_record_error_at = now + 30.0
                    self._log("挂机", f"反击：记录频道暂不可读：{exc}", level=logging.WARNING)

        if travelling and self._counter_riding_away(scene, hero, player, now):
            self._end_counter("已骑马持续离开，继续赶路")
            self._counter_seen.clear()
            return False
        if not travelling:
            self._counter_travel_motion = None
        if not hits and not self._counter_seen and not self._counter_target:
            return False

        players: dict[int, dict[str, Any]] = {}
        names: dict[str, set[int]] = {}
        for _row, fields in parsed_entities(snapshot.entities):
            unit_id = int(fields.get("unit_id") or 0)
            if not unit_id or fields.get("is_dead") or fields.get("is_disposed"):
                continue
            if hits and (name := str(fields.get("unit_name") or "").strip()):
                # 同名玩家或同名怪都不能作为光凭名字反击的目标。
                names.setdefault(name, set()).add(unit_id)
            if unit_id != hero_unit_id and fields.get("config_type") == 1 and is_player_unit(fields):
                players[unit_id] = fields
        self._counter_prune(players, player)
        for message_id, name, damage in hits:
            matches = names.get(name, set())
            if len(matches) != 1:
                continue
            attacker_id = next(iter(matches))
            fields = players.get(attacker_id)
            if fields is None:
                continue
            distance = unit_distance(player, fields.get("position"))
            if distance is None or distance > COUNTER_ATTACK_RESET_DISTANCE:
                continue
            previous = self._counter_seen.get(attacker_id)
            count = previous[1] + 1 if previous and now - previous[2] <= 30.0 else 1
            self._counter_seen[attacker_id] = (message_id, count, now)
            self._combat_event("counter_evidence", attacker_id=attacker_id, attacker_name=name,
                               hero_id=hero_unit_id, message_id=message_id, damage=damage,
                               source="record_channel", count=count, threshold=threshold,
                               distance=distance, attack_range=range_value,
                               eligible=count >= threshold and distance <= float(range_value))
            if count <= threshold:
                range_note = f"，超出反击距离 {range_value:.1f}m" if distance > range_value else ""
                self._log("挂机", f"反击识别：{name} 打到我 {count}/{threshold} 次"
                          f"，本次伤害 {damage}，距离 {distance:.1f}m{range_note}")
            if self._counter_target == attacker_id:
                self._counter_until = now + COUNTER_ATTACK_ENGAGE_TIMEOUT
        # 只考虑“次数够了、而且人已经在我攻击范围内”的；不在范围内的只留计数，
        # 不追过去——主要工作还是打怪。
        attack_distance = max(0.0, float(range_value or 0.0))
        best: tuple[int, int, float] | None = None
        for unit_id, (_message_id, count, _at) in self._counter_seen.items():
            if count < threshold or now - _at >= COUNTER_ATTACK_ENGAGE_TIMEOUT:
                continue
            fields = players.get(unit_id)
            if fields is None or fields.get("is_dead") or fields.get("is_disposed"):
                continue
            distance = unit_distance(player, fields.get("position"))
            if distance is None or distance > attack_distance:
                continue
            if best is None or count > best[1]:
                best = (unit_id, count, distance)
        with self._state_lock:
            engaged = int(self._counter_target or 0)
            engaged_until = float(self._counter_until or 0.0)
        target: tuple[int, float] | None = None
        if best is not None:
            unit_id, count, distance = best
            target = (unit_id, distance)
            with self._state_lock:
                newly = engaged != unit_id
                self._counter_target = unit_id
                if newly:
                    self._counter_until = (self._counter_seen[unit_id][2]
                                           + COUNTER_ATTACK_ENGAGE_TIMEOUT)
                    self._counter_attack_at = 0.0
                    self._counter_result_status = None
            if newly:
                self._log("挂机",
                          f"反击：{players[unit_id].get('unit_name') or '玩家'} 连续攻击我 "
                          f"{count} 次且已进入攻击范围（{distance:.1f}m），开始反击")
        elif engaged:
            fields = players.get(engaged)
            if fields is None or fields.get("is_dead") or fields.get("is_disposed"):
                self._end_counter("对方已离开当前场景")
            else:
                distance = unit_distance(player, fields.get("position"))
                if distance is None or distance > attack_distance:
                    self._end_counter("对方走出攻击范围")
                elif now >= engaged_until:
                    self._end_counter(
                        f"{COUNTER_ATTACK_ENGAGE_TIMEOUT:.0f} 秒没再攻击我")
                else:
                    target = (engaged, distance)
        if target is None:
            return False
        unit_id, distance = target
        unit_address = int(str(players[unit_id].get("unit_address") or "0"), 0)
        if not unit_address:
            self._end_counter("读不到目标地址")
            return False
        try:
            mining_move = (self._mining_io is not None and self._mining is not None
                           and self._mining.active and self._mining_io.route)
            if ((self._range_farm_return or self._range_farm_move or mining_move)
                    and not self._navigation_lock_owner(self.pid)):
                from tools.live_pathing import resolve_move_manager
                manager = resolve_move_manager(pm, bridge, scene)
                self._farm_action(bridge.hero_start_move_by_point, manager_address=manager,
                                  target=player, timeout=1.5)
                self._range_farm_return = None
                self._range_farm_move = None
                self._range_farm_retry = None
                self._range_farm_retry_target = 0
                self._range_farm_pursuit = None
                self._range_farm_last_target = None
                if mining_move:
                    self._mining_io.invalidate_route()
            mount = self._farm_mount_controller()
            if mount is not None and self._farm_action(
                    mount.ensure_dismounted, scene, hero, now, interrupt_mount=True):
                return True
            # 与普通挂机相同的出手间隔，避免每 tick 重新选中打断动作。
            if self._counter_attack_at and now - self._counter_attack_at < FARM_ATTACK_INTERVAL:
                return True
            self._counter_attack_at = now
            result = self._farm_action(
                select_and_attack, pm, bridge, scene, hero, unit_address, distance=distance,
                range_value=range_value, range_label=range_label, force_attack=False)
            status = (bool(result.get("target_ok")), bool(result.get("attacked")))
            self._combat_event("counter_attack", target_id=unit_id,
                               target_name=players[unit_id].get("unit_name"),
                               distance=distance, attack_range=range_value, result=result)
            if status != self._counter_result_status:
                self._counter_result_status = status
                self._log("挂机", "反击出手：" + ("已下发攻击，选中回读确认"
                          if all(status) else "选中或攻击未确认，稍后重试"))
        except _FarmDodgePriority:
            raise
        except Exception as exc:  # noqa: BLE001 — 单次反击失败下一 tick 再试
            self._log("挂机", f"反击出手失败：{exc}", level=logging.WARNING)
            return True
        with self._state_lock:
            if all(status):
                self._auto_farm_last_target = unit_id
                # 反击使用独立证据，不能把上一只怪的掉血记到玩家名下。
                self._auto_farm_last_unit = 0
                self._auto_farm_hp = None
        return True

    def _counter_prune(self, players: dict[int, dict[str, Any]], player: Any) -> None:
        """清掉走远、离开当前场景或已死的攻击者计数。

        只看“现在离我多远”：他走开或我自己走开都会超过
        ``COUNTER_ATTACK_RESET_DISTANCE``，旧账不清的话下次擦肩而过会被立刻反击。
        """
        kept: dict[int, tuple[int, int, float]] = {}
        for unit_id, record in self._counter_seen.items():
            fields = players.get(unit_id)
            if fields is None or fields.get("is_dead") or fields.get("is_disposed"):
                continue
            position = fields.get("position")
            distance = None
            if position and player and len(position) >= 3:
                distance = math.hypot(float(position[0]) - float(player[0]),
                                      float(position[2]) - float(player[2]))
            if distance is None or distance > COUNTER_ATTACK_RESET_DISTANCE:
                continue
            kept[unit_id] = record
        self._counter_seen = kept

    def _end_counter(self, reason: str) -> None:
        with self._state_lock:
            target = int(self._counter_target or 0)
            self._counter_target = 0
            self._counter_until = 0.0
            self._counter_attack_at = 0.0
            self._counter_result_status = None
            if target and int(self._auto_farm_last_target or 0) == target:
                # 反击结束就把“正在打的这只”放开，别挡住定时切线。
                self._auto_farm_last_target = 0
                self._auto_farm_last_unit = 0
        if target:
            self._log("挂机", f"反击结束：{reason}")
            self._combat_event("counter_end", target_id=target, reason=reason)

    def _loot_drops_tick(self, pm: Any, bridge: Any, snapshot: Any, now: float,
                         hero: int, player: Any) -> bool:
        """自动拾取地面掉落盒（自己的/队伍共享），返回 True 表示本 tick 被接管。

        盒子是 ``config_type == 4`` 的单位，归属在
        ``Sining.UDropGroupDataComponent`` 里：``IsTeam`` 或 ``OwnerId`` 是我的
        才捡。靠近后直接调用游戏自身的拾取函数
        ``DropGroupComponentSystem.PickUpBox`` 拾取盒内物品，不模拟 F 快捷键。
        导航继续靠到 1m 内；靠近及等待总计 20 秒仍未消失就跳过，一分钟后再试。
        """
        with self._state_lock:
            enabled = self._farm_loot_drops
            blocked = ("角色死亡" if self._farm_death_active else
                       "等待打坐回血" if self._farm_meditation_context else "")
            if not enabled or snapshot is None:
                return False
        from tools.live_combat import parsed_entities, unit_distance
        from tools.live_drops import pickup_approach, read_drop_group
        from tools.live_pathing import step_move_toward

        scene = int(getattr(snapshot, "scene_address", 0) or 0)
        if scene != self._loot_scene:
            self._loot_eligible.clear()
            self._loot_skip.clear()
            self._loot_hold_unit = 0
            self._loot_move_at = 0.0
            self._loot_pick_at = 0.0
        hero_unit_id = 0
        avoid_zones = zones_for_map(self._map_id) if self._map_id else []
        drops: dict[int, dict[str, Any]] = {}
        capture_diagnostics = verbose_diagnostics()
        raw_boxes: list[dict[str, Any]] = []
        nearby_objects: list[dict[str, Any]] = []
        type_counts: dict[str, int] = {}
        for row, fields in parsed_entities(snapshot.entities):
            raw_type = fields.get("config_type")
            try:
                config_type = int(raw_type or 0)
            except (TypeError, ValueError):
                config_type = -1
            kind = str(fields.get("kind") or "")
            if kind == "角色":
                hero_unit_id = int(fields.get("unit_id") or 0)
            if capture_diagnostics:
                type_counts[str(raw_type)] = type_counts.get(str(raw_type), 0) + 1
                position = fields.get("position")
                distance = unit_distance(player, position) if position else None
                if config_type == 4 or (config_type not in (1, 3) and distance is not None
                                        and math.isfinite(distance) and distance <= 25.0):
                    entry = {
                        "unit_id": int(fields.get("unit_id") or 0) if config_type == 4 else fields.get("unit_id"),
                        "unit_address": fields.get("unit_address"),
                        "config_type": raw_type, "config_id": fields.get("config_id"), "kind": kind,
                        "name": row.get("name") or fields.get("config_name") or fields.get("unit_name"),
                        "position": position, "distance": round(distance, 2) if distance is not None else None,
                        "is_dead": fields.get("is_dead"), "is_disposed": fields.get("is_disposed"),
                    }
                    (raw_boxes if config_type == 4 else nearby_objects).append(entry)
            if config_type == 4:
                unit_id = int(fields.get("unit_id") or 0)
                if unit_id and not fields.get("is_dead") and not fields.get("is_disposed"):
                    drops[unit_id] = fields
        if capture_diagnostics:
            nearby_objects.sort(key=lambda item: item.get("distance") or 1e9)
            raw_boxes.sort(key=lambda item: item.get("distance") if item.get("distance") is not None else 1e9)
        if self._loot_hold_unit and self._loot_hold_unit not in drops:
            self._log("拾取", f"PID {self.pid} 掉落盒已离开场景列表，结束拾取检查")
            self._loot_hold_unit = 0
        # 新盒子首次出现立即核验归属，不能让上一帧的空列表缓存放行返程。
        new_drops = drops.keys() - self._loot_observed
        self._loot_observed = set(drops)
        approaches = {uid: pickup_approach(fields.get("position"), avoid_zones, FARM_LOOT_STOP_DISTANCE)
                      for uid, fields in drops.items()}
        diag_needed = capture_diagnostics and bool(raw_boxes or nearby_objects or self._loot_diag_had_target)
        if new_drops or now >= self._loot_scan_at or scene != self._loot_scene:
            self._loot_scan_at = now + 1.0
            self._loot_scene = scene
            eligible: set[int] = set()
            details: dict[int, dict[str, Any]] = {}
            for unit_id, fields in drops.items():
                trace: dict[str, Any] | None = {} if diag_needed else None
                try:
                    address = int(str(fields.get("unit_address") or "0"), 0)
                    info = read_drop_group(pm, address, trace=trace)
                except Exception as exc:  # noqa: BLE001 — 单个掉落盒读取失败不影响后续 tick
                    info = None
                    if trace is not None:
                        trace.update(stage="error", reason="unexpected", error=repr(exc))
                own = bool(info and hero_unit_id and
                           (info["is_team"] or hero_unit_id in info["owners"]))
                if diag_needed:
                    details[unit_id] = {"info": info, "trace": trace, "eligible": own,
                                        "approach_xz": approaches[unit_id],
                                        "inside_avoid_zone": position_in_zones(fields.get("position"), avoid_zones)}
                if own:
                    eligible.add(unit_id)
            self._loot_eligible = eligible
            if diag_needed:
                first_observation = not self._loot_diag_had_target
                self._write_loot_diagnostic({
                    "record": "loot_diagnostic",
                    "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "monotonic": round(now, 3),
                    "pid": self.pid, "scene": scene, "player": list(player),
                    "hero_unit_id": hero_unit_id, "feature_enabled": enabled,
                    "blocked_reason": blocked, "entities_by_config_type": type_counts,
                    "held_unit": self._loot_hold_unit,
                    "pickup_response": self._loot_pick_response,
                    "boxes": [{**box, **(details.get(box["unit_id"]) or {})}
                              for box in raw_boxes],
                    "nearby_non_monster_objects": nearby_objects[:24],
                })
                if first_observation or new_drops:
                    nearest = []
                    for box in raw_boxes[:3]:
                        detail = details.get(box["unit_id"]) or {}
                        nearest.append(
                            f"ID {box['unit_id']} {box.get('distance')}m "
                            f"归属={'本人/队伍' if detail.get('eligible') else '未通过或读取失败'}")
                    for obj in nearby_objects[:3]:
                        nearest.append(f"非怪物体 {obj.get('kind')} 类型{obj.get('config_type')} "
                                       f"{obj.get('distance')}m")
                    self._log("拾取诊断", "发现拾取检查对象：" + "；".join(nearest))
            self._loot_diag_had_target = bool(raw_boxes or nearby_objects)
        if blocked:
            return False
        if not hero_unit_id or not drops:
            self._loot_hold_unit = 0
            return False
        with self._state_lock:
            eligible = set(self._loot_eligible)
            skip = {unit_id: until for unit_id, until in self._loot_skip.items()
                    if until > now}
            self._loot_skip = skip
        best: tuple[float, int] | None = None
        for unit_id in eligible.intersection(drops):
            if unit_id in skip:
                continue
            distance = unit_distance(player, drops[unit_id].get("position"))
            if distance is None or not math.isfinite(distance) or distance > FARM_LOOT_DROP_DISTANCE:
                continue
            if distance > FARM_LOOT_STOP_DISTANCE and approaches[unit_id] is None:
                if unit_id in new_drops:
                    self._log("拾取", f"PID {self.pid} 掉落盒 {unit_id} 在避让区内，圈外够不到，不进入")
                continue
            if best is None or distance < best[0]:
                best = (distance, unit_id)
        if best is None:
            self._loot_hold_unit = 0
            return False
        distance, unit_id = best
        position = drops[unit_id].get("position")
        new_target = self._loot_hold_unit != unit_id
        if new_target:
            # 拾取覆盖旧路点，完成后从实际位置重规划，避免续走旧的返程或脱困队列。
            self._range_farm_return = None
            self._clear_range_farm_pursuit()
            self._range_farm_next_move = 0.0
            self._loot_hold_unit = unit_id
            self._loot_hold_until = now + FARM_LOOT_HOLD_SECONDS
            self._loot_move_at = 0.0
            self._loot_pick_at = 0.0
            self._loot_pick_response = ""
        elif now > self._loot_hold_until:
            self._loot_skip[unit_id] = now + FARM_LOOT_SKIP_SECONDS
            self._loot_hold_unit = 0
            self._log("拾取", f"PID {self.pid} 靠近或自动拾取超时，暂时跳过掉落盒", level=logging.WARNING)
            return False
        if distance <= FARM_LOOT_STOP_DISTANCE:
            if now < self._loot_pick_at:
                return True
            first_pick = not self._loot_pick_at
            self._loot_pick_at = now + FARM_LOOT_PICK_INTERVAL
            try:
                # 手动按 F 需要一次打开拾取面板、第二次才真正拾取；
                # 这里绕过快捷键，直接调用面板最终使用的游戏拾取函数。
                address = int(str(drops[unit_id].get("unit_address") or "0"), 0)
                response = bridge.pickup_loot(scene_address=scene, drop_unit_address=address)
                self._loot_pick_response = str(response)
                if first_pick:
                    self._log("拾取", f"PID {self.pid} 掉落盒 {unit_id}（{distance:.2f}m）直接拾取返回：{response}")
            except Exception as exc:  # noqa: BLE001 — 旧桥接或函数调用失败时跳过，避免卡住挂机
                self._loot_skip[unit_id] = now + FARM_LOOT_SKIP_SECONDS
                self._loot_hold_unit = 0
                self._log("拾取", f"PID {self.pid} 直接拾取失败：{exc}（需重启游戏更新桥接）", level=logging.WARNING)
                return False
            return True
        if now < self._loot_move_at:
            return True
        self._loot_move_at = now + 0.8
        approach = approaches[unit_id]
        edge = position_in_zones(position, avoid_zones)
        if edge and new_target:
            self._log("拾取", f"PID {self.pid} 掉落盒 {unit_id} 在避让区边缘，"
                      f"前往圈外拾取点 ({approach[0]:.2f}, {approach[1]:.2f})")
        try:
            result = self._farm_action(step_move_toward, pm, bridge, scene, hero, player,
                              approach,
                              # 预留客户端停止和导航格吸附误差，避免停在拾取范围外
                              # 后每次只规划不足半米的路径，永远够不到拾取范围。
                              stop_distance=0.0 if edge else 0.3,
                              max_chunk=20.0, require_path=True,
                              recovery_search=True, unstick=4.0, continuous=True,
                              **({"avoid_map_id": self._map_id, "strict_avoid": edge} if avoid_zones else {}))
            if not result.get("moved"):
                raise RuntimeError(str(result.get("reason") or "移动未确认"))
        except _FarmDodgePriority:
            raise
        except Exception as exc:  # noqa: BLE001 — 走不过去就先跳过这个盒子
            reason = str(exc)
            # move-inactive 通常是正在攻击/施法或刚上马的短暂拒绝，不是路不可达；
            # 只短暂让给战斗，几秒后仍会重新尝试，避免面前盒子被跳过整整一分钟。
            skip_seconds = 2.0 if reason == "move-inactive" else FARM_LOOT_SKIP_SECONDS
            self._loot_skip[unit_id] = now + skip_seconds
            self._loot_hold_unit = 0
            if now - self._loot_log_at >= 5.0:
                self._loot_log_at = now
                self._log("拾取", f"PID {self.pid} 走向掉落盒失败（{distance:.1f}m）：{exc}", level=logging.WARNING)
            return False
        if now - self._loot_log_at >= 10.0:
            self._loot_log_at = now
            self._log("拾取", f"PID {self.pid} 前往掉落盒（{distance:.1f}m，自己的/队伍共享）")
        return True

    def _write_loot_diagnostic(self, record: dict[str, Any]) -> None:
        """仅开发版留存拾取识别现场；日志失败不能影响挂机或拾取。"""
        if not verbose_diagnostics():
            return
        try:
            from pathlib import Path
            from common.paths import local_root

            root = local_root(Path(__file__).resolve().parents[2])
            path = root / "runtime" / "reports" / f"loot_diagnostics_{self.pid}.jsonl"
            try:
                if path.stat().st_size > 4 * 1024 * 1024:
                    path.replace(path.with_suffix(".jsonl.1"))
            except FileNotFoundError:
                pass
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        except Exception as exc:  # noqa: BLE001 — 诊断写入失败不能打断拾取
            if time.monotonic() - getattr(self, "_loot_diag_error_at", 0.0) >= 30.0:
                self._loot_diag_error_at = time.monotonic()
                self._log("拾取", f"写拾取诊断失败：{exc}", level=logging.WARNING)

    # ── 自动交易（收货模式）──────────────────────────────────────────────
    def _tick_auto_deal(self) -> None:
        """慢 tick：自动接受交易请求、按定价对账、两段锁定确认。

        对账原则：应收总价 = Σ 单价 × 对方数量；只有「应收 == 已放入通宝」且
        对方物品签名稳定 1.5 秒才锁定；锁定后对方一改就解锁重算；双方都锁定
        且金额相等才确认。通宝不足整单取消。
        """
        with self._state_lock:
            if not self._auto_deal:
                return
            pm = self._pm
            scene = int(self._scene_address or 0)
        if pm is None or not scene:
            return
        now = time.monotonic()
        if now < self._auto_deal_action_at:
            return
        from tools import auto_deal_settings
        from tools.bag_preview import item_config_names
        from tools.guaji_items import bag_items_strict
        from tools.live_deal import (CURRENCY_CONFIG_IDS, REQUEST_STATE_REQUEST,
                                     SESSION_STATE_CANCEL, SESSION_STATE_CONFIRM,
                                     SESSION_STATE_LOCK, SESSION_STATE_UNLOCK,
                                     TRADE_STATE_COMPLETE, TRADE_STATE_REQUEST, deal_in_session,
                                     currency_total, read_deal, trade_signature)

        try:
            deal = read_deal(pm, scene)
        except Exception as exc:  # noqa: BLE001 — 读失败下一 tick 再试
            if now - self._auto_deal_last_error_at >= 10.0:
                self._auto_deal_last_error_at = now
                self._log("自动交易", f"读取交易状态失败：{exc}", level=logging.WARNING)
            return
        if not deal:
            self._finish_auto_deal()
            return
        if int(deal.get("unit_id") or 0) == 0:
            self._finish_auto_deal()
            return
        unit_id = int(deal["unit_id"])
        if deal["state"] == TRADE_STATE_COMPLETE or (
                deal["my_confirm"] and deal["he_confirm"]):
            # 服务端已完成（双方确认）：记一次成交，等组件消失再复位。
            if self._auto_deal_recorded_for != unit_id:
                self._auto_deal_recorded_for = unit_id
                self._record_auto_deal(deal)
            self._auto_deal_last_deal = deal
            self._auto_deal_started_at = 0.0
            return
        state_parts = (deal["request_state"], deal["state"], deal["deal_type"],
                       int(deal["my_lock"]), int(deal["he_lock"]),
                       int(deal["my_confirm"]))
        if state_parts != self._auto_deal_state_logged:
            self._auto_deal_state_logged = state_parts
            self._log("自动交易",
                      f"状态 RequestState={deal['request_state']} "
                      f"State={deal['state']} DealType={deal['deal_type']} "
                      f"我方锁={int(deal['my_lock'])} 对方锁={int(deal['he_lock'])}")
        if unit_id == self._auto_deal_cancelled_for:
            return

        if not deal_in_session(deal):
            # 只应答待处理的邀约；接受、取消、拒绝和超时状态都不能再应答。
            if (deal["state"] == TRADE_STATE_REQUEST
                    and deal["request_state"] == REQUEST_STATE_REQUEST
                    and now >= self._auto_deal_skip.get(unit_id, 0.0)):
                self._accept_auto_deal(unit_id, str(deal.get("name") or ""), now)
            return

        self._auto_deal_last_deal = deal
        self._auto_deal_accept_for = 0
        self._auto_deal_accept_tries = 0
        if not self._auto_deal_started_at:
            self._auto_deal_started_at = now
        if now - self._auto_deal_started_at > 90.0:
            self._cancel_auto_deal(unit_id, now, "交易超过 90 秒没有完成")
            return
        if now < self._auto_deal_skip.get(unit_id, 0.0):
            self._cancel_auto_deal(unit_id, now, "刚刚取消过这笔交易")
            return

        names = item_config_names()
        due = 0
        for item in deal.get("he_goods") or []:
            name = str(names.get(int(item["config_id"])) or "")
            due += int(round(self._auto_deal_price(name) * int(item["count"])))
        paid = currency_total(deal)
        self._auto_deal_last_due = due
        self._auto_deal_last_paid = paid
        try:
            available = sum(int(row["count"]) for row in bag_items_strict(pm, scene)
                            if int(row["config_id"]) in CURRENCY_CONFIG_IDS)
        except Exception as exc:  # noqa: BLE001 — 背包读不到先不动
            if now - self._auto_deal_last_error_at >= 10.0:
                self._auto_deal_last_error_at = now
                self._log("自动交易", f"读取背包通宝失败：{exc}", level=logging.WARNING)
            return
        if due > paid + available:
            self._cancel_auto_deal(unit_id, now,
                                   f"通宝不足：需要 {due}，身上只有 {paid + available}")
            return
        if due > paid:
            self._put_auto_deal_currency(pm, scene, due - paid, now)
            return
        if due < paid:
            self._remove_auto_deal_currency(deal, now)
            return

        sig = trade_signature(deal)
        if sig != self._auto_deal_signature:
            self._auto_deal_signature = sig
            self._auto_deal_stable_at = now
            self._auto_deal_confirm_sent = False
            return
        if self._auto_deal_stable_at <= 0:
            self._auto_deal_stable_at = now
            return

        if deal["my_lock"]:
            if self._auto_deal_unlocking:
                self._auto_deal_action_at = now + 1.2
                return
            if paid != self._auto_deal_locked_paid or sig != self._auto_deal_locked_sig:
                self._auto_deal_unlocking = self._send_auto_deal_session(
                    SESSION_STATE_UNLOCK, unit_id, now, "对方改了物品，已请求解锁")
                self._auto_deal_action_at = now + 1.2
                return
            if deal["he_lock"] and not deal["my_confirm"] and not self._auto_deal_confirm_sent:
                self._auto_deal_confirm_sent = self._send_auto_deal_session(
                    SESSION_STATE_CONFIRM, unit_id, now,
                    f"双方已锁定，已请求确认（{paid} 通宝 / {len(sig)} 项）")
                self._auto_deal_action_at = now + 1.0
            return
        self._auto_deal_unlocking = False
        if now - self._auto_deal_stable_at < 1.5:
            return
        if self._send_auto_deal_session(SESSION_STATE_LOCK, unit_id, now,
                                        f"对账完成，已请求锁定 {paid} 通宝"):
            self._auto_deal_locked_sig = sig
            self._auto_deal_locked_paid = paid
        self._auto_deal_action_at = now + 1.0

    def _auto_deal_price(self, name: str) -> float:
        """按名称查单价：精确优先，其次包含匹配（'梧竹令' 覆盖 凡/极/圣）。"""
        prices = self._auto_deal_prices
        if not prices or not name:
            return 0.0
        if name in prices:
            return float(prices[name])
        best = 0.0
        for key, value in prices.items():
            if key and (key in name or name in key):
                best = max(best, float(value))
        return best

    def _accept_auto_deal(self, unit_id: int, name: str, now: float) -> None:
        if self._auto_deal_accept_for != unit_id:
            self._auto_deal_accept_for = unit_id
            self._auto_deal_accept_tries = 0
            self._auto_deal_accept_at = 0.0
        if self._auto_deal_accept_tries >= 3 or now < self._auto_deal_accept_at:
            return
        try:
            self._bridge.deal_agree(scene_address=self._scene_address, accept=True)
        except Exception as exc:  # noqa: BLE001 — 下一 tick 重试
            if now - self._auto_deal_last_error_at >= 10.0:
                self._auto_deal_last_error_at = now
                self._log("自动交易", f"接受交易失败：{exc}", level=logging.WARNING)
            return
        self._auto_deal_accept_tries += 1
        self._auto_deal_accept_at = now + 2.0
        self._auto_deal_action_at = now + 0.8
        if self._auto_deal_accept_tries == 1:
            self._log("自动交易", f"已应答 {name or unit_id} 的交易请求，等待进入交易")

    def _put_auto_deal_currency(self, pm: Any, scene: int, gap: int,
                                now: float) -> None:
        """从背包挑通宝堆放进交易；非绑定优先，一堆不够下一 tick 继续。"""
        from tools.guaji_items import bag_items_strict
        from tools.live_deal import CURRENCY_CONFIG_IDS

        try:
            stacks = [row for row in bag_items_strict(pm, scene)
                      if int(row["config_id"]) in CURRENCY_CONFIG_IDS
                      and int(row["count"]) > 0]
        except Exception as exc:  # noqa: BLE001
            self._log("自动交易", f"读取通宝失败：{exc}", level=logging.WARNING)
            return
        if not stacks:
            self._cancel_auto_deal(int(self._auto_deal_last_deal.get("unit_id") or 0)
                                   if self._auto_deal_last_deal else 0,
                                   now, "背包里没有通宝")
            return
        stacks.sort(key=lambda row: (row["is_bind"], -int(row["count"])))
        stack = stacks[0]
        count = min(int(gap), int(stack["count"]))
        try:
            self._bridge.deal_put_item(scene_address=scene,
                                       item_id=int(stack["item_id"]), count=count)
        except Exception as exc:  # noqa: BLE001
            self._log("自动交易", f"放入通宝失败：{exc}", level=logging.WARNING)
            return
        self._auto_deal_action_at = now + 0.6
        self._log("自动交易", f"放入 {count} 通宝（还需 {max(0, gap - count)}）")

    def _remove_auto_deal_currency(self, deal: dict[str, Any], now: float) -> None:
        """已放入的通宝比应收多：整格取回，下一 tick 再按差额重放。"""
        from tools.live_deal import CURRENCY_CONFIG_IDS

        for item in deal.get("my_goods") or []:
            if int(item["config_id"]) not in CURRENCY_CONFIG_IDS:
                continue
            try:
                self._bridge.deal_remove_item(scene_address=self._scene_address,
                                              item_id=int(item["item_id"]))
            except Exception as exc:  # noqa: BLE001
                self._log("自动交易", f"取回通宝失败：{exc}", level=logging.WARNING)
                return
            self._auto_deal_action_at = now + 0.6
            self._log("自动交易", f"对方减少物品，取回 {int(item['count'])} 通宝重新对账")
            return

    def _send_auto_deal_session(self, state: int, unit_id: int, now: float, note: str) -> bool:
        try:
            self._bridge.deal_session(scene_address=self._scene_address, state=state,
                                      partner_id=unit_id)
        except Exception as exc:  # noqa: BLE001
            if now - self._auto_deal_last_error_at >= 10.0:
                self._auto_deal_last_error_at = now
                self._log("自动交易", f"交易操作失败：{exc}", level=logging.WARNING)
            return False
        self._log("自动交易", note)
        return True

    def _cancel_auto_deal(self, unit_id: int, now: float, reason: str) -> None:
        from tools.live_deal import SESSION_STATE_CANCEL

        try:
            self._bridge.deal_session(scene_address=self._scene_address,
                                      state=SESSION_STATE_CANCEL)
        except Exception as exc:  # noqa: BLE001
            self._log("自动交易", f"取消交易失败：{exc}", level=logging.WARNING)
        if unit_id:
            self._auto_deal_skip[unit_id] = now + 30.0
        self._auto_deal_cancelled_for = int(unit_id)
        self._auto_deal_action_at = now + 1.2
        self._log("自动交易", f"{reason}，已取消这笔交易")

    def _finish_auto_deal(self) -> None:
        """交易组件消失：按上一份快照结算成交记录。"""
        deal = self._auto_deal_last_deal
        if deal:
            unit_id = int(deal.get("unit_id") or 0)
            if (deal.get("my_lock") and deal.get("he_lock")
                    and self._auto_deal_recorded_for != unit_id):
                self._record_auto_deal(deal)
            elif (not deal.get("my_lock") and int(deal.get("state") or 0) == 2
                    and self._auto_deal_recorded_for != unit_id):
                self._log("自动交易", f"交易结束（未完成）：{deal.get('name') or ''}")
        self._auto_deal_last_deal = None
        self._auto_deal_signature = ()
        self._auto_deal_stable_at = 0.0
        self._auto_deal_confirm_sent = False
        self._auto_deal_locked_sig = ()
        self._auto_deal_locked_paid = 0
        self._auto_deal_started_at = 0.0
        self._auto_deal_unlocking = False
        self._auto_deal_cancelled_for = 0
        self._auto_deal_state_logged = ()
        self._auto_deal_last_due = 0
        self._auto_deal_last_paid = 0
        self._auto_deal_recorded_for = 0
        self._auto_deal_accept_for = 0
        self._auto_deal_accept_tries = 0
        self._auto_deal_action_at = time.monotonic() + 0.5

    def _record_auto_deal(self, deal: dict[str, Any]) -> None:
        from tools import auto_deal_settings
        from tools.bag_preview import item_config_names
        from tools.live_deal import CURRENCY_CONFIG_IDS, currency_total

        names = item_config_names()
        got: dict[str, int] = {}
        for item in deal.get("he_goods") or []:
            if int(item["config_id"]) in CURRENCY_CONFIG_IDS:
                continue
            name = str(names.get(int(item["config_id"])) or
                       f"道具{item['config_id']}")
            got[name] = got.get(name, 0) + int(item["count"])
        gave = currency_total(deal)
        if not got and not gave:
            return
        record = {
            "at": time.strftime("%m-%d %H:%M"),
            "partner": str(deal.get("name") or ""),
            "got": sorted([[name, count] for name, count in got.items()],
                          key=lambda row: -row[1]),
            "gave": [["九州通宝", gave]] if gave else [],
        }
        auto_deal_settings.append_deal(record)
        got_text = "、".join(f"{name}×{count}" for name, count in record["got"][:6])
        self._log("自动交易",
                  f"成交：{record['partner'] or '玩家'} 给了 {got_text or '空'}，"
                  f"付 {gave} 通宝")

    def _tick_auto_farm(self, *, patrol: bool = False, allow_move: bool = True,
                        dungeon: Any = None, snapshot: Any = None,
                        local_only: bool = False,
                        combat_anchor: tuple[float, float] | None = None,
                        lost_target: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """普通挂机：读场景单位 → 名称/范围过滤 → 先选中再攻击。

        每次 tick 读目标 11012 生命：掉血说明目标正在受伤；连续 3 秒没掉血
        则临时跳过该目标，换下一个（同优先级始终优先最近的怪）。
        ``patrol=True`` 时（范围挂机）对攻击范围外的目标用 A* 走过去；
        ``allow_move=False`` 时（寻路被外部占用）只打攻击范围内的怪，不移动。
        """
        with self._state_lock:
            if not (self._auto_farm or self._range_farm or dungeon):
                return
            # 监测避让停手期间不选怪、不出手（站街层仍允许打附近怪）。
            watch_guard = self._watch_guard_mode
            if watch_guard == "question":
                return
            if self._range_farm:
                name_filter = self._range_farm_name
            else:
                name_filter = self._auto_farm_name
            range_limit = self._auto_farm_range
            anchor = self._range_farm_anchor if patrol else None
            leash = self._range_farm_range
        if combat_anchor is not None and patrol and dungeon is None:
            anchor = combat_anchor
            leash = min(leash, max(15.0, SEARCH_LOOKAHEAD / 2.0
                                   + FARM_ROUTE_ENCOUNTER_LEASH_MARGIN))
        if dungeon is not None:
            name_filter = ""
            range_limit = 0
            anchor = (dungeon.point["position"][0], dungeon.point["position"][2])
            leash = dungeon.radius
        pm = self._pm
        bridge = self._bridge
        layout = self._task_layout
        if pm is None or bridge is None or layout is None:
            return
        from tools.live_combat import (
            current_attack_range,
            name_tier,
            parsed_entities,
            parse_name_tiers,
            read_unit_health,
            select_and_attack as _select_and_attack,
            unit_distance,
        )
        from tools.mail_object_reader import _read_ptr
        if snapshot is None:
            snapshot = self._read_farm_snapshot()
        if snapshot is None:
            return
        hero = _read_ptr(pm, snapshot.scene_address + 104)
        player = self._position
        if player is None:
            return
        now = time.monotonic()
        self._combat_sample(snapshot, hero, now, dungeon=dungeon)
        try:
            if dungeon is None:
                self._tick_guaji_place(pm, bridge, snapshot, now)
        except Exception as exc:  # noqa: BLE001
            if now - self._auto_farm_move_error_at >= 10.0:
                self._auto_farm_move_error_at = now
                self._log("挂机", f"自动放心镜异常：{exc}", level=logging.WARNING)
        previous_target = self._auto_farm_last_target
        tiers = parse_name_tiers(name_filter)
        range_value, range_label = current_attack_range(
            pm, bridge, snapshot.scene_address, hero
        )
        if dungeon is None and range_label == "远程":
            with self._state_lock:
                range_value = self._farm_remote_attack_range
            range_label = "远程·自定"
        elif dungeon is None and "近战" in range_label:
            # 实测普攻近战命中距离约 3m；技能表可能给得更远，按实测收窄，
            # 避免对远怪下发攻击后游戏提示“距离目标过远”。
            range_value = min(range_value, 3.0)
        with self._state_lock:
            map_id = int(self._map_id or 0)
        avoid_zones = zones_for_map(map_id) if dungeon is None and patrol and map_id else []
        elite_unit_ids: set[int] = set()
        monsters: list[tuple[dict[str, Any], dict[str, Any], float]] = []
        for row, fields in parsed_entities(snapshot.entities):
            if fields.get("config_type") != 3 or fields.get("is_dead") or fields.get("is_disposed"):
                continue
            if (dungeon is not None and dungeon.boss_fight
                    and int(fields.get("config_id") or 0) in dungeon.bosses):
                # 李牧的 Unit.position 长期停在出生点。和野外精英一样，按模型
                # 距离决定出手/追击；点位归属仍按原快照，不能因 Boss 走动而丢失。
                spawn = fields.get("position")
                fields = {**self._farm_live_elite_fields(pm, fields, snapshot.scene_address, now),
                          "_dungeon_spawn": spawn}
            elif dungeon is None and self._is_farm_elite(pm, fields, name=str(row.get("name") or "")):
                elite_unit_ids.add(int(fields.get("unit_id") or 0))
                if self._auto_farm_elite_mode == "fight":
                    fields = self._farm_live_elite_fields(pm, fields, snapshot.scene_address, now)
            position = fields.get("position")
            distance = unit_distance(player, position)
            if distance is None or self._farm_target_blocked_by_zone(position, avoid_zones, distance, range_value):
                continue
            if dungeon is not None and (
                (not dungeon.boss_fight and int(fields.get("config_id") or 0) in dungeon.bosses)
                or int(fields.get("unit_id") or 0) in getattr(dungeon, "dead_monsters", ())
            ):
                continue
            monsters.append((row, fields, distance))
        last_hit_enabled = dungeon is None and not patrol and self._farm_last_hit_enabled
        check_first_hurt = dungeon is None and not last_hit_enabled
        damaged_health = None
        if dungeon is not None and previous_target and dungeon.boss_fight:
            # 躲避、预警挡路和追击都没有出手机会，不计入连续攻击无伤害的 3 秒。
            if not any(int(f.get("unit_id") or 0) == previous_target and d <= range_value
                       for _, f, d in monsters):
                self._auto_farm_hp_at = now
        if check_first_hurt and previous_target and previous_target not in elite_unit_ids:
            current_distance = next((distance for _, fields, distance in monsters
                                     if int(fields.get('unit_id') or 0) == previous_target), None)
            if current_distance is None:
                # 未回显不算攻击失败，等真实目标出现再计时。
                self._auto_farm_hp_at = now
            elif current_distance > range_value:
                self._farm_release_attack_target(bridge, snapshot.scene_address, previous_target)
                if patrol and allow_move:
                    # 已确认出圈；旧移动的节流不应推迟切近怪或重新起步。
                    self._range_farm_next_move = 0.0
                self._log('挂机', f'停止锁定目标（ID {previous_target}）：已离开 {range_value:.1f}m 射程'
                                  f'，当前 {current_distance:.1f}m')
                self._combat_event('farm_target_range_lost', target_id=previous_target,
                                   distance=current_distance, attack_range=range_value)
            else:
                damaged_health = self._check_farm_damage(pm, now)
        else:
            damaged_health = self._check_farm_damage(pm, now)
        role = _read_utf16(pm, _read_ptr(pm, hero + 112)) if check_first_hurt and hero and monsters else ""
        if last_hit_enabled and monsters:
            # 抢尾刀要先有“别人打得多快”的实时数据：采样范围内怪物的血量曲线。
            try:
                self._last_hit_observe(pm, monsters, range_value, now)
            except Exception:  # noqa: BLE001 — 采样失败不影响正常打怪
                pass
        elite_targets = [
            (distance, row, fields)
            for row, fields, distance in monsters
            if int(fields.get("unit_id") or 0) in elite_unit_ids
        ] if dungeon is None else []
        if dungeon is None and self._auto_farm_elite_mode == "fight":
            self._capture_farm_boss_skills(pm, snapshot.scene_address, player, elite_targets)
            if not self._navigation_lock_owner(self.pid):
                self._update_farm_dodge(pm, bridge, snapshot, hero, player, elite_targets)
                if self._farm_dodge is not None and (self._farm_dodge.active or self._farm_dodge.casting):
                    return
        if dungeon is None and self._auto_farm_elite_mode == "avoid" and allow_move:
            try:
                handled = self._farm_handle_avoid(
                    pm, bridge, player, elite_targets, now
                )
            except Exception as exc:  # noqa: BLE001
                handled = False
                if now - self._auto_farm_move_error_at >= 10.0:
                    self._auto_farm_move_error_at = now
                    self._log("挂机", f"精英避让异常：{exc}", level=logging.WARNING)
            if handled:
                self._range_farm_idle_return = False
                return
        wander_engagement = dungeon is None and patrol and self._range_farm_wander
        patrol_open_range = (max(1.0, range_value - 1.0)
                             if wander_engagement and allow_move and range_label == '远程·自定'
                             else range_value)

        def ready_range(target_id: int, target_position: Any) -> float:
            # 只为新接战留一米余量；已开打的目标仍可在完整射程内继续打。
            if (patrol_open_range >= range_value or target_id == self._auto_farm_last_target
                    or target_id in elite_unit_ids or self._range_farm_retry_blocked.get(target_id, 0.0) > now):
                return range_value
            if anchor and target_position and len(target_position) >= 3:
                # 目标离活动边界太远时，用圈内能达到的距离，避免为了凑一米走出圈。
                boundary_gap = math.hypot(float(target_position[0]) - anchor[0],
                                          float(target_position[2]) - anchor[1]) - leash
                return min(range_value, max(patrol_open_range, boundary_gap + 0.25))
            return patrol_open_range

        at_lost_target = False
        if dungeon is None and patrol and allow_move and lost_target:
            # 客户端按角色位置裁剪可见单位。A* 吸附到附近导航格、绕开障碍或
            # 短暂卡顿时，刚看到的怪会从快照里消失一两秒；若立即清掉临时圈
            # 并返程，走回可见范围后又重新追过去，就形成原地的四五次往返。
            # 这里只在短时间内沿用最后一次真实坐标，仍由同一条追击路线走，
            # 不会无依据地满地图寻找，也不会对这条旧坐标直接发起攻击。
            hint = lost_target
            target_id = int(hint.get('unit_id') or 0)
            hint_scene = int(hint.get('scene') or 0)
            seen_at = float(hint.get('seen_at') or 0.0)
            age = now - seen_at
            present_live = any(
                int(fields.get('unit_id') or 0) == target_id and not fields.get('is_dead')
                for _row, fields, _distance in monsters
            )
            confirmed_dead = False
            for _row, state in parsed_entities(snapshot.entities):
                if int(state.get('unit_id') or 0) == target_id:
                    confirmed_dead = bool(state.get('is_dead') or state.get('is_disposed'))
                    break
            hint_elite = bool(hint.get('elite'))
            hint_name = str(hint.get('name') or '')
            hint_position = hint.get('position')
            valid_filter = (self._auto_farm_elite_mode == 'fight' if hint_elite
                            else name_tier(hint_name, tiers) is not None)
            blocked = (self._range_farm_retry_blocked.get(target_id, 0.0) > now
                       or self._auto_farm_skip.get(target_id, 0.0) > now)
            hint_distance = (None if position_in_zones(hint_position, avoid_zones)
                             else unit_distance(player, hint_position))
            same_pursuit = (snapshot.scene_address == hint_scene and target_id
                            and self._range_farm_pursuit == (target_id, hint_scene))
            hint_range = range_value if hint_elite else ready_range(target_id, hint_position)
            at_lost_target = (same_pursuit and not present_live and hint_distance is not None
                              and hint_distance <= hint_range)
            if (same_pursuit and 0.0 <= age <= FARM_TARGET_SNAPSHOT_GRACE
                    and hint_distance is not None and hint_distance > hint_range
                    and not present_live and not confirmed_dead and valid_filter
                    and not blocked):
                # 只在“正在追、可能被视野裁掉”时沿用旧坐标；已经在攻击距离内
                # 打完（pursuit 已清）的目标消失就是死了，不能为它再干站 4 秒。
                if not hint.get('grace_logged'):
                    hint['grace_logged'] = True
                    self._combat_event(
                        'farm_target_hint', target_id=target_id,
                        position=(float(hint_position[0]), float(hint_position[2])),
                        distance=hint_distance, age=age,
                        grace=FARM_TARGET_SNAPSHOT_GRACE,
                    )
                lost_fields = {
                    'config_type': 3,
                    'unit_id': target_id,
                    'unit_address': '0x0',
                    'config_id': int(hint.get('config_id') or 0),
                    'position': [float(value) for value in hint_position[:3]],
                    'is_dead': False,
                    'is_disposed': False,
                    '_lost_observation': True,
                }
                if hint_elite:
                    elite_unit_ids.add(target_id)
                monsters.append(({'name': hint_name}, lost_fields, hint_distance))
            elif age > FARM_TARGET_SNAPSHOT_GRACE and not hint.get('expired_logged'):
                hint['expired_logged'] = True
                self._combat_event('farm_target_hint_expired', target_id=target_id,
                                   age=age, position=hint_position)
        pursuit = self._range_farm_pursuit if dungeon is None and patrol else None
        first_hurt_reads: dict[int, str | None] = {}

        def first_hurt_owner(fields: dict[str, Any]) -> str | None:
            unit_id = int(fields.get('unit_id') or 0)
            if unit_id not in first_hurt_reads:
                first_hurt_reads[unit_id] = self._read_farm_first_hurt_owner(pm, fields, snapshot.scene_address)
            return first_hurt_reads[unit_id]

        if pursuit and allow_move and not self._navigation_lock_owner(self.pid):
            pursued = next(((row, fields, distance) for row, fields, distance in monsters
                            if int(fields.get("unit_id") or 0) == pursuit[0]), None)
            target = pursued[1] if pursued else None
            foreign_pursuit = False
            low_value_pursuit = ''
            if check_first_hurt and pursued and pursuit[0] not in elite_unit_ids:
                owner = first_hurt_owner(pursued[1])
                foreign_pursuit = bool(self._farm_foreign_first_hurt(role, pursued[0], pursuit[0], owner, now))
                if not foreign_pursuit:
                    decision = self._farm_target_value(pm, snapshot.scene_address, pursued[1],
                                                       role, owner, pursued[2], range_value, now)
                    low_value_pursuit = decision.reason
                    if low_value_pursuit:
                        self._note_farm_target_value(pursued[0], pursuit[0], decision, pursued[2], now)
            chase = self._range_farm_retry
            if (pursued and check_first_hurt and pursuit[0] not in elite_unit_ids
                    and not foreign_pursuit and not low_value_pursuit
                    and chase and chase['target_id'] == pursuit[0]):
                correction = chase.get('attack_correction')
                if correction and pursued[2] <= range_value and not pursued[1].get('_lost_observation'):
                    started, progressed, best_distance = correction
                    distance_now = pursued[2]
                    if distance_now <= best_distance - 0.3:
                        progressed, best_distance = now, distance_now
                        chase['attack_correction'] = (started, progressed, best_distance)
                    correction_done = distance_now <= chase['stop_distance'] + 0.5
                    if not correction_done and (now - progressed >= FARM_ATTACK_CORRECTION_STALL
                                                or now - started >= FARM_ATTACK_CORRECTION_LIMIT):
                        # A* 接受路点不等于能走到。原地抖动/换路点不刷新这条接战预算。
                        low_value_pursuit = '未命中后的补位没有走通，暂时换怪'
                        self._range_farm_retry_blocked[pursuit[0]] = now + FARM_SKIP_SECONDS
                        self._auto_farm_skip[pursuit[0]] = now + FARM_SKIP_SECONDS
                        self._combat_event('farm_attack_correction_abandoned', target_id=pursuit[0],
                                           distance=distance_now, best_distance=best_distance,
                                           elapsed=round(now - started, 2), stalled=round(now - progressed, 2))
                elif pursued[2] <= ready_range(pursuit[0], pursued[1].get('position')):
                    chase.pop('closing', None)
                elif not pursued[1].get('_lost_observation'):
                    # 角色在动并不代表追得上：单独检查与怪物之间的距离进展。
                    started, progressed, best_distance = chase.setdefault('closing', (now, now, pursued[2]))
                    if pursued[2] <= best_distance - 0.3:
                        progressed, best_distance = now, pursued[2]
                        chase['closing'] = (started, progressed, best_distance)
                    if now - progressed >= FARM_CHASE_NO_CLOSER or now - started >= FARM_CHASE_MAX_SECONDS:
                        low_value_pursuit = '持续未进入射程，暂停追这只怪'
                        self._range_farm_retry_blocked[pursuit[0]] = now + FARM_SKIP_SECONDS
                        self._combat_event('farm_chase_out_of_reach', target_id=pursuit[0],
                                           distance=pursued[2], attack_range=range_value,
                                           seconds=round(now - started, 2),
                                           best_distance=best_distance)
            pos = target.get("position") if target else None
            out_of_range = (anchor is not None and pos and len(pos) >= 3 and
                            math.hypot(float(pos[0]) - anchor[0], float(pos[2]) - anchor[1]) > leash + range_value)
            if target is not None and pursuit[0] not in elite_unit_ids:
                target_name = str(pursued[0].get("name") or "")
                # 修改名称过滤后，旧追怪路线也必须立即服从新候选规则。
                out_of_range = out_of_range or name_tier(target_name, tiers) is None
            if target is not None and pursuit[0] in elite_unit_ids:
                elite_limit = range_value + (8.0 if self._farm_elite_rejoining(pursuit[0], now) else 0.0)
                out_of_range = (self._auto_farm_elite_mode != "fight"
                                or unit_distance(player, pos) is None
                                or unit_distance(player, pos) > elite_limit)
            if pursuit[1] != snapshot.scene_address:
                self._clear_range_farm_pursuit()
            elif target is None or out_of_range or foreign_pursuit or low_value_pursuit:
                # 单次空快照不等于目标死亡。连续缺失才停止旧追击，避免
                # “追怪→空快照返程→目标再出现又追怪”每半秒反向一次。
                move_state = self._range_farm_move
                confirmed_gone = False
                for entity in snapshot.entities:
                    try:
                        state = json.loads(str(entity["fields"]))
                    except (ValueError, TypeError, KeyError):
                        continue
                    if int(state.get("unit_id") or 0) == pursuit[0]:
                        confirmed_gone = bool(state.get("is_dead") or state.get("is_disposed"))
                        break
                if (target is None and not at_lost_target and not monsters and not confirmed_gone and move_state
                        and move_state.get("scene") == snapshot.scene_address):
                    missing_since = move_state.setdefault("missing_since", now)
                    if now - missing_since < 1.0:
                        return
                if at_lost_target:
                    self._combat_event('farm_target_hint_reached', target_id=pursuit[0],
                                       distance=hint_distance, attack_range=range_value)
                if target is None and dungeon is None and self._range_farm_wander:
                    # 巡图路边怪短暂从快照消失时不要下发“原地停止”：每隔
                    # 一两秒来一次的停止指令会抵消返程/追击 A* 移动，表现
                    # 就是角色在马上一会儿转头一会儿停、一直原地打转。
                    self._clear_range_farm_pursuit()
                    self._range_farm_next_move = 0.0
                    self._log("范围挂机", "目标消失或超出活动范围和攻击距离，停止追击")
                else:
                    from tools.live_pathing import resolve_move_manager
                    try:
                        manager = resolve_move_manager(pm, bridge, snapshot.scene_address)
                        self._farm_action(bridge.hero_start_move_by_point, manager_address=manager,
                                          target=player, timeout=8.0)
                    except _FarmDodgePriority:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        self._log("范围挂机", f"停止追击失败：{exc}", level=logging.WARNING)
                        return
                    else:
                        self._clear_range_farm_pursuit()
                        self._range_farm_next_move = 0.0
                        message = ("目标首伤已归他人，停止追击" if foreign_pursuit
                                   else f"停止追击：{low_value_pursuit}" if low_value_pursuit
                                   else "目标消失或超出活动范围和攻击距离，停止追击")
                        self._log("范围挂机", message)
            elif self._range_farm_move:
                self._range_farm_move.pop("missing_since", None)
            pursuit = self._range_farm_pursuit
        skipped = {
            unit_id for unit_id, until in self._auto_farm_skip.items() if until > now
        }
        for unit_id in list(self._auto_farm_skip):
            if unit_id not in skipped:
                self._auto_farm_skip.pop(unit_id, None)
        candidates: list[
            tuple[tuple[int, int, bool], int, float, dict[str, Any], dict[str, Any]]
        ] = []
        alive_total = len(monsters)
        with self._state_lock:
            claim_active = dungeon is None and now <= self._guaji_claim_until
            claim_ids = set(self._guaji_own_ids) if claim_active else set()
        from tools import guaji_items

        # 被排除的怪连同原因记下来：日志里要能看出“身边明明有弟子却没打”。
        blocked: list[tuple[float, str, str]] = []
        # 巡图遇到别人正在打的普通怪就放行；固定挂机仍在原地复查。
        contested = False
        deferred_targets: list[tuple[float, str, str]] = []
        release_foreign_target = 0
        for row, fields, distance in monsters:
            is_guaji = guaji_items.is_guaji_unit_config(fields.get("config_id"))
            unit_id = int(fields.get("unit_id") or 0)
            monster_name = str(row.get("name") or "")
            elite = dungeon is None and unit_id in elite_unit_ids
            current_target = bool(unit_id and unit_id == self._auto_farm_last_target)
            if check_first_hurt and not elite and current_target:
                owner = first_hurt_owner(fields)
                if damaged_health is not None:
                    self._combat_event("farm_first_hurt_after_damage", target_id=unit_id,
                                       target_name=monster_name, health=damaged_health,
                                       first_hurt=self._farm_first_hurt_observation(owner))
                if self._farm_foreign_first_hurt(role, row, unit_id, owner, now):
                    blocked.append((distance, monster_name, f"首伤归属 {owner}"))
                    release_foreign_target = unit_id
                    contested = True
                    continue
            elite_limit = range_value + (8.0 if elite and patrol and self._farm_elite_rejoining(unit_id, now) else 0.0)
            if elite and (self._auto_farm_elite_mode != "fight" or distance > elite_limit):
                blocked.append((distance, monster_name, "精英未开启攻击或超出攻击距离"))
                continue
            if dungeon is None and patrol and self._range_farm_retry_blocked.get(unit_id, 0) > now:
                if distance > range_value or fields.get('_lost_observation'):
                    blocked.append((distance, monster_name, "刚追不到，暂时跳过"))
                    continue
                if unit_id in skipped:
                    blocked.append((distance, monster_name, "已出手未命中，暂时跳过"))
                    continue
            tier = 0 if elite else name_tier(row["name"], tiers)
            if tier is None:
                # 心镜怪即使刚召唤/属于自己，也不能绕过指定名称。
                blocked.append((distance, monster_name, "名称不匹配"))
                continue
            if not elite and range_limit > 0 and distance > range_limit:
                blocked.append((distance, monster_name, "超出搜索半径"))
                continue
            # 站桩挂机不追怪，也不要对超出攻击距离的目标反复出手。
            # 副本和范围挂机仅在允许移动的清怪阶段接近远目标。
            if (not patrol or not allow_move) and distance > range_value:
                blocked.append((distance, monster_name, "超出攻击距离"))
                continue
            if (patrol or dungeon is not None) and anchor and not local_only and not elite:
                position = fields.get("_dungeon_spawn") or fields.get("position")
                if not position or len(position) < 3:
                    blocked.append((distance, monster_name, "位置缺失"))
                    continue
                anchor_distance = math.hypot(
                    float(position[0]) - anchor[0],
                    float(position[2]) - anchor[1],
                )
                # 副本仍使用自己的区域规则；范围挂机限定角色位置，怪物可在边界外。
                encountered = (dungeon is not None and dungeon.boss_fight
                               and unit_id in getattr(dungeon, "encountered_bosses", ())
                               and int(fields.get("config_id") or 0) in dungeon.bosses)
                sweep = getattr(dungeon, "sweep", None)
                if (not encountered and anchor_distance > leash + (range_value if dungeon is None else 0)
                        and not (sweep is not None and sweep.covers(float(position[0]), float(position[2])))):
                    blocked.append((distance, monster_name, "超出挂机范围"))
                    continue
            if (dungeon is None and not elite and patrol and self._range_farm_wander
                    and combat_anchor is None
                    and not self._range_farm_wander_arrived
                    and not self._range_farm_wander_seen
                    and not (pursuit and unit_id == pursuit[0])
                    and distance > max(10.0, range_value + FARM_ROUTE_NEARBY_APPROACH)):
                # 远处目标由巡图的顺路探测处理；近怪直接接战。
                blocked.append((distance, monster_name, "赶路中不绕路"))
                continue
            if (dungeon is None and not elite and patrol and self._range_farm_wander
                    and combat_anchor is None and anchor is not None
                    and not self._range_farm_wander_arrived
                    and not self._range_farm_wander_seen
                    and not (pursuit and unit_id == pursuit[0])
                    and distance > range_value + FARM_ROUTE_NEARBY_APPROACH):
                position = fields.get('position')
                if position and ((position[0] - player[0]) * (anchor[0] - player[0])
                                 + (position[2] - player[2]) * (anchor[1] - player[2])) < 0:
                    blocked.append((distance, monster_name, '赶路中不回头追怪'))
                    continue
            # 普通打怪才限制首伤；抢尾刀允许打别人的怪，精英和 Boss 允许共斗。
            if check_first_hurt and not elite and distance > range_value and (
                    not (patrol and allow_move) or self._range_farm_retry_blocked.get(unit_id, 0.0) > now):
                blocked.append((distance, monster_name, "超出攻击距离"))
                continue
            wounded_fallback = False
            if check_first_hurt and not elite and not current_target:
                owner = first_hurt_owner(fields)
                if self._farm_foreign_first_hurt(role, row, unit_id, owner, now):
                    blocked.append((distance, monster_name, f"首伤归属 {owner}"))
                    contested = True
                    continue
                decision = self._farm_target_value(pm, snapshot.scene_address, fields,
                                                   role, owner, distance, range_value, now)
                if decision.reason:
                    blocked.append((distance, monster_name, decision.reason))
                    self._note_farm_target_value(row, unit_id, decision, distance, now)
                    # 游走时边走边观察，不让暂缓目标每帧清空无怪计时。
                    if decision.state == 'dropping':
                        contested = True
                    if not wander_engagement and decision.state in ('dropping', 'wounded_new', 'unconfirmed'):
                        deferred_targets.append((distance, monster_name, decision.reason))
                    continue
                wounded_fallback = decision.state == 'wounded'
            if (dungeon is not None and dungeon.boss_fight
                    and int(fields.get("config_id") or 0) in dungeon.bosses):
                group = (0, 0, False)
            elif claim_active and is_guaji:
                # 刚放出来的那一只最高优先，其他挂机怪次之，普通怪最后。
                group = (0, -1 if unit_id in claim_ids else tier, wounded_fallback)
            else:
                group = (1, tier, wounded_fallback)
            candidates.append(
                (group, 0 if distance <= ready_range(unit_id, fields.get('position')) else 1, distance, row, fields)
            )
        if release_foreign_target:
            self._farm_release_attack_target(bridge, snapshot.scene_address, release_foreign_target)
        if dungeon is None:
            if watch_guard != "near":
                try:
                    if self._counter_attack_tick(pm, bridge, snapshot, now, range_value,
                                                 range_label, hero, player,
                                                 travelling=patrol and not candidates):
                        self._range_farm_idle_return = False
                        return
                except _FarmDodgePriority:
                    raise
                except Exception as exc:  # noqa: BLE001 — 反击失败不影响正常挂机
                    if now - self._auto_farm_move_error_at >= 10.0:
                        self._auto_farm_move_error_at = now
                        self._log("挂机", f"自动反击异常：{exc}", level=logging.WARNING)
        # 站桩时旧目标出了射程（或被过滤）就不能继续打，允许先回血。
        recovery_target = previous_target if patrol or any(
            int(item[4].get('unit_id') or 0) == previous_target for item in candidates) else 0
        if (dungeon is None and allow_move and not self._navigation_lock_owner(self.pid)
                and self._farm_recover_between_targets(pm, bridge, snapshot, hero, recovery_target, now)):
            self._range_farm_idle_return = False
            return
        if (dungeon is None and self._farm_heal_enabled and self._auto_farm_last_unit
                and any(0 <= item[2] <= range_value and int(item[4].get('unit_id') or 0) == self._auto_farm_last_target
                        and not item[4].get('_lost_observation') for item in candidates)
                and self._tick_farm_heal(pm, bridge, snapshot.scene_address, hero, now,
                                         self._auto_farm_last_unit, self._auto_farm_last_name)):
            return
        if (dungeon is None and allow_move and watch_guard != "near"
                and not (patrol and self._range_farm)):
            # 自动拾取地面掉落盒：走近就自动进包，优先级排在反击之后、打怪之前。
            try:
                if self._loot_drops_tick(pm, bridge, snapshot, now, hero, player):
                    self._range_farm_idle_return = False
                    return
            except _FarmDodgePriority:
                raise
            except Exception as exc:  # noqa: BLE001 — 拾取失败不影响正常挂机
                if now - self._auto_farm_move_error_at >= 10.0:
                    self._auto_farm_move_error_at = now
                    self._log("拾取", f"自动拾取异常：{exc}", level=logging.WARNING)
        if not candidates:
            self._range_farm_retry = None
            self._range_farm_retry_target = 0
            if (dungeon is None and allow_move and not self._navigation_lock_owner(self.pid)
                    and (self._farm_meditation_context is not None
                         or not any(distance <= range_value for _, _, distance in monsters)) and hero):
                # 已经打坐时仍要复查完成/超时；附近出现非目标怪不能把等待标记留死。
                self._farm_meditate_if_needed(pm, bridge, snapshot.scene_address, hero)
            if deferred_targets:
                # 非游走挂机保留原来的血量复查及返程策略。
                self._range_farm_empty_since = None
                self._range_farm_wander_idle_since = 0.0
                self._range_farm_idle_return = False
                if not self._auto_farm_idle_logged:
                    _, deferred_name, deferred_reason = min(deferred_targets, key=lambda item: item[0])
                    self._log("挂机", f"附近仍有暂缓接战的「{deferred_name or '未知目标'}」："
                                              f"{deferred_reason}，保留当前位置继续复查")
                    self._combat_event('farm_target_value_hold', count=len(deferred_targets),
                                       nearest_name=deferred_name, reason=deferred_reason)
                    self._auto_farm_idle_logged = True
                if dungeon is None:
                    self._farm_clear_target(pm, snapshot.scene_address, now)
                    self._auto_farm_last_target = 0
                    self._auto_farm_last_unit = 0
                    self._auto_farm_hp = None
                    self._farm_last_hit_holding = False
                return
            if dungeon is None and patrol and allow_move:
                empty = self._range_farm_empty_since
                if empty is None or empty[0] != snapshot.scene_address:
                    empty = self._range_farm_empty_since = (snapshot.scene_address, now)
                self._range_farm_idle_return = (
                    not (self._farm_recovery or self._farm_meditation_context)
                    and (bool(self._range_farm_return) or (wander_engagement and contested)
                         or now - empty[1] >= (0.4 if self._range_farm_wander else 1.0)))
            if not self._auto_farm_idle_logged:
                detail = ""
                if patrol and monsters:
                    _, nearest, nearest_distance = min(monsters, key=lambda item: item[2])
                    pos = nearest.get("position")
                    anchor_distance = (math.hypot(float(pos[0]) - anchor[0], float(pos[2]) - anchor[1])
                                       if anchor and pos and len(pos) >= 3 else None)
                    detail = f"，最近怪距角色 {nearest_distance:.1f}m"
                    if anchor_distance is not None:
                        detail += f"、距挂机点 {anchor_distance:.1f}m（范围 {leash:g}m）"
                    if blocked:
                        blocked_distance, blocked_name, blocked_reason = min(
                            blocked, key=lambda item: item[0])
                        detail += (f"，最近未选的「{blocked_name or '未命名'}」"
                                   f"{blocked_distance:.1f}m：{blocked_reason}")
                action = "继续巡图" if wander_engagement and self._range_farm_idle_return else "等待刷新…"
                self._log("挂机", f"没有可攻击的目标（场景存活 {alive_total} 个{detail}），{action}")
                self._combat_event("farm_no_candidate", patrol=patrol, anchor=anchor,
                                   leash=leash, alive_total=alive_total, detail=detail)
                self._auto_farm_idle_logged = True
            if dungeon is None:
                # 场景里没有攻击范围内目标：清掉游戏残留的远目标，避免站着挨打。
                self._farm_clear_target(pm, snapshot.scene_address, now)
                self._auto_farm_last_target = 0
                self._auto_farm_last_unit = 0
                self._auto_farm_hp = None
                self._farm_last_hit_holding = False
            return
        self._range_farm_empty_since = None
        if dungeon is None and patrol and self._range_farm_wander and combat_anchor is None:
            # 本簇有怪：游走空簇计数在本簇被访问时归零。
            self._range_farm_wander_seen = True
        if dungeon is None and patrol and self._range_farm_return:
            # 先验证追怪路径。成功下发后再接管返程，失败的候选不能打断回程。
            self._range_farm_next_move = 0.0
        # 攻击或追怪动作会打断打坐；下次无怪时允许再次尝试。
        self._farm_meditation_context = None
        self._auto_farm_idle_logged = False
        # 旧坐标只保连续追击，不能压住眼前确实可攻击的活怪。
        if any(item[2] <= range_value and not item[4].get('_lost_observation')
               and int(item[4].get('unit_id') or 0) not in skipped for item in candidates):
            candidates = [item for item in candidates if not item[4].get('_lost_observation')]
        pool = candidates
        candidates = [
            item
            for item in pool
            if int(item[4].get("unit_id") or 0) not in skipped
        ]
        if not candidates:
            # 附近只剩被跳过的目标时仍然继续打，避免空转。
            candidates = pool
        # 优先攻击「已经在攻击范围内」的怪，再按名称优先级和距离排序。
        # 否则远处的优先名怪会压住面前能打的怪，出现“站脸上不打”。
        candidates.sort(key=lambda item: (item[1], item[0], item[2]))
        last_hit_pick = None
        if last_hit_enabled:
            try:
                last_hit_pick = self._last_hit_pick(candidates, range_value, now)
            except Exception:  # noqa: BLE001 — 选尾刀目标失败就按普通选怪
                last_hit_pick = None
        chosen = last_hit_pick or candidates[0]
        stop_pursuit_for_attack = False
        retry = self._range_farm_retry if dungeon is None and patrol and allow_move else None
        if not retry and self._range_farm_retry and dungeon is None:
            self._range_farm_retry = None
            self._range_farm_retry_target = 0
        if retry:
            pending = next((item for item in pool
                            if int(item[4].get("unit_id") or 0) == retry["target_id"]), None)
            nearby_instead = (check_first_hurt and pending is not None and chosen is not pending
                              and (pending[1] != 0 or retry.get('attack_correction'))
                              and int(pending[4].get('unit_id') or 0) not in elite_unit_ids
                              and chosen[1] == 0 and not chosen[4].get('_lost_observation')
                              and int(chosen[4].get('unit_id') or 0) not in skipped)
            if nearby_instead:
                self._combat_event('farm_chase_yield_nearby', target_id=retry['target_id'],
                                   next_target_id=chosen[4].get('unit_id'), distance=pending[2],
                                   next_distance=chosen[2], attack_range=range_value)
                stop_pursuit_for_attack = self._range_farm_pursuit is not None
                self._clear_range_farm_pursuit()
                retry = None
            elif pending is not None:
                chosen = pending
            else:
                self._range_farm_retry = None
                self._range_farm_retry_target = 0
                retry = None
        if self._auto_farm_last_target and not retry and last_hit_pick is None:
            current = next(
                (
                    item for item in candidates
                    if int(item[4].get("unit_id") or 0) == self._auto_farm_last_target
                ),
                None,
            )
            if current and (
                (dungeon is None and current[1] == 0)
                or (current[0] == chosen[0] and current[1] == chosen[1]
                    and current[2] <= chosen[2] + 0.5)
            ):
                # 挂机锁定当前可攻击目标直到死亡或被无伤害检测跳过，
                # 不因另一只怪更近或名称优先级变化而中途切换。
                chosen = current
        _tier, _flag, distance, row, fields = chosen
        unit_address = int(str(fields.get("unit_address")), 0)
        unit_id = int(fields.get("unit_id") or 0)
        lost_observation = bool(fields.get('_lost_observation'))
        retry = self._range_farm_retry if dungeon is None and patrol and allow_move else None
        position = fields.get("position")
        rejoining_elite = (dungeon is None and patrol and unit_id in elite_unit_ids
                           and self._farm_elite_rejoining(unit_id, now))
        if rejoining_elite and position and len(position) >= 3:
            # 仅本次接回战斗使用小范围，原巡图目的地保持不变。
            anchor = ((float(player[0]) + float(position[0])) / 2.0,
                      (float(player[2]) + float(position[2])) / 2.0)
            leash = max(4.0, distance / 2.0 + 2.0)
        boundary_min_distance = 0.0
        if dungeon is None and patrol and anchor and position and len(position) >= 3:
            boundary_min_distance = max(0.0, math.hypot(float(position[0]) - anchor[0],
                                                         float(position[2]) - anchor[1]) - leash)
        engagement_range = ready_range(unit_id, position)
        needs_approach = distance > engagement_range
        attack_without_approach = (dungeon is None and patrol and distance <= range_value
                                   and self._range_farm_retry_blocked.get(unit_id, 0.0) > now)
        if retry and retry['target_id'] == unit_id and (
                attack_without_approach
                or (wander_engagement and not needs_approach and retry.get('initial_approach')
                    and unit_id not in skipped)):
            # 巡图到达接战距离就出手，不等规划路线的终点。未命中仍可纠正站位。
            self._range_farm_retry = retry = None
            self._range_farm_retry_target = 0
        if retry and boundary_min_distance:
            retry["stop_distance"] = max(retry["stop_distance"],
                                         min(range_value, boundary_min_distance + 0.25))
        if (retry and retry["target_id"] == unit_id
                and distance <= min(engagement_range, retry["stop_distance"] + 0.5)):
            self._auto_farm_skip.pop(unit_id, None)
            skipped.discard(unit_id)
            self._range_farm_retry = None
            self._range_farm_retry_target = 0
            retry = None
        if lost_observation and not needs_approach:
            # 旧坐标只用来维持追击；目标还没重新出现在真实快照里时等待它
            # 回显，不能对着地址已失效的旧单位反复下发攻击。
            self._range_farm_idle_return = False
            return
        # 规划终点再留出少量误差，实际进接战距离时提前出手。
        approach_stop = min(range_value, max(1.5, range_value - (1.0 if wander_engagement else 2.0)))
        if (dungeon is not None and dungeon.boss_fight
                and int(fields.get("config_id") or 0) in dungeon.bosses):
            # 只接近到射程内约一米；出圈后刚差一点距离时不往 Boss 脚下跑。
            approach_stop = max(0.0, min(range_value - 1.0, distance - 1.2))
        if engagement_range < range_value:
            # 刚在接战线外时也给 A* 至少 1.2m 的有效目标，避免只返回脚下网格。
            approach_stop = max(0.0, min(approach_stop, engagement_range - FARM_PATROL_OPEN_PATH_MARGIN,
                                         distance - 1.2))
        if (dungeon is None and patrol and allow_move and retry is None
                and unit_id not in skipped and needs_approach):
            stop_distance = approach_stop
            if not wander_engagement and self._range_farm_learned_range is not None:
                stop_distance = min(stop_distance, self._range_farm_learned_range)
            if boundary_min_distance:
                stop_distance = max(stop_distance, min(range_value, boundary_min_distance + 0.25))
            retry = {"target_id": unit_id, "stop_distance": stop_distance,
                     "last_position": player, "progress_at": now, "waypoint": None, "attempts": 0,
                     "initial_approach": True}
            self._range_farm_retry = retry
            self._range_farm_retry_target = unit_id
        # 远程目标已经在身边时直接攻击；只在仍有明显距离时才启动
        # “未掉血后连续接近”，避免 5~6m 也反复 A*。
        retry_floor = max(3.0, min(6.0, float(range_value) - 3.0))
        mounted_step = self._farm_mounted_opening_followup(
            pm, snapshot.scene_address, hero, unit_id, now, allow_dismount=allow_move) if (
                wander_engagement and not lost_observation and distance <= range_value) else None
        if mounted_step == 'wait':
            return
        mounted_followup = mounted_step == 'attack'
        # 徒步首击可能只选中、没起手。先在原地补一次；超过原补位窗口仍按原逻辑靠近。
        opening = self._farm_foot_opening
        retry_opening = bool(
            wander_engagement and opening and opening[:2] == (snapshot.scene_address, unit_id)
            and unit_id not in elite_unit_ids and distance <= engagement_range
            and 0 <= now - opening[2] < (FARM_IDLE_APPROACH_GRACE + 0.3 if distance > retry_floor
                                         else FARM_ATTACK_INTERVAL)
            and self._auto_farm_hp_at <= opening[2])
        idle = (not mounted_followup and dungeon is None and patrol and allow_move
                and not lost_observation and (distance > retry_floor or retry_opening)
                and unit_id == self._auto_farm_last_target
                and self._farm_attack_idle_without_damage(pm, snapshot.scene_address, hero, unit_id, now,
                                                          ordinary=check_first_hurt and unit_id not in elite_unit_ids,
                                                          opening=retry_opening))
        idle_followup = idle and retry_opening
        if idle and not idle_followup:
            # 出手后持续空闲且未掉血，先纠正站位；正常攻击动作仍沿用原节奏。
            self._auto_farm_skip[unit_id] = now + FARM_SKIP_SECONDS
            skipped.add(unit_id)
            self._combat_event('farm_attack_idle_correction', target_id=unit_id, distance=distance,
                               waited=round(now - self._auto_farm_attack_at, 2))
            if check_first_hurt and unit_id not in elite_unit_ids:
                self._farm_release_attack_target(bridge, snapshot.scene_address, unit_id)
            else:
                self._auto_farm_last_target = 0
                self._auto_farm_last_unit = 0
                self._auto_farm_hp = None

        initial_wander_approach = wander_engagement and retry is not None and retry.get('initial_approach')
        retry_closer = (dungeon is None and patrol and allow_move and distance > retry_floor
                        and ((retry is not None and not initial_wander_approach) or unit_id in skipped)
                        and distance > float((retry or {}).get("stop_distance", 3.0)) + 0.4)
        if attack_without_approach:
            retry_closer = False
        else:
            self._range_farm_retry_blocked.pop(unit_id, None)
        if retry_closer and retry is None:
            self._range_farm_learned_range = min(self._range_farm_learned_range or 6.0, 6.0)
            retry = {"target_id": unit_id, "stop_distance": max(2.5, min(6.0, distance - 2.0)),
                     "last_position": player, "progress_at": now, "waypoint": None, "attempts": 0}
            if boundary_min_distance:
                retry["stop_distance"] = max(retry["stop_distance"],
                                             min(range_value, boundary_min_distance + 0.25))
            if wander_engagement and check_first_hurt and unit_id not in elite_unit_ids and distance <= range_value:
                retry['attack_correction'] = (now, now, distance)
            self._range_farm_retry = retry
            self._range_farm_retry_target = unit_id
            self._log("范围挂机", f"{row['name']} 持续未掉血，接近后再攻击（{distance:.1f}m）")
        if (self._range_farm_move
                and self._range_farm_move.get("target_id") == unit_id
                and not needs_approach and not retry_closer):
            # 已到本次接战距离，结束追近状态，避免旧路点把角色再次拉走。
            self._range_farm_move = None
        dodge = getattr(dungeon, "dodge", None) if dungeon is not None else self._farm_dodge
        if (dodge is not None and (needs_approach or retry_closer)
                and dodge.pursuit_crosses_warning(player, fields.get("position"))):
            # 安全位置可继续远程攻击；需追进仍存在的技能范围时先等预警结束。
            return
        if patrol and allow_move and (needs_approach or retry_closer):
            # 超出本次接战距离时，用公用 A* 走过去。
            # 已经在本次追近的停止距离内时直接攻击，不能因为此前没有掉血
            # 又把角色从怪旁边重新拉走。
            if retry_closer and retry is not None and distance <= retry["stop_distance"] + 0.4:
                retry_closer = False
            if check_first_hurt and unit_id not in elite_unit_ids:
                if self._auto_farm_last_target:
                    self._farm_release_attack_target(bridge, snapshot.scene_address, self._auto_farm_last_target)
                elif not self._range_farm_move or self._range_farm_move.get('target_id') != unit_id:
                    self._farm_clear_target(pm, snapshot.scene_address, now)
            # 追怪仍按攻击距离判定（贴着怪不骑马），但缓存路点会提前 return，
            # 这里先按 1s 节流确认，保证长距离追击途中能正常上马。
            if dungeon is None and not rejoining_elite and not lost_observation:
                if self._farm_mount_tick(snapshot.scene_address, hero,
                                         ('target', snapshot.scene_address, unit_id),
                                         distance, leash, now):
                    # 上马读条中：本 tick 不追不攻击，避免走动打断上马。
                    return
            move_state = self._range_farm_move
            if not lost_observation and pursuit == (unit_id, snapshot.scene_address):
                self._remember_range_farm_target(snapshot.scene_address, unit_id,
                                                 fields, row['name'], unit_id in elite_unit_ids, now)
            # 高速路段没进展时尽早重新规划；正在行进则保留原路点。
            pursuit_speed = (move_state or {}).get('speed')
            stall_seconds = 1.0 if wander_engagement and (pursuit_speed or 0.0) >= 5.0 else 2.0
            reached = False
            if move_state and move_state.get("target_id") == unit_id \
                    and move_state.get("scene") == snapshot.scene_address:
                target_xz = fields.get("position")
                old_target = move_state.get("target_xz")
                target_shift = (math.hypot(float(target_xz[0]) - old_target[0],
                                           float(target_xz[2]) - old_target[1])
                                if target_xz and old_target else 0.0)
                waypoint = move_state.get("waypoint")
                current = (float(player[0]), float(player[2]))
                route_speed = self._farm_observe_route_speed(move_state, current, now)
                physical_arrival = arrival = self._farm_route_arrival_distance(move_state, player=player)
                if target_shift <= 0.5:
                    arrival = self._farm_route_handoff_distance(move_state, player, arrival, measured_speed=route_speed)
                terminal_approach = ((dungeon is not None or (wander_engagement and retry is not None))
                                     and not move_state.get('remaining_waypoints')
                                     and not move_state.get('unstick') and not move_state.get('escape'))
                if terminal_approach:
                    # 最后一段没有可接的路点，别用提前量打断正在走的角色。
                    arrival = min(arrival, 0.2 if needs_approach and engagement_range < range_value else 0.5)
                waypoint_gap = math.dist(current, waypoint) if waypoint is not None else 0.0
                reached = waypoint_gap <= arrival
                moved_since = math.hypot(
                    float(player[0]) - float(move_state["last_position"][0]),
                    float(player[2]) - float(move_state["last_position"][1]),
                )
                if moved_since >= 0.3:
                    move_state["last_position"] = (float(player[0]), float(player[2]))
                    move_state["progress_at"] = now
                    self._range_farm_unstick.pop(unit_id, None)
                    if retry is not None:
                        retry["last_position"] = player
                        retry["progress_at"] = now
                        retry["attempts"] = 0
                        retry.pop("escape", None)
                stalled_for = now - float(move_state['progress_at'])
                if (terminal_approach and not reached and waypoint_gap <= FARM_PURSUIT_TERMINAL_NEAR
                        and distance <= range_value + (1.0 if dungeon is not None else 0.0)
                        and target_shift <= 0.5 and route_speed < 0.5
                        and stalled_for >= FARM_PURSUIT_TERMINAL_STALL):
                    # 客户端在终点前停住时，从真实落脚点续规划；无需等常规的 1~2 秒卡路超时。
                    reached = True
                    self._combat_event('farm_pursuit_terminal_stall', target_id=unit_id, distance=distance,
                                       ready_range=engagement_range, waypoint_gap=round(waypoint_gap, 2),
                                       stalled=round(stalled_for, 2))
                if not reached and target_shift <= 2.0 and stalled_for < stall_seconds:
                    # 已走起来才尝试加速；已经快到射程的怪直接接战。
                    if (dungeon is None and not lost_observation and not rejoining_elite
                            and target_shift <= 0.5 and moved_since >= 0.3):
                        self._farm_sprint_on_route(snapshot.scene_address, hero, now, move_state, current,
                                                   travelled_speed=route_speed, remaining=distance - engagement_range,
                                                   purpose='pursuit')
                    return
                if reached and target_shift <= 0.5 and move_state.get('remaining_waypoints'):
                    from tools.live_pathing import resolve_move_manager
                    next_waypoint, next_corner = self._farm_take_route_waypoint(
                        move_state, player, avoid_map_id=self._map_id if dungeon is None else None)
                    if (next_waypoint is None and move_state.get('remaining_waypoints')
                            and waypoint_gap > physical_arrival and stalled_for < stall_seconds):
                        return
                    if next_waypoint is not None:
                        try:
                            manager = resolve_move_manager(pm, bridge, snapshot.scene_address)
                            response = self._farm_action(bridge.hero_start_move_by_point, manager_address=manager,
                                                         target=next_waypoint, timeout=8.0)
                            from tools.live_pathing import move_command_accepted
                            if not move_command_accepted(response):
                                raise RuntimeError('移动回执 active=0')
                            self._combat_event('farm_path_segment', purpose='pursuit', source='cached',
                                               target_id=unit_id, target=next_waypoint,
                                               measured_speed=round(route_speed, 2), arrival=arrival,
                                               distance=math.hypot(player[0] - next_waypoint[0], player[2] - next_waypoint[2]))
                            move_state.update(waypoint=(next_waypoint[0], next_waypoint[2]),
                                              last_position=(float(player[0]), float(player[2])), progress_at=now,
                                              waypoint_is_corner=next_corner)
                            if retry is not None:
                                retry.update(waypoint=(next_waypoint[0], next_waypoint[2]),
                                             last_position=player, progress_at=now, attempts=0)
                            return
                        except _FarmDodgePriority:
                            raise
                        except Exception as exc:
                            self._log('范围挂机', f'预规划路点发送失败，将重新寻路：{exc}', level=logging.WARNING)
                if reached or target_shift > 2.0:
                    self._range_farm_move = None
                    self._range_farm_unstick.pop(unit_id, None)
                    self._range_farm_next_move = min(self._range_farm_next_move, now)
                    if target_shift > 2.0 and retry is not None:
                        # 目标已换位置，不应被旧路点的进度等待拦住。
                        retry.update(waypoint=None, attempts=0, last_position=player, progress_at=now)
                        retry.pop("escape", None)
            if retry:
                moved = math.hypot(player[0] - retry["last_position"][0], player[2] - retry["last_position"][2])
                if moved >= 0.3:
                    retry["last_position"] = player
                    retry["progress_at"] = now
                    retry["attempts"] = 0
                    retry.pop("escape", None)
                waypoint = retry["waypoint"]
                reached_waypoint = waypoint is not None and math.hypot(
                    player[0] - waypoint[0], player[2] - waypoint[1]) <= self._farm_waypoint_arrival_distance()
                if reached_waypoint:
                    retry["attempts"] = 0
                waiting_for_progress = (not retry.get('move_rejected')
                                        and now - retry['progress_at'] < stall_seconds)
                if (retry['attempts'] or waypoint is not None) and not reached_waypoint and waiting_for_progress:
                    return
                if retry['attempts'] >= 4 and not waiting_for_progress:
                    self._range_farm_retry = None
                    self._range_farm_retry_target = 0
                    self._range_farm_move = None
                    self._range_farm_retry_blocked[unit_id] = now + FARM_SKIP_SECONDS
                    self._log("范围挂机", f"PID {self.pid} 接近 {row['name']} 遇到阻碍，暂时停止追击；"
                              f"角色=({player[0]:.1f},{player[2]:.1f})，路点={waypoint}，"
                              f"目标={fields.get('position')}，尝试={retry['attempts']}")
                    return
            if now >= self._range_farm_next_move:
                if self._range_farm_unstick.get(unit_id, 0) >= 2:
                    self._range_farm_move = None
                    self._range_farm_unstick.pop(unit_id, None)
                    self._range_farm_retry_blocked[unit_id] = now + FARM_SKIP_SECONDS
                    self._log("范围挂机", f"PID {self.pid} {row['name']} 两次脱困没有实际位移，暂时跳过该目标")
                    return
                position = fields.get("position")
                if position and len(position) >= 3:
                    # 追击上马已由块首的 _farm_mount_tick 统一节流确认。
                    with self._state_lock:
                        self._range_farm_next_move = now + 0.3
                    try:
                        from tools.live_pathing import step_move_toward
                        if retry:
                            retry["attempts"] += 1
                            retry["progress_at"] = now
                        move_target = (float(position[0]), float(position[2]))
                        move_stop = (min(range_value, retry["stop_distance"]) if retry_closer
                                     else approach_stop)
                        if dungeon is None and anchor:
                            anchor_distance = math.dist(move_target, anchor)
                            if anchor_distance > leash:
                                # 目标在活动圈外时，朝圈内可攻击的位置走，不能向怪本身寻路。
                                # 尽可能留出边界余量；极限距离时允许到达边界。
                                aim_radius = min(leash, max(leash - 0.25,
                                                          anchor_distance - engagement_range + 0.05))
                                scale = aim_radius / anchor_distance
                                move_target = (anchor[0] + (move_target[0] - anchor[0]) * scale,
                                               anchor[1] + (move_target[1] - anchor[1]) * scale)
                                move_stop = 0.0
                        # 连续两次下发都没走出 0.3m（attempts 只在真正位移时清零）：
                        # 多半顶在墙/树/栏杆上，先朝 A* 校验过的脱困点挪出碰撞体，
                        # 下一轮再重新规划回目标，避免一直顶着同一个碰撞体。
                        escape_to = None
                        if retry and retry["attempts"] >= 2:
                            current_xz = (float(player[0]), float(player[2]))
                            escape = retry.get("escape")
                            if escape is None:
                                try:
                                    from tools.live_pathing import pick_escape_point
                                    try:
                                        facing = float(pm.read_float(hero + 100))
                                    except Exception:  # noqa: BLE001 — 朝向读不到就按目标方向采样
                                        facing = None
                                    escape = pick_escape_point(
                                        pm, bridge, snapshot.scene_address, hero,
                                        current_xz, move_target, retry["attempts"],
                                        facing=facing)
                                except Exception:  # noqa: BLE001 — 脱困探测失败就正常走
                                    escape = None
                                if (escape is not None and dungeon is None and anchor
                                        and math.hypot(escape[0] - anchor[0],
                                                       escape[1] - anchor[1]) > leash - 0.25):
                                    escape = None
                                retry["escape"] = escape
                            escape_to = escape
                        detour_side = 0
                        if retry and escape_to is None and retry["attempts"] >= 3:
                            detour_side = 1 if retry["attempts"] == 3 else -1
                        move_result = self._farm_action(
                            step_move_toward,
                            pm,
                            bridge,
                            snapshot.scene_address,
                            hero,
                            player,
                            move_target,
                            waypoint_min=1.5 if retry and retry["attempts"] > 1 else 0.75,
                            preserve_turns=True,
                            continuous=True, cache_turns=True,
                            reached_waypoint=(move_state.get('waypoint') if move_state
                                and move_state.get('target_id') == unit_id
                                and reached else None),
                            unstick=4.0 if dungeon is None else 0.0,
                            detour_side=detour_side,
                            escape_to=escape_to,
                            stop_distance=move_stop, dungeon_route=dungeon is not None,
                            wall_clearance_map=self._map_id,
                            avoid_map_id=self._map_id,
                            # 追击路点同样向道路中心偏移，别贴着墙/桥栏挤。
                            center_waypoint=True,
                            move_speed=(float(self._speed) if self._speed is not None else None),
                            **({"bounds_center": anchor, "bounds_radius": leash} if dungeon is None and anchor else {}),
                        )
                        if not move_result.get("moved") and move_result.get("reason") in (
                                "outside-bounds", "no-path", "invalid-path"):
                            if retry and retry["attempts"] >= 3 and retry["attempts"] < 4:
                                retry["waypoint"] = None
                                return
                            self._range_farm_retry = None
                            self._range_farm_retry_target = 0
                            self._range_farm_move = None
                            self._range_farm_retry_blocked[unit_id] = now + FARM_SKIP_SECONDS
                            reason = "路径超出挂机范围" if move_result["reason"] == "outside-bounds" else "没有有效路径"
                            self._log("范围挂机", f"PID {self.pid} {row['name']} {reason}，暂时放弃追击；"
                                      f"角色=({player[0]:.1f},{player[2]:.1f})，目标={position}，"
                                      f"挂机点={anchor}，半径={leash:g}")
                            self._combat_event("farm_pursuit_abandoned", target_id=unit_id,
                                               reason=move_result["reason"], anchor=anchor, leash=leash,
                                               distance=distance, attack_range=range_value,
                                               can_attack_in_place=distance <= range_value and not lost_observation)
                            return
                        if move_result.get('reason') == 'move-inactive':
                            self._combat_event('farm_pursuit_move_rejected', target_id=unit_id,
                                               distance=distance, waypoint=move_result.get('waypoint'),
                                               speed=self._speed)
                            if retry is not None:
                                # 未起步就按下次允许发令的时间重试，不等路点进度。
                                retry.update(waypoint=None, move_rejected=True)
                        if move_result.get("moved"):
                            self._range_farm_return = None
                            self._range_farm_idle_return = False
                            if move_result.get("unstick"):
                                self._range_farm_unstick[unit_id] = \
                                    self._range_farm_unstick.get(unit_id, 0) + 1
                            else:
                                self._range_farm_unstick.pop(unit_id, None)
                            self._combat_event('farm_path_segment', purpose='pursuit',
                                               source=('unstick' if move_result.get('unstick')
                                                       else 'direct' if move_result.get('direct') else 'planned'),
                                               target_id=unit_id, target=move_result.get('waypoint'),
                                               remaining=move_result.get('remaining_waypoints', ()), speed=self._speed,
                                               target_distance=distance, ready_range=engagement_range, plan_stop=move_stop)
                            self._note_farm_path_unstick(move_result, now)
                            self._range_farm_pursuit = (unit_id, snapshot.scene_address)
                            if not lost_observation:
                                self._remember_range_farm_target(snapshot.scene_address, unit_id,
                                                                 fields, row['name'], unit_id in elite_unit_ids, now)
                            waypoint = move_result.get("waypoint")
                            if waypoint is not None:
                                self._range_farm_move = {
                                    "target_id": unit_id,
                                    "scene": snapshot.scene_address,
                                    "target_xz": (float(position[0]), float(position[2])),
                                    "waypoint": (float(waypoint[0]), float(waypoint[2])),
                                    "remaining_waypoints": list(move_result.get("remaining_waypoints") or ()),
                                    "remaining_corners": list(move_result.get("remaining_corners") or ()),
                                    "waypoint_is_corner": bool(move_result.get("waypoint_is_corner")),
                                    "unstick": bool(move_result.get("unstick")),
                                    "escape": bool(escape_to or detour_side),
                                    "last_position": (float(player[0]), float(player[2])),
                                    "progress_at": now,
                                    "speed": self._speed,
                                }
                        if retry is not None and move_result.get('moved'):
                            retry.pop('move_rejected', None)
                            retry['last_position'] = player
                            waypoint = move_result.get('waypoint')
                            retry['waypoint'] = ((float(waypoint[0]), float(waypoint[2]))
                                                 if waypoint is not None else None)
                            if retry_closer:
                                self._combat_event('farm_retry_closer', target_id=unit_id,
                                                   distance=distance, attack_range=range_value)
                        if now - self._range_farm_approach_at >= 5.0:
                            self._range_farm_approach_at = now
                            route_label = "场内直走" if move_result.get("direct") else "A* 寻路"
                            self._log(
                                "副本" if dungeon is not None else "范围挂机",
                                f"接近 {row['name']}（{distance:.1f}m），{route_label}；保持当前路点，等待实际位移",
                            )
                    except Exception as exc:  # noqa: BLE001
                        if "目标已死亡" in str(exc):
                            # 接近途中目标死亡：加入短时跳过，下一轮换目标。
                            self._auto_farm_skip[unit_id] = now + 2.0
                            return
                        if now - self._auto_farm_move_error_at >= 5.0:
                            self._auto_farm_move_error_at = now
                            self._log("范围挂机", f"接近目标寻路失败：{exc}", level=logging.WARNING)
            return
        if dungeon is not None and patrol and self._range_farm_pursuit:
            # 追远怪时身边刷出近怪，或已经走进射程：撤掉旧追击，别边打边跑过头。
            stop_pursuit_for_attack = self._range_farm_pursuit[1] == snapshot.scene_address
            self._clear_range_farm_pursuit()
            self._range_farm_next_move = 0.0
        if dungeon is None or stop_pursuit_for_attack:
            if patrol and (self._range_farm_return or stop_pursuit_for_attack):
                from tools.live_pathing import resolve_move_manager
                try:
                    manager = resolve_move_manager(pm, bridge, snapshot.scene_address)
                    self._farm_action(bridge.hero_start_move_by_point, manager_address=manager,
                                      target=player, timeout=8.0)
                except _FarmDodgePriority:
                    raise
                except Exception as exc:  # noqa: BLE001 — 停路失败仍尝试直接攻击眼前的目标。
                    if now - self._auto_farm_move_error_at >= 5.0:
                        self._auto_farm_move_error_at = now
                        self._log("范围挂机", f"遇怪停路未确认：{exc}", level=logging.WARNING)
                self._range_farm_return = None
            self._range_farm_idle_return = False
            self._range_farm_pursuit = None
        if (last_hit_enabled
                and self._farm_try_last_hit(
                    pm, bridge, snapshot, hero, fields, unit_id, unit_address, now
                )):
            return None
        if dungeon is None and distance > range_value:
            # tick 内目标走出攻击距离：不要继续选中/强制攻击，避免游戏
            # 提示“距离目标过远”后角色站着不动。
            if self._auto_farm_last_target == unit_id:
                self._auto_farm_last_target = 0
                self._auto_farm_last_unit = 0
                self._auto_farm_hp = None
            self._farm_clear_target(pm, snapshot.scene_address, now)
            return None
        if dungeon is None and not wander_engagement:
            mount = self._farm_mount_controller()
            if mount is not None and mount.ensure_dismounted(
                    snapshot.scene_address, hero, now):
                # 攻击范围内不骑马：等游戏确认下马后再出手。
                return None
        if (
            not (mounted_followup or idle_followup) and unit_id == self._auto_farm_last_target
            and now - self._auto_farm_attack_at < FARM_ATTACK_INTERVAL
        ):
            # 同一目标按攻击间隔出手，避免每次 tick 重新选中把攻击动作打断。
            return
        if (not (mounted_followup or idle_followup) and check_first_hurt and patrol and allow_move
                and unit_id not in elite_unit_ids and distance > retry_floor and not lost_observation
                and unit_id == self._auto_farm_last_target and self._farm_attack_idle_observation is not None
                and self._farm_attack_idle_observation[0] == unit_id):
            # 等第二次动作读数；此时重新出手会重置空闲窗口，反而反复锁怪。
            return None
        first_hurt_note = ""
        first_hurt_read: dict[str, Any] | None = None
        target_value: TargetValue | None = None
        mounted_opening = False
        keep_current = False

        def dispatch_attack() -> Any:
            nonlocal first_hurt_note, first_hurt_read, target_value, mounted_opening, keep_current
            if check_first_hurt and unit_id not in elite_unit_ids:
                # 在拿到躲避动作锁之后再读。选怪或下马等待期间，游戏可能
                # 刚将首伤归属消息应用到这只怪的组件。
                owner = self._read_farm_first_hurt_owner(pm, fields, snapshot.scene_address)
                foreign = self._farm_foreign_first_hurt(role, row, unit_id, owner, time.monotonic())
                first_hurt_note = "未读到" if owner is None else (owner or "字段为空，未见首刀名字")
                first_hurt_read = self._farm_first_hurt_observation(owner)
                if foreign:
                    return None
                if idle_followup:
                    # 拿锁期间可能已经命中；即使刚才动作空闲也不能打断正常连击。
                    self._farm_foot_opening = None
                    hp = read_unit_health(pm, unit_address)
                    if not hp or hp[0] != self._auto_farm_hp or hp[0] != hp[1]:
                        keep_current = True
                        return None
                checked_at = time.monotonic()
                target_value = self._farm_target_value(pm, snapshot.scene_address, fields,
                                                       role, owner, distance, range_value, checked_at)
                if target_value.reason:
                    self._note_farm_target_value(row, unit_id, target_value, distance, checked_at)
                    return None
            mount = self._farm_mount
            if (wander_engagement and check_first_hurt and unit_id not in elite_unit_ids
                    and unit_id != self._auto_farm_last_target and mount is not None):
                try:
                    mounted_opening = mount.is_mounted(snapshot.scene_address, hero) is True
                except Exception:  # noqa: BLE001 — 状态读不到也正常出手。
                    pass
            return _select_and_attack(
                pm, bridge, snapshot.scene_address, hero, unit_address,
                distance=distance, range_value=range_value, range_label=range_label,
                force_attack=False,
            )

        try:
            result = dispatch_attack() if dungeon is not None else self._farm_action(dispatch_attack)
            if result is None:
                if not keep_current:
                    self._farm_release_attack_target(bridge, snapshot.scene_address, unit_id)
                return None
        except _FarmDodgePriority:
            raise
        except Exception as exc:  # noqa: BLE001 — 单次选中/攻击失败不能拖住整个挂机循环。
            if "目标已死亡" in str(exc):
                # 快照读取后目标在选中前死亡是正常竞态：本轮换目标重选，
                # 不能冒泡成副本暂停 3 秒。
                self._auto_farm_skip[unit_id] = now + 2.0
                # 保留上个目标身份，下一轮用最新快照判断是否进入低血回血。
                return None
            if now - self._auto_farm_move_error_at >= 5.0:
                self._auto_farm_move_error_at = now
                self._log(
                    "挂机",
                    f"选中/攻击失败（{type(exc).__name__}）：{exc}",
                    level=logging.WARNING,
                )
            return None
        if (target_value is not None and
                (result.get('target_ok') is False or result.get('attacked') is False)):
            self._farm_target_values.reject_attack(snapshot.scene_address, unit_id, time.monotonic(),
                                                   quick_retry=wander_engagement and distance <= engagement_range)
            self._combat_event('farm_attack_unconfirmed', target_id=unit_id, target_name=str(row['name']),
                               distance=distance, attack_range=range_value, result=result)
            self._farm_release_attack_target(bridge, snapshot.scene_address, unit_id)
            return None
        self._farm_attack_idle_observation = None
        self._farm_foot_opening = (
            (snapshot.scene_address, unit_id, time.monotonic())
            if wander_engagement and not mounted_opening and target_value and target_value.state == 'fresh'
            and unit_id != self._auto_farm_last_target else None)
        self._farm_mounted_opening = ({'scene': snapshot.scene_address, 'hero': hero,
                                       'target': unit_id, 'sent_at': time.monotonic()}
                                      if mounted_opening else None)
        self._auto_farm_counter += 1
        self._auto_farm_attack_at = now
        self._last_hit_mark_attack(unit_id, now)
        if target_value is not None and self._farm_target_values.scene == snapshot.scene_address:
            # 后续血量可能受本次出手影响，不能与接战前的观测拼成外部掉血。
            self._farm_target_values.observations.pop(unit_id, None)
        command_cost = float((result.get("timing") or {}).get("command") or 0.0)
        if command_cost >= 0.4 and now - self._auto_farm_move_error_at >= 5.0:
            self._auto_farm_move_error_at = now
            self._log("性能", f"选中/攻击客户端耗时 {command_cost:.2f}s")
        self._combat_event("attack", target_id=unit_id, target_name=str(row["name"]),
                           target_position=fields.get("position"), distance=distance,
                           attack_range=range_value, ready_range=engagement_range,
                           mounted_opening=mounted_opening, dismount_followup=mounted_followup,
                           idle_followup=idle_followup,
                           result=result, first_hurt=first_hurt_read, target_value=target_value.state if target_value else None,
                           pre_attack_health=target_value.health if target_value else None)
        if unit_id != self._auto_farm_last_target:
            self._auto_farm_last_target = unit_id
            self._auto_farm_last_unit = unit_address
            self._auto_farm_last_name = str(row["name"])
            health = (target_value.health if target_value and target_value.health is not None
                      else read_unit_health(pm, unit_address))
            self._auto_farm_hp = health[0] if health else None
            self._auto_farm_hp_at = now
            target_note = "" if result.get("target_ok") else "，TargetUnit 回读失败"
            health_note = (
                f"，生命 {health[0]}/{health[1]}" if health else "，生命读取失败"
            )
            self._log(
                "挂机",
                f"{row['name']} 距离 {distance:.1f}m"
                f"（范围 {range_value:.1f}m {range_label}）{health_note}{target_note}"
                + (f"，首伤归属：{first_hurt_note}（ID {unit_id}）" if first_hurt_note else ""),
            )
        elif self._auto_farm_counter % 10 == 0:
            target_note = "" if result.get("target_ok") else "，TargetUnit 回读失败"
            self._log(
                "挂机",
                f"{row['name']} 距离 {distance:.1f}m"
                f"（范围 {range_value:.1f}m {range_label}）{target_note}",
            )
        return result

    def _tick_guaji_place(
        self, pm: Any, bridge: Any, snapshot: Any, now: float
    ) -> None:
        """挂机怪消失后，按配置延迟自动使用下一张心镜道具。

        判定顺序：存活挂机怪 → 连续 3 个 tick 确认消失 → 等待延迟 →
        读背包挑一张（保留 N 张）→ 调 bridge 使用道具。
        刚用过道具的 12 秒内不会重复使用，等待召唤怪出现。
        ``复用正在打的怪``开启时，场上任意存活挂机怪都算；关闭时只认本次
        自动放道具召唤出来的那一只（掉线重开不会继承旧怪）。
        """
        with self._state_lock:
            if not self._guaji_place:
                return
            delay = self._guaji_place_delay
            keep = self._guaji_place_keep
            reuse = self._guaji_reuse
        from tools import guaji_items

        all_active = guaji_items.guaji_entities(snapshot.entities)
        active_ids = {int(row.get("unit_id") or 0) for row in all_active}
        # 使用道具后的 45 秒内，把新出现的挂机怪记成"自己的"，供关闭复用时使用。
        if self._guaji_bind_until and now <= self._guaji_bind_until:
            for row in all_active:
                unit_id = int(row.get("unit_id") or 0)
                if not unit_id or unit_id in self._guaji_known_ids:
                    continue
                if unit_id not in self._guaji_own_ids:
                    self._guaji_own_ids.add(unit_id)
                    self._guaji_bind_expected = False
                    # 新怪刚出现：留出抢首击窗口。
                    self._guaji_claim_until = max(self._guaji_claim_until, now + 10.0)
                    self._log("挂机", f"已识别自己的挂机怪（unit={unit_id}）")
        elif self._guaji_bind_expected and now > self._guaji_bind_until:
            # 用了道具却没等到新怪：校验背包数量，区分"没生效"和"生效但没刷出怪"。
            self._guaji_bind_expected = False
            self._guaji_place_retry_at = now + 180.0
            after = guaji_items.bag_item_counts(pm, int(snapshot.scene_address or 0))
            after_count = int(after.get(self._guaji_last_item, 0))
            before = int(self._guaji_counts_before)
            if after_count < before:
                message = (
                    f"心镜已消耗但未出现挂机怪（剩余 {after_count} 张），延后 3 分钟"
                )
            else:
                message = (
                    f"使用心镜未生效（背包仍有 {after_count} 张，可能 CD 未到或不在五道州），"
                    "延后 3 分钟"
                )
            self._log("挂机", message)
            self._emit("notice", message)
        self._guaji_own_ids &= active_ids
        active = guaji_items.filter_active(
            all_active, own_ids=self._guaji_own_ids, reuse_existing=reuse
        )
        if active:
            with self._state_lock:
                self._guaji_place_missing_at = 0.0
                self._guaji_place_missing_ticks = 0
                first_seen = not self._guaji_place_visible
                self._guaji_place_visible = True
            if first_seen or now - self._guaji_place_log_at >= 60.0:
                self._guaji_place_log_at = now
                seconds = guaji_items.read_guaji_remain_seconds(
                    pm, int(str(active[0].get("unit_address")), 0)
                )
                prefix = "检测到挂机怪" if first_seen else "自动放道具待命：挂机怪"
                name = active[0].get("unit_name") or active[0].get("config_name")
                self._log(
                    "挂机",
                    f"{prefix}「{name}」"
                    f"（{len(active)} 个）剩余 {guaji_items.format_seconds(seconds)}，"
                    "等它结束后再放下一张",
                )
                if first_seen:
                    self._emit(
                        "notice",
                        f"挂机怪已出现：{name}，剩余 {guaji_items.format_seconds(seconds)}",
                    )
                else:
                    self._emit(
                        "notice",
                        f"自动放道具待命：{name} 剩余 {guaji_items.format_seconds(seconds)}",
                    )
            return
        if self._guaji_place_visible:
            with self._state_lock:
                self._guaji_place_visible = False
            message = f"挂机怪已消失，{delay:g} 秒后自动使用下一张心镜"
            self._log("挂机", f"挂机怪已消失，开始确认（{delay:g} 秒后放下一张）")
            self._emit("notice", message)
        if self._guaji_place_retry_at and now < self._guaji_place_retry_at:
            return
        if self._guaji_place_missing_at <= 0.0:
            with self._state_lock:
                self._guaji_place_missing_at = now
                self._guaji_place_missing_ticks = 1
            return
        self._guaji_place_missing_ticks += 1
        if (
            self._guaji_place_missing_ticks < 3
            or now - self._guaji_place_missing_at < 2.0
        ):
            # 客户端重载/切图会让单位容器短暂读空，连续确认后才算真的消失。
            return
        left = delay - (now - self._guaji_place_missing_at)
        if left > 0:
            if now - self._guaji_place_log_at >= 15.0:
                self._guaji_place_log_at = now
                message = f"挂机怪已消失，{left:.0f} 秒后自动使用下一张心镜"
                self._log("挂机", message)
                self._emit("notice", message)
            return
        scene = int(snapshot.scene_address or 0)
        counts = guaji_items.bag_item_counts(pm, scene)
        item = guaji_items.pick_item(counts, keep_count=keep)
        if item is None:
            with self._state_lock:
                self._guaji_place_missing_at = 0.0
                self._guaji_place_missing_ticks = 0
                self._guaji_place_retry_at = now + 60.0
            self._log(
                "挂机", f"背包没有可用的心镜（保留 {keep} 张），自动放道具暂停 60 秒"
            )
            return
        try:
            raw = bridge.item_use(
                scene_address=scene, config_id=item.config_id, timeout=4.0
            )
        except Exception as exc:  # noqa: BLE001
            with self._state_lock:
                self._guaji_place_retry_at = now + 30.0
            self._log("挂机", f"使用 {item.name} 失败：{exc}", level=logging.WARNING)
            return
        with self._state_lock:
            self._guaji_place_missing_at = 0.0
            self._guaji_place_missing_ticks = 0
            self._guaji_place_retry_at = now + 12.0
            # 记录使用前的怪，45 秒内新冒出来的那只才认作自己的。
            self._guaji_known_ids = set(active_ids)
            self._guaji_bind_until = now + 45.0
            self._guaji_bind_expected = True
            # 抢首击窗口：30 秒内优先锁定新召唤怪，避免被别人先打。
            self._guaji_claim_until = now + 30.0
            # 记录用的哪张/用前数量，45 秒后校验是否真的生效。
            self._guaji_last_item = item.config_id
            self._guaji_counts_before = int(counts.get(item.config_id, 0))
        self._log(
            "挂机",
            f"已使用 {item.name}（{item.duration_note}），等待挂机怪出现：{raw}",
        )
        self._emit("notice", f"已使用 {item.name}，等待挂机怪出现")

    def _farm_clear_target(self, pm: Any, scene: int, now: float, *, force: bool = False) -> None:
        """没有可攻击目标时清掉游戏里残留的远目标，避免顶着“距离目标过远”站着。"""
        if not force and now - self._farm_clear_target_at < 2.0:
            return
        self._farm_clear_target_at = now
        try:
            from tools.live_combat import find_select_component
            from tools.mail_object_reader import _read_ptr

            component = find_select_component(pm, int(scene or 0))
            if component and _read_ptr(pm, component + 88):
                pm.write(component + 88, b"\x00" * 8, reason="farm: clear far target")
        except Exception:  # noqa: BLE001 — 清理失败不影响下一轮选怪。
            pass

    def _farm_try_last_hit(
        self,
        pm: Any,
        bridge: Any,
        snapshot: Any,
        hero: int,
        fields: dict[str, Any],
        unit_id: int,
        unit_address: int,
        now: float,
    ) -> bool:
        """抢尾刀：进入停手区后，按“伤害落地时刻”预约最后一击。

        进入停手区仍按血量阈值（没有别人输出样本时也能用）；进了停手区之后用
        别人的输出速度预测它什么时候掉进“一击可杀”，让自己的伤害正好落在窗口里，
        而不是看到血量到了才出手 —— 那时候前摇还没走完，怪已经被别人打死了。

        返回 ``True`` 表示本轮继续停手，不攻击；``False`` 表示按正常打。
        """
        from app.core.last_hit import HOLD_HP_RATIO, should_fire
        from tools.live_combat import parsed_entities, read_unit_health, unit_distance

        if not self._farm_last_hit_enabled:
            self._farm_last_hit_holding = False
            return False
        health = read_unit_health(pm, unit_address)
        if health is None or health[0] <= 0 or health[1] <= 0:
            self._farm_last_hit_holding = False
            return False
        hp, max_hp = int(health[0]), int(health[1])
        damage = int(self._farm_last_hit_damage or 0)
        if damage <= 0:
            # 还没学到自己的单次伤害，先正常打，掉血后自动建立样本。
            self._farm_last_hit_holding = False
            return False
        name = self._auto_farm_last_name or "当前目标"
        track = self._last_hit_tracks.get(int(unit_id or 0))
        others = bool(track is not None and track.external_dps(now) > 0)
        if not others:
            # 血量曲线还没建立时退回“附近有别的玩家”判定，避免开局不参与。
            target_position = fields.get("position")
            for _row, other in parsed_entities(snapshot.entities):
                if other.get("config_type") != 1 or other.get("is_dead") or other.get("is_disposed"):
                    continue
                try:
                    other_address = int(str(other.get("unit_address") or "0"), 0)
                except (TypeError, ValueError):
                    continue
                if other_address == int(hero or 0):
                    continue
                position = other.get("position")
                if (position is not None and target_position is not None
                        and unit_distance(position, target_position) is not None
                        and unit_distance(position, target_position) <= 25.0):
                    others = True
                    break
        if not others:
            self._farm_last_hit_release()
            return False
        hold_threshold = min(
            int(max_hp * HOLD_HP_RATIO),
            max(damage * 2, int(max_hp * 0.15)),
        )
        if hp > hold_threshold:
            self._farm_last_hit_release()
            return False
        if hp <= damage:
            if self._farm_last_hit_holding:
                self._log("抢尾刀", f"{name} 血量 {hp} ≤ 预估一击 {damage}，立即出手")
            self._last_hit_aimed_target = int(unit_id or 0)
            self._last_hit_aimed_at = now
            self._farm_last_hit_release()
            return False
        profile = self._last_hit_profile_data()
        eta = track.kill_eta(damage, now) if track is not None else math.inf
        cooldown_left = 0.0
        if self._auto_farm_attack_at:
            cooldown_left = max(0.0, FARM_ATTACK_INTERVAL
                                - (now - self._auto_farm_attack_at))
        if should_fire(eta, hit_delay=profile.hit_delay,
                       cooldown_left=cooldown_left, slack=profile.slack):
            self._last_hit_aimed_target = int(unit_id or 0)
            self._last_hit_aimed_at = now
            if self._farm_last_hit_holding:
                self._farm_last_hit_holding = False
                self._log(
                    "抢尾刀",
                    f"{name} 血量 {hp}/{max_hp}，预计 {eta:.2f}s 后进斩杀线，"
                    f"按实测前摇 {profile.hit_delay:.2f}s 提前出手"
                    f"（提前量 {profile.slack:+.2f}s）",
                )
            return False
        hold_target = int(self._farm_last_hit_hold_target or 0)
        if not self._farm_last_hit_holding or hold_target != int(unit_id or 0):
            self._farm_last_hit_holding = True
            self._farm_last_hit_hold_target = int(unit_id or 0)
            self._farm_last_hit_hold_at = now
            # H 是一次性打断当前这一刀；刚下发还在前摇里的那一刀不能取消。
            self._last_hit_cancel_attack(pm, bridge, snapshot, hero, now)
            if now - self._farm_last_hit_log_at >= 2.0:
                self._farm_last_hit_log_at = now
                wait = f"{eta:.2f}s" if math.isfinite(eta) else "等到别人输出数据后"
                self._log(
                    "抢尾刀",
                    f"{name} 血量 {hp}/{max_hp}，预估一击 {damage}，"
                    f"{wait}再进斩杀线，先停手",
                )
        elif self._last_hit_attacking(pm, snapshot.scene_address, hero):
            # 停手期间又冒出攻击动作（游戏自动起手/残留动作锁）：再按一次 H 打断。
            if self._last_hit_cancel_attack(pm, bridge, snapshot, hero, now):
                if now - self._last_hit_cancel_log_at >= 2.0:
                    self._last_hit_cancel_log_at = now
                    self._log("抢尾刀", f"{name} 停手期间又起手，已取消当前攻击")
        if now - self._farm_last_hit_hold_at >= 3.5:
            self._farm_last_hit_release()
            self._log("抢尾刀", "血量长时间没有继续下降，恢复普通攻击")
            return False
        return True

    def _farm_last_hit_release(self) -> None:
        """解除停手状态（不暂停锁人，也不影响其它挂机逻辑）。"""
        self._farm_last_hit_holding = False
        self._farm_last_hit_hold_target = 0

    def _last_hit_cancel_attack(self, pm: Any, bridge: Any, snapshot: Any,
                                hero: int, now: float) -> bool:
        """H 取消当前正在进行的这一刀；停手期间游戏再起手就再补一次。

        H 是一次性打断（不是自动攻击开关），重复调用不会把攻击打开；但刚下发、
        还在前摇里的那一刀不能打断，否则自己的伤害也一起没了。
        """
        profile = self._last_hit_profile_data()
        if (self._auto_farm_attack_at
                and now - self._auto_farm_attack_at <= profile.hit_delay + 0.15):
            return False
        if now - float(self._last_hit_cancel_at or 0.0) < 0.6:
            return False
        scene = (int(getattr(snapshot, "scene_address", 0) or 0)
                 or int(self._scene_address or 0))
        if not scene:
            return False
        self._last_hit_cancel_at = now
        try:
            bridge.pause_auto_attack(scene_address=scene, timeout=1.0)
        except Exception:  # noqa: BLE001 — 取消失败就继续不主动攻击
            return False
        return True

    def _last_hit_attacking(self, pm: Any, scene: int, hero: int) -> bool:
        """角色是否还在播放攻击/施法动作（``type_state=5``）。"""
        if pm is None or not hero:
            return False
        try:
            from tools.skill_runtime import AnimationReader

            context = (id(pm), int(scene or 0), int(hero))
            if self._farm_attack_feedback_context != context:
                self._farm_attack_feedback_reader = AnimationReader(pm)
                self._farm_attack_feedback_context = context
            info = self._farm_attack_feedback_reader.read(int(hero))
        except Exception:  # noqa: BLE001 — 读不到动作就当没在攻击
            return False
        return bool(info and int(info.get("type_state") or 0) == 5)

    def _last_hit_profile_data(self) -> Any:
        """当前角色学到的抢尾刀参数，第一次用时从磁盘读。"""
        role = str(self._role_name or "").strip()
        profile = self._last_hit_profile
        if profile is None or (role and profile.role in ("", "_default")
                               and profile.role != role):
            # 面板初始化时还不知道角色名，读到的是默认参数；识别到角色后换成它自己的。
            from app.core.last_hit import load_profile
            profile = load_profile(role)
            self._last_hit_profile = profile
        return profile

    def _last_hit_save(self, *, force: bool = False) -> None:
        profile = self._last_hit_profile
        if profile is None:
            return
        now = time.monotonic()
        if not force and now - self._last_hit_saved_at < 30.0:
            return
        self._last_hit_saved_at = now
        try:
            from app.core.last_hit import save_profile
            save_profile(profile)
        except Exception as exc:  # noqa: BLE001 — 存盘失败不影响挂机
            self._log("抢尾刀", f"参数存盘失败：{exc}", level=logging.ERROR)

    def _last_hit_mark_attack(self, unit_id: int, now: float) -> None:
        """记下这一刀的下发时间，下一 tick 的掉血就能算出实测前摇。

        只有停手区里决定出手的那一刀算“抢尾刀”，普通攻击没抢到不记账，
        否则会把正常刷怪没拿到击杀也算成抢空。
        """
        if not self._farm_last_hit_enabled or not unit_id:
            return
        aimed = (int(self._last_hit_aimed_target or 0) == int(unit_id)
                 and now - self._last_hit_aimed_at <= 0.5)
        self._last_hit_pending[int(unit_id)] = (float(now), aimed)

    def _last_hit_observe(self, pm: Any, monsters: list[Any],
                          range_value: float, now: float) -> None:
        """采样攻击范围内怪物的血量曲线，学习前摇和别人的输出速度。"""
        from app.core.last_hit import DELAY_MAX, TargetTrack
        from tools.live_combat import read_unit_health

        profile = self._last_hit_profile_data()
        tracks = self._last_hit_tracks
        seen: set[int] = set()
        for _row, fields, distance in sorted(monsters, key=lambda item: item[2])[:8]:
            if distance > range_value + 2.0:
                continue
            unit_id = int(fields.get("unit_id") or 0)
            if not unit_id:
                continue
            try:
                address = int(str(fields.get("unit_address") or "0"), 0)
            except (TypeError, ValueError):
                continue
            seen.add(unit_id)
            try:
                health = read_unit_health(pm, address)
            except Exception:  # noqa: BLE001 — 单只怪读失败不影响其它目标
                continue
            if not health or health[1] <= 0 or health[0] < 0:
                continue
            track = tracks.get(unit_id)
            if track is None:
                track = tracks[unit_id] = TargetTrack(unit_id, int(health[1]))
            track.max_hp = int(health[1])
            drop = track.observe(int(health[0]), now)
            dispatched = self._last_hit_pending.get(unit_id)
            if dispatched is None or drop <= 0:
                continue
            delay = now - dispatched[0]
            self._last_hit_pending.pop(unit_id, None)
            if delay > DELAY_MAX:
                # 这一刀落地太晚：不算前摇样本，抢尾刀那刀按“没赶上”记账。
                if dispatched[1]:
                    self._last_hit_missed.add(unit_id)
                continue
            profile.record_delay(delay)
            track.landed_hit(int(min(drop, self._farm_last_hit_damage or drop)), now)
        for unit_id, (dispatched, aimed) in list(self._last_hit_pending.items()):
            if now - dispatched > DELAY_MAX:
                # 出手后一直没掉自己的伤害：抢尾刀那刀算没赶上。
                self._last_hit_pending.pop(unit_id, None)
                if aimed:
                    self._last_hit_missed.add(unit_id)
        for unit_id in list(tracks):
            track = tracks[unit_id]
            track.prune(now)
            if unit_id in seen or now - track.last_seen <= 1.0:
                continue
            # 从快照里消失：这一只的尾刀结果结算一次。
            self._last_hit_finish(unit_id, now=now)
            tracks.pop(unit_id, None)
        self._last_hit_save()

    def _last_hit_finish(self, unit_id: int, *, now: float,
                         won: bool | None = None) -> None:
        """一只怪结束时结算：尾刀是我们抢到的，还是被别人拿走了。"""
        unit_id = int(unit_id or 0)
        track = self._last_hit_tracks.get(unit_id)
        if won is None:
            landed = bool(track is not None and track.landed
                          and now - track.landed[-1][0] <= 1.5)
            holding = (self._farm_last_hit_holding
                       and int(self._farm_last_hit_hold_target or 0) == unit_id)
            missed = unit_id in self._last_hit_missed
            pending = self._last_hit_pending.get(unit_id)
            if landed:
                won = True
            elif holding or missed or (pending is not None and pending[1]):
                won = False
            else:
                # 我们没参与这一只：不计入胜负，别把别人的击杀算到自己头上。
                return
        self._last_hit_missed.discard(unit_id)
        self._last_hit_pending.pop(unit_id, None)
        if int(self._farm_last_hit_hold_target or 0) == unit_id:
            self._farm_last_hit_release()
        profile = self._last_hit_profile_data()
        profile.record_result(bool(won))
        self._last_hit_session_attempts += 1
        if self._last_hit_session_attempts % 10 == 0:
            self._log("抢尾刀", profile.summary())
        self._last_hit_save()

    def _last_hit_pick(self, candidates: list[Any], range_value: float,
                       now: float) -> Any:
        """在攻击范围内挑“最快进入尾刀窗口”的怪；没有就返回 None。"""
        from app.core.last_hit import PICK_HP_RATIO, PICK_MAX_ETA

        damage = int(self._farm_last_hit_damage or 0)
        if damage <= 0:
            return None
        best_item = None
        best_eta = PICK_MAX_ETA
        for item in candidates:
            _group, _flag, distance, _row, fields = item
            if distance > range_value:
                continue
            track = self._last_hit_tracks.get(int(fields.get("unit_id") or 0))
            if track is None or track.max_hp <= 0:
                continue
            hp = track.last_hp
            if hp is None or hp > track.max_hp * PICK_HP_RATIO:
                continue
            eta = track.kill_eta(damage, now)
            if eta < best_eta:
                best_eta = eta
                best_item = item
        return best_item

    def _farm_attack_motion(self, pm: Any, scene: int, hero: int) -> str:
        """不把未知动作当成空闲；移动和技能期间都不补攻击。"""
        try:
            from tools.skill_runtime import AnimationReader
            context = (id(pm), scene, hero)
            if self._farm_attack_feedback_context != context:
                self._farm_attack_feedback_reader = AnimationReader(pm)
                self._farm_attack_feedback_context = context
                self._farm_attack_idle_observation = None
            animation = self._farm_attack_feedback_reader.read(hero)
            if not animation:
                return 'unknown'
            names = ' '.join(str(animation.get(key) or '').lower() for key in ('anim_name', 'wait_name'))
            if any(word in names for word in ('attack', 'skill', 'cast')):
                return 'attack'
            if animation.get('type_state') == 1 and not animation.get('wait_name'):
                return 'idle'
        except Exception:  # noqa: BLE001 — 动作读不到继续沿用普通攻击节奏。
            pass
        return 'unknown'

    def _farm_mounted_opening_followup(self, pm: Any, scene: int, hero: int,
                                       unit_id: int, now: float, *,
                                       allow_dismount: bool) -> Literal['wait', 'attack'] | None:
        """先让首击自动下马；仍骑乘且持续空闲时，只请求一次下马接战。"""
        opening = self._farm_mounted_opening
        if not opening:
            return None
        age = now - opening['sent_at']
        requested = bool(opening.get('dismount_requested'))
        mount = self._farm_mount
        if (opening['scene'] != scene or opening['hero'] != hero or opening['target'] != unit_id
                or unit_id != self._auto_farm_last_target or age < 0
                or (not requested and age >= FARM_ATTACK_INTERVAL)
                or self._auto_farm_hp is None or self._auto_farm_hp_at > opening['sent_at']
                or mount is None):
            self._farm_mounted_opening = None
            return None
        if age < 0.30:
            return 'wait'
        motion = self._farm_attack_motion(pm, scene, hero)
        if motion == 'attack':
            self._farm_mounted_opening = None
            return None
        if requested and mount.poll_dismount(scene, hero, now):
            return 'wait'
        try:
            mounted = mount.is_mounted(scene, hero)
        except Exception:  # noqa: BLE001 — 骑乘状态未知，不发坐骑命令。
            mounted = None
        if requested and (mounted is not False or now - opening.setdefault('confirmed_at', now) > 0.5):
            self._farm_mounted_opening = None
            return None
        if motion != 'idle' or mounted is None:
            opening.pop('idle', None)
            return 'wait'
        idle = opening.get('idle')
        if idle is None or idle[0] != mounted:
            opening['idle'] = (mounted, now)
            return 'wait'
        if now - idle[1] < 0.12:
            return 'wait'
        if mounted:
            if not allow_dismount or age < 0.85:
                return 'wait'
            if self._farm_action(mount.ensure_dismounted, scene, hero, now):
                opening['dismount_requested'] = True
                opening.pop('idle', None)
                self._combat_event('farm_mounted_opening_dismount', target_id=unit_id, waited=round(age, 2))
                return 'wait'
            self._farm_mounted_opening = None
            return None
        self._farm_mounted_opening = None
        self._combat_event('farm_dismount_attack_followup', target_id=unit_id,
                           waited=round(age, 2), requested=requested)
        return 'attack'

    def _farm_attack_idle_without_damage(self, pm: Any, scene: int, hero: int,
                                         target_id: int, now: float, *, ordinary: bool = False,
                                         opening: bool = False) -> bool:
        """无伤害且连续读到空闲才提前纠正；动作未知、技能/攻击中均继续等待。"""
        grace = 0.45 if opening else FARM_IDLE_APPROACH_GRACE
        sent_at = self._farm_foot_opening[2] if opening and self._farm_foot_opening else self._auto_farm_attack_at
        if (self._auto_farm_hp is None
                or now - self._auto_farm_hp_at < (grace if ordinary else FARM_ATTACK_INTERVAL)
                or now - sent_at < (grace if ordinary else 0.6)):
            self._farm_attack_idle_observation = None
            return False
        motion = self._farm_attack_motion(pm, scene, hero)
        if opening and motion == 'attack':
            self._farm_foot_opening = None
        if motion != 'idle':
            self._farm_attack_idle_observation = None
            return False
        observation = self._farm_attack_idle_observation
        if observation is None or observation[0] != target_id:
            self._farm_attack_idle_observation = (target_id, now)
            return False
        return now - observation[1] >= 0.3

    def _check_farm_damage(self, pm: Any, now: float) -> tuple[int, int] | None:
        """观察已接战目标的生命变化；掉血本身无法区分伤害来源。"""
        if not self._auto_farm_last_unit:
            return
        from tools.live_combat import read_unit_health

        health = read_unit_health(pm, self._auto_farm_last_unit)
        if health is None:
            return
        if self._auto_farm_hp is None:
            self._auto_farm_hp = health[0]
            self._auto_farm_hp_at = now
            return
        if health[0] < self._auto_farm_hp:
            drop = self._auto_farm_hp - health[0]
            self._combat_event("target_health_change", target_id=self._auto_farm_last_target,
                               target_name=self._auto_farm_last_name, previous=self._auto_farm_hp,
                               health=health)
            self._auto_farm_hp = health[0]
            self._auto_farm_hp_at = now
            if self._farm_last_hit_holding:
                # 别人把血量打下来了：保持停手，等进入一击范围。
                self._farm_last_hit_hold_at = now
            if (self._farm_last_hit_enabled and not self._farm_last_hit_holding
                    and health[0] > 0 and drop > 0
                    and self._auto_farm_attack_at
                    and now - self._auto_farm_attack_at <= 1.2):
                # 只统计「自己出手后短窗口」的掉血；多人同时打时取最小值，
                # 再留 20% 余量，避免把别人的伤害算成自己的一击。
                self._farm_last_hit_samples.append(int(drop))
                self._farm_last_hit_samples = self._farm_last_hit_samples[-6:]
                estimate = max(1, int(min(self._farm_last_hit_samples) * 0.8))
                if estimate != self._farm_last_hit_damage:
                    self._farm_last_hit_damage = estimate
                    self._log(
                        "挂机",
                        f"抢尾刀：预估单次伤害约 {estimate}（样本 {drop}，已按 80% 保守取值）",
                    )
            if health[0] <= 0:
                self._farm_last_hit_holding = False
            if now - self._auto_farm_damage_log_at >= 3.0:
                self._auto_farm_damage_log_at = now
                self._log(
                    "挂机",
                    f"目标掉血：{self._auto_farm_last_name} 剩余 {health[0]}/{health[1]}",
                )
            return health
        if health[0] > self._auto_farm_hp:
            self._auto_farm_hp = health[0]
            return
        if self._farm_last_hit_holding:
            # 停手等尾刀期间不能因为 3 秒没掉血就换目标；由尾刀逻辑
            # 在长时间没人继续掉血时主动解除。
            return
        if now - self._auto_farm_hp_at < FARM_DAMAGE_TIMEOUT:
            return
        skipped = self._auto_farm_last_target
        name = self._auto_farm_last_name
        if skipped:
            self._auto_farm_skip[skipped] = now + FARM_SKIP_SECONDS
        self._log("挂机", f"{name} {FARM_DAMAGE_TIMEOUT:g} 秒未掉血，切换下一个目标")
        self._auto_farm_last_target = 0
        self._auto_farm_last_unit = 0
        self._auto_farm_last_name = ""
        self._auto_farm_hp = None

    def _farm_elite_rejoining(self, unit_id: int, now: float) -> bool:
        if not unit_id or unit_id != self._auto_farm_last_target or self._auto_farm_elite_mode != "fight":
            return False
        completed = float(getattr(self._farm_dodge, "last_escape_completed", 0.0) or 0.0)
        return completed > 0 and 0 <= now - completed <= 8.0

    def _farm_live_elite_fields(self, pm: Any, fields: dict[str, Any], scene: int,
                                now: float) -> dict[str, Any]:
        """移动精英按模型位置接战，不能追向长期不变的出生坐标。"""
        from tools.aimed_skill_geometry import CasterPoseReader
        try:
            address = int(str(fields.get("unit_address") or "0"), 0)
            if not address:
                return fields
            if getattr(self, "_farm_elite_pose_scene", None) != scene:
                self._farm_elite_pose_scene = scene
                self._farm_elite_pose_reader = CasterPoseReader()
                self._farm_elite_pose_cache = {}
            cached = self._farm_elite_pose_cache.get(address)
            if cached is None or now - cached[0] >= 0.25:
                position, _ = self._farm_elite_pose_reader.read(
                    pm, self._bridge, address, fields.get("position"), now, position_only=True)
                cached = (now, position)
                self._farm_elite_pose_cache[address] = cached
            if cached[1] is not None:
                return {**fields, "position": cached[1]}
        except Exception:  # 读取失败时保留原坐标，下轮重试。
            pass
        return fields

    def _is_farm_elite(self, pm: Any, fields: dict[str, Any], *, name: str = "") -> bool:
        """按当前客户端 MonsterType 属性识别精英/Boss。"""
        from tools.live_combat import is_live_elite

        return is_live_elite(pm, fields)

    def _capture_farm_boss_skills(self, pm: Any, scene: int, player: tuple, targets: list) -> None:
        """只读扫描附近精英的施法消息和攻击动作，不控制角色。"""
        if not verbose_diagnostics():
            return
        try:
            from tools.skill_runtime import AnimationReader, SkillStartReader
            if self._farm_cast_reader is None or self._farm_capture_scene != scene:
                self._farm_cast_reader = SkillStartReader(pm)
                self._farm_anim_reader = AnimationReader(pm)
                self._farm_capture_scene = scene
                self._farm_capture_seen.clear()
                self._farm_cast_primed.clear()
            for distance, row, fields in sorted(targets, key=lambda item: item[0])[:4]:
                if distance > 25:
                    continue
                address = int(str(fields.get("unit_address") or "0"), 0)
                if not address:
                    continue
                try:
                    cast = self._farm_cast_reader.read(address)
                    info = self._farm_anim_reader.read(address)
                except Exception:  # noqa: BLE001
                    continue
                name = str((info or {}).get("anim_name") or "")
                signature = (name, (info or {}).get("start_time"))
                first = address not in self._farm_cast_primed
                old = self._farm_capture_seen.get(address)
                self._farm_cast_primed.add(address)
                self._farm_capture_seen[address] = signature
                animation = info if (not first and "attack" in name.lower()
                                     and signature != old) else None
                if not cast and not animation:
                    continue
                data = {"name": row.get("name"), "unit_id": fields.get("unit_id"),
                        "config_id": fields.get("config_id"), "source_position": fields.get("position"),
                        "distance": distance, "cast": cast, "animation": animation}
                self._combat_event("farm_boss_cast", boss=data)
                self._combat_recorder.warning_capture({"kind": "boss_cast", **data}, player)
        except Exception:  # noqa: BLE001 — 采集失败不能影响挂机。
            pass

    def _farm_action(self, action: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if self._farm_death_active:
            raise _FarmDodgePriority()
        dodge = self._farm_dodge
        if dodge is None:
            return action(*args, **kwargs)
        with dodge.move_lock:
            if self._farm_death_active or dodge.active or dodge.casting:
                raise _FarmDodgePriority()
            return action(*args, **kwargs)

    def _farm_dodge_log(self, message: str) -> None:
        self._log("挂机躲避", message)
        self._combat_event("farm_dodge", message=message)

    def _farm_dodge_capture(self, event: dict, player: Any) -> None:
        self._combat_event("farm_dodge_recognized", detail=event, player=player)
        try:
            if self._combat_recorder is not None:
                self._combat_recorder.warning_capture(event, player)
        except Exception:  # noqa: BLE001 — 截图不能阻断躲避。
            pass

    def _farm_dodge_training(self, event: dict, player: Any) -> None:
        self._combat_event("farm_dodge_training", detail=event, player=player)

    def _farm_dodge_allowed(self) -> bool:
        return bool((self._auto_farm or self._range_farm) and self._auto_farm_elite_mode == "fight"
                    and not self._stop.is_set() and not self._farm_death_active
                    and not (self._dungeon is not None and self._dungeon.active))

    def _update_farm_dodge(self, pm: Any, bridge: Any, snapshot: Any, hero: int,
                           player: tuple, targets: list) -> None:
        """将挂机的 Boss/精英和场景快照交给高频技能识别。"""
        if not self._farm_dodge_allowed():
            return
        try:
            if self._farm_dodge is None:
                from app.core.farm_dodge import FarmDodge
                self._farm_dodge = FarmDodge(_farm_skill_catalog(), self._farm_dodge_log,
                                             self._farm_dodge_capture, self._farm_dodge_training,
                                             allowed=self._farm_dodge_allowed)
            dodge = self._farm_dodge
            dodge.boss_config_ids = {int(fields.get("config_id") or 0) for _, _, fields in targets}
            dodge.boss_metadata = {
                int(str(fields.get("unit_address") or "0"), 0): {
                    "name": row.get("name"), "config_id": fields.get("config_id"),
                    "unit_id": fields.get("unit_id")}
                for _, row, fields in targets}
            dodge.update_context(pm, bridge, player, snapshot.entities,
                                 scene_address=snapshot.scene_address, hero=hero,
                                 layout=self._task_layout,
                                 unit_component=snapshot.unit_component_address,
                                 task_component=snapshot.task_component_address)
            with self._state_lock:
                if not self._farm_dodge_allowed():
                    return
                dodge.set_enabled(True)
                dodge.start(self._stop)
        except Exception as exc:  # noqa: BLE001 — 识别失败不影响普通打怪。
            now = time.monotonic()
            if now - self._auto_farm_move_error_at >= 10.0:
                self._auto_farm_move_error_at = now
                self._log("挂机", f"技能识别初始化失败：{exc}", level=logging.WARNING)

    def _farm_handle_avoid(
        self,
        pm: Any,
        bridge: Any,
        player: tuple[float, float, float],
        elite_targets: list[tuple[float, dict[str, Any], dict[str, Any]]],
        now: float,
    ) -> bool:
        """避让模式：进入仇恨范围就后撤，精英从场景消失后再回原位。

        返回 True 表示本 tick 暂停打怪。
        """
        from tools.live_combat import unit_distance

        hate = self._auto_farm_hate_radius
        near = [item for item in elite_targets if item[0] <= hate]
        if near:
            self._auto_farm_avoid_clear_at = 0.0
            distance, row, fields = min(near, key=lambda item: item[0])
            if not self._auto_farm_avoiding:
                self._auto_farm_avoiding = True
                self._auto_farm_anchor = (
                    float(player[0]),
                    float(player[1]),
                    float(player[2]),
                )
                self._log("挂机", f"发现精英 {row['name']}（{distance:.1f}m），开始避让")
            if now - self._auto_farm_move_at >= FARM_MOVE_INTERVAL:
                target = self._farm_retreat_point(
                    player, fields.get("position"), hate + 5.0
                )
                if target and self._farm_move_to(pm, bridge, target, now):
                    self._log(
                        "挂机", f"避让精英 {row['name']}：后撤到 {hate + 5:.0f}m 外"
                    )
            return True
        if not self._auto_farm_avoiding:
            return False
        remaining = [
            item for item in elite_targets if item[0] <= max(hate * 2.5, 60.0)
        ]
        if remaining:
            self._auto_farm_avoid_clear_at = 0.0
            return True
        if not self._auto_farm_avoid_clear_at:
            self._auto_farm_avoid_clear_at = now + 2.0
            self._log("挂机", "精英已消失，准备回到挂机点")
        if now < self._auto_farm_avoid_clear_at:
            return True
        anchor = self._auto_farm_anchor
        if anchor is None:
            self._auto_farm_avoiding = False
            return False
        if unit_distance(player, anchor) <= 2.5:
            self._auto_farm_avoiding = False
            self._auto_farm_avoid_clear_at = 0.0
            self._auto_farm_anchor = None
            self._log("挂机", "已回到挂机点，继续挂机")
            return False
        if now - self._auto_farm_move_at >= FARM_MOVE_INTERVAL:
            self._farm_move_to(pm, bridge, anchor, now)
        return True

    def _farm_dodge_warning(
        self,
        pm: Any,
        bridge: Any,
        snapshot: Any,
        hero: int,
        player: tuple[float, float, float],
        now: float,
    ) -> bool:
        """攻击模式：扫描地面红圈预警，站在圈内就向外后撤一次。"""
        from tools.live_combat import (
            read_effect_snapshot,
            read_warning_effects,
            unit_distance,
        )

        units = [hero]
        positions: dict[int, Any] = {}
        address_positions: dict[int, Any] = {hero: player}
        address_names: dict[int, str] = {hero: "玩家"}
        for row in snapshot.entities:
            try:
                fields = json.loads(str(row["fields"]))
            except Exception:  # noqa: BLE001
                continue
            unit_id = int(fields.get("unit_id") or 0)
            position = fields.get("position")
            positions[unit_id] = position
            try:
                address = int(str(fields.get("unit_address") or "0"), 0)
            except (TypeError, ValueError):
                continue
            if not address:
                continue
            address_positions[address] = position
            address_names[address] = str(row.get("name") or "")
            if not fields.get("is_dead"):
                units.append(address)
        if len(self._auto_farm_warn_seen) > 512:
            self._auto_farm_warn_seen.clear()
        if len(self._auto_farm_effect_paths) > 300:
            self._auto_farm_effect_paths.clear()
        effects: list[dict[str, Any]] = []
        for unit in units:
            if not unit:
                continue
            since = self._auto_farm_warn_seen.get(unit)
            max_key, found = read_warning_effects(pm, unit, since)
            self._auto_farm_warn_seen[unit] = max_key
            for effect in found:
                effect["source"] = unit
                effect["source_position"] = address_positions.get(unit)
                effect["source_name"] = address_names.get(unit, "")
            effects.extend(found)
        for effect in effects:
            if effect.get("is_warning"):
                self._combat_event("farm_warning", effect=effect, player=player)
                try:
                    if self._combat_recorder is not None:
                        self._combat_recorder.warning_capture(effect, player)
                except Exception:  # noqa: BLE001 — 截图失败不影响躲避。
                    pass
            path = str(effect.get("path") or "")
            if path and path not in self._auto_farm_effect_paths:
                self._auto_farm_effect_paths.add(path)
                disk_log(
                    "挂机特效",
                    f"新特效 {path} source={effect.get('source_name')} "
                    f"center={effect.get('center')} unit_pos={effect.get('unit_position')} "
                    f"owner=0x{int(effect.get('owner') or 0):X} scale={effect.get('scale')}",
                )
            if effect.get("is_warning") and effect.get("effect"):
                # 预警创建当帧世界坐标可能还是 0；挂起后持续重读并持续闪避。
                self._auto_farm_pending_warnings[int(effect["effect"])] = {
                    "first_seen": now,
                    "source": int(effect.get("source") or 0),
                    "direction": None,
                    "moved_at": 0.0,
                    "logged": False,
                }
        for address, state in list(self._auto_farm_pending_warnings.items()):
            age = now - state["first_seen"]
            if age > 6.0:
                self._auto_farm_pending_warnings.pop(address, None)
                continue
            effect = read_effect_snapshot(pm, address)
            if not effect or not effect.get("is_warning"):
                self._auto_farm_pending_warnings.pop(address, None)
                continue
            radius = float(
                state.get("radius")
                or self._warning_radius(str(effect.get("path") or ""))
            )
            state["radius"] = radius
            source_position = address_positions.get(int(state.get("source") or 0))
            center = effect.get("center")
            if not self._has_horizontal(center):
                center = effect.get("unit_position")
            if not self._has_horizontal(center):
                center = positions.get(int(effect.get("owner") or 0))
            if not self._has_horizontal(center):
                center = source_position
            center_valid = self._has_horizontal(center)
            if center_valid:
                distance = unit_distance(player, center)
                if distance is not None and distance > radius + 1.0:
                    # 已经走出圈：停止跑位，恢复打怪。
                    self._auto_farm_pending_warnings.pop(address, None)
                    continue
            elif age < 1.0:
                # 特效创建当帧还没有世界坐标，等下一帧再读。
                continue
            if center_valid:
                # 直接跑到圈外 2 米，而不是固定步长。
                dx = float(player[0]) - float(center[0])
                dz = float(player[2]) - float(center[2])
                length = math.hypot(dx, dz)
                if length < 0.5:
                    # 圈心压在脚下：以「玩家→当前目标」的垂直方向闪避。
                    reference = (
                        address_positions.get(self._auto_farm_last_unit)
                        or source_position
                    )
                    if self._has_horizontal(reference):
                        rx = float(reference[0]) - float(player[0])
                        rz = float(reference[2]) - float(player[2])
                        rl = math.hypot(rx, rz)
                        if rl < 0.1:
                            rx, rz, rl = 1.0, 0.0, 1.0
                        dx, dz, length = -rz / rl, rx / rl, 1.0
                    else:
                        dx, dz, length = 1.0, 0.0, 1.0
                target = (
                    float(center[0]) + dx / length * (radius + 2.0),
                    float(player[1]),
                    float(center[2]) + dz / length * (radius + 2.0),
                )
                label = "圈内后撤"
            else:
                direction = state.get("direction")
                if direction is None:
                    reference = (
                        address_positions.get(self._auto_farm_last_unit)
                        or source_position
                    )
                    if not self._has_horizontal(reference):
                        self._auto_farm_pending_warnings.pop(address, None)
                        continue
                    dx = float(reference[0]) - float(player[0])
                    dz = float(reference[2]) - float(player[2])
                    length = math.hypot(dx, dz)
                    if length < 0.1:
                        dx, dz, length = 1.0, 0.0, 1.0
                    self._auto_farm_dodge_side *= -1
                    side = float(self._auto_farm_dodge_side)
                    direction = (-dz / length * side, dx / length * side)
                    state["direction"] = direction
                target = (
                    float(player[0]) + direction[0] * FARM_DODGE_STEP,
                    float(player[1]),
                    float(player[2]) + direction[1] * FARM_DODGE_STEP,
                )
                label = "左右闪避"
            if now - float(state.get("moved_at") or 0.0) < 0.4:
                return True
            if self._farm_move_to(pm, bridge, target, now):
                self._combat_event("farm_dodge_move", player=player, target=target,
                                   center=center if center_valid else None, radius=radius,
                                   effect=effect, warning_age=age)
                self._auto_farm_dodge_at = now
                state["moved_at"] = now
                if not state.get("logged"):
                    state["logged"] = True
                    self._log("挂机", f"红圈预警：{label}", level=logging.WARNING)
            return True
        return False

    @staticmethod
    def _warning_radius(path: str) -> float:
        """从 ``FX_RangeBomb_YuJing_N`` 估算圈半径（N 通常对应米的量级）。

        读不到圈心/半径时保守取 10 米；最终以“走出圈就停”为准。
        """
        import re

        match = re.search(r"YuJing_(\d+)", str(path))
        if match:
            try:
                return max(3.0, min(25.0, float(int(match.group(1)))))
            except (TypeError, ValueError):
                pass
        return 10.0

    @staticmethod
    def _has_horizontal(value: Any) -> bool:
        """位置向量是否带有效 x/z（预警圈常只有 y，不能当圈心）。"""
        if not value or len(value) < 3:
            return False
        try:
            return abs(float(value[0])) > 0.01 or abs(float(value[2])) > 0.01
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _farm_retreat_point(
        player: tuple[float, float, float],
        threat: Any,
        distance: float,
    ) -> tuple[float, float, float] | None:
        """从威胁点沿「威胁→玩家」方向再退 ``distance`` 米的落点。"""
        if not threat or len(threat) < 3:
            return None
        try:
            px, pz = float(player[0]), float(player[2])
            tx, tz = float(threat[0]), float(threat[2])
        except (TypeError, ValueError):
            return None
        dx, dz = px - tx, pz - tz
        length = math.hypot(dx, dz)
        if length < 0.1:
            dx, dz, length = 1.0, 0.0, 1.0
        return (
            tx + dx / length * distance,
            float(player[1]),
            tz + dz / length * distance,
        )

    def _farm_move_to(
        self,
        pm: Any,
        bridge: Any,
        target: tuple[float, float, float],
        now: float,
    ) -> bool:
        """用 HeroMoveControlManager 走位（不是瞬移）。"""
        from tools.live_movement import resolve_hero_move_binding

        try:
            binding = resolve_hero_move_binding(pm, bridge)
            if (
                math.hypot(
                    float(target[0]) - binding.position[0],
                    float(target[2]) - binding.position[2],
                )
                <= 0.8
            ):
                return True
            bridge.hero_start_move_by_point(
                manager_address=binding.manager,
                target=(
                    float(target[0]),
                    float(target[1]),
                    float(target[2]),
                ),
            )
        except Exception as exc:  # noqa: BLE001
            if now - self._auto_farm_move_error_at >= 10.0:
                self._auto_farm_move_error_at = now
                self._log("挂机", f"精英处理移动失败：{exc}", level=logging.WARNING)
            return False
        self._auto_farm_move_at = now
        return True

    def _tick_position(self) -> None:
        pm, bridge = self._pm, self._bridge
        if pm is None or bridge is None:
            return
        with self._position_lock:
            binding = self._read_position_cached(pm, bridge)
            if binding is None:
                self._mark_fail("position", "position")
                return
            if not all(math.isfinite(value) for value in binding.position):
                self._mark_fail("position", "position")
                return
            self._clear_fail("position", "position")
            with self._state_lock:
                previous = self._last_position
                self._position = tuple(binding.position)
                self._last_position = self._position
                self._position_sample_at = time.monotonic()
                self._position_sample_scene = self._scene_address
        try:
            self._check_death_position()
        except Exception as exc:
            disk_log_exception("死亡位置检测", exc)
        self._detect_map_jump(previous)
        self._note_revive_movement(previous)
        # 位置独立推送，避免面板坐标跟随 1s 慢 tick 刷新产生可见延迟。
        self._emit("position", self._position)

    def _check_death_position(self) -> None:
        from tools.mail_object_reader import _read, _read_ptr
        pm, scene, layout = self._pm, self._scene_address, self._task_layout
        if not pm or not scene or layout is None:
            return
        hero = _read_ptr(pm, scene + 104)
        if not hero or _read_ptr(pm, hero) != layout.unit_class:
            return
        self._record_death_state(scene, hero, _read(pm, hero + 127, 1))

    def _reset_farm_life_actions(self) -> None:
        """死亡/复活边沿清理临时动作，保留巡图目的地、点池和访问进度。

        调用方持有 _state_lock；这里不发游戏指令，避免与保障、走位线程争用。
        """
        self._farm_mount = None
        self._farm_mount_at = 0.0
        self._range_farm_encounter = None
        self._range_farm_pursuit = None
        self._range_farm_last_target = None
        self._range_farm_move = None
        self._range_farm_return = None
        self._range_farm_retry = None
        self._range_farm_retry_target = 0
        self._range_farm_next_move = 0.0
        self._range_farm_empty_since = None
        self._range_farm_idle_return = False
        self._farm_recovery = None
        self._farm_heal_pending = None
        self._farm_meditation_context = None
        self._farm_meditation_retry_at = 0.0
        self._auto_farm_last_target = 0
        self._auto_farm_last_unit = 0
        self._auto_farm_hp = None
        self._auto_farm_attack_at = 0.0
        self._auto_farm_idle_logged = False
        self._auto_farm_avoiding = False
        self._auto_farm_anchor = None
        self._farm_last_hit_holding = False
        self._farm_target_values = FarmTargetValues()
        self._farm_target_value_log_at = 0.0
        self._reset_counter_observation("角色死亡")
        self._counter_travel_motion = None

    def _record_death_state(self, scene: int, hero: int, state: bytes | None) -> None:
        if state not in (b"\x00", b"\x01"):
            return
        if state != b"\x01":
            # 活着：如果是“连续死亡 2 次”挂起的切线，等到这一刻才真正切。
            now = time.monotonic()
            with self._state_lock:
                was_dead = self._farm_death_active
                self._farm_death_active = False
                if was_dead:
                    self._reset_farm_life_actions()
                    self._farm_revive_recovery_pending = bool(self._range_farm or self._auto_farm)
                    # 记录复活时间：刚复活就切线容易被游戏忽略，稍等再发。
                    self._farm_revive_at = now
                pending = self._farm_line_switch_pending
                if pending:
                    self._farm_line_switch_pending = False
            if was_dead and pending:
                self._switch_farm_line("本线连续死亡 2 次", after_death=True)
            if self._revive_uncertain:
                self._clear_revive_uncertainty("读到角色存活状态")
            return
        with self._state_lock:
            first = not self._farm_death_active
            self._farm_death_active = True
            if first:
                self._reset_farm_life_actions()
                self._farm_revive_recovery_pending = False
        if first:
            # 只在“刚刚死亡”那一下计数，死亡期间每 0.25s 的重复读取不累计。
            self._note_farm_death()
        with self._state_lock:
            # 死亡会中断当前移动/坐骑状态；复活后的返程必须重新检查并按距离上马。
            self._farm_mount = None
            self._farm_mount_at = 0.0
            # 死亡前进度/路点已失效：清掉缓存返程，复活后重新规划并上马。
            self._range_farm_return = None
            if (scene != self._scene_address or scene != self._position_sample_scene
                    or not self._map_id or time.monotonic() - self._position_sample_at > 1.0):
                return
            point = self._position
            if point is None or not all(math.isfinite(v) for v in point):
                return
            # 死亡期间多次读到的坐标可能有轻微浮点抖动；同一地点不重复入队。
            if any(math.dist(point, previous) < 0.5 for previous in self._death_positions):
                return
            self._restore.append(tuple(point))
            self._death_positions.append(tuple(point))
            depth = len(self._restore)
        self._log("死亡", f"死亡位置 {tuple(round(v, 2) for v in point)} 已记录到复原坐标（共 {depth} 步）")
        self._emit("notice", "已记录死亡位置，可使用复原坐标返回")

    def _detect_map_jump(self, previous: tuple[float, float, float] | None) -> None:
        """坐标大跳变视为疑似切图：失效地图缓存并允许立即重定位。

        切图后旧 GameScene / MapSceneDataComponent 的内存可能尚未被 GC 复用，
        廉价校验会一直读到旧地图；用坐标跳变作为低成本切图信号，把检测延迟
        从“等内存复用 + 扫描冷却”压缩到下一次慢 tick（≤1s）。
        用户主动瞬移在宽限期内不触发，避免误伤主动操作。
        """
        if previous is None:
            return
        with self._state_lock:
            jump = math.hypot(
                self._position[0] - previous[0], self._position[2] - previous[2]
            )
            teleport_grace = time.monotonic() - self._last_teleport_at < TELEPORT_GRACE_SECONDS
        if teleport_grace:
            return
        if jump < MAP_JUMP_DISTANCE:
            return
        self._log("地图", f"坐标大跳变 {jump:.1f}，疑似切图，强制重定位地图")
        with self._state_lock:
            # 跳变后立即进入 TRANSITION，阻止用旧地图上下文做瞬移写入；
            # 下一次慢 tick 会读新地图并开始 3 秒过渡。
            self._phase = SessionPhase.TRANSITION
            self._transition_until = time.monotonic() + TRANSITION_SECONDS
            self._map_fast_rebind_until = time.monotonic() + 2.0
        self._request_map_relocate()

    def _request_map_relocate(self) -> None:
        """请求立即重读地图，但**不丢弃**已缓存的场景/组件地址。

        实测切图后 GameScene / MapSceneDataComponent 对象会被复用（地址不变、
        字段原地更新），每次大跳变都清空地址会触发分钟级重扫，正是面板"卡住"
        的来源。这里只清冷却并请求一次慢 tick，由 _read_map_context 用类指针、
        场景归属和 map_id 做廉价校验；校验失败时它自己会重新扫描。
        """
        with self._state_lock:
            self._map_bounds = None
            self._map_scan_token = None
            self._fail_streak["slow"] = 0
            self._relocate_requested = True
            for group in ("map", "map_component", "map_class", "map_instance"):
                self._last_full_scan.pop(group, None)

    def _take_relocate_request(self) -> bool:
        """读取并清除一次“立即重定位”请求（worker 线程内调用）。"""
        with self._state_lock:
            requested = self._relocate_requested
            self._relocate_requested = False
        return requested

    def _read_position_cached(self, pm: Any, bridge: Any) -> HeroMoveBinding | None:
        binding = self._position_binding
        if binding is not None:
            fresh = self._validate_position_binding(pm, bridge, binding)
            if fresh is not None:
                self._position_binding = fresh
                return fresh
            self._position_binding = None
        if not self._scan_guard("position"):
            return None
        try:
            from tools.live_movement import resolve_hero_move_binding

            fresh = resolve_hero_move_binding(pm, bridge)
            self._position_binding = fresh
            self._persist_addresses()
            return fresh
        except Exception:
            return None

    def _validate_position_binding(self, pm: Any, bridge: Any, binding: HeroMoveBinding) -> HeroMoveBinding | None:
        if _read_ptr(pm, binding.manager) != self._hero_move_manager_class:
            return None
        transform = _read_ptr(pm, binding.manager + 24)
        controller = _read_ptr(pm, binding.manager + 32)
        if transform != binding.transform or controller != binding.character_controller:
            return None
        try:
            response = json.loads(bridge.transform_position(transform_address=transform))
            position = tuple(float(value) for value in response["position"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError, RuntimeError, OSError):
            return None
        if len(position) != 3 or not all(math.isfinite(value) for value in position):
            return None
        return HeroMoveBinding(binding.manager, transform, controller, position, binding.speed, binding.gravity)
    def _slow_loop(self) -> None:
        """独立慢刷新线程：地图/速度/视角再慢也不拖住挂机和选怪。"""
        while not self._stop.is_set():
            if not self._slow_event.wait(0.2):
                continue
            self._slow_event.clear()
            try:
                self._tick_slow()
            except Exception as exc:  # noqa: BLE001
                self._log("性能", f"慢刷新异常：{type(exc).__name__}: {exc}", level=logging.WARNING)
                disk_log_exception("慢刷新", exc)

    def _tick_slow(self) -> None:
        # 地图是功能可用性的前置条件，先读它；速度和视角不需要每秒重读，
        # 否则每次 0.5s 的读取会挤占选怪/攻击的实时性。
        schedule = (
            ("地图", self._tick_map, 0.0),
            ("速度", self._tick_speed, 3.0),
            ("视角", self._tick_camera, 2.0),
            ("角色", self._tick_role, 5.0),
            ("自动交易", self._tick_auto_deal, 0.4),
        )
        now = time.monotonic()
        for label, tick, interval in schedule:
            last = self._slow_tick_at.get(label, 0.0)
            # 地图刚刷新，进出本不必再等下一次三秒的速度轮询。
            if interval > 0 and now - last < interval:
                if label != "速度" or not self._dungeon_speed_change_due():
                    continue
            self._slow_tick_at[label] = now
            started = time.monotonic()
            try:
                tick()
            finally:
                elapsed = time.monotonic() - started
                if elapsed >= 0.5:
                    self._log("性能", f"{label}刷新耗时 {elapsed:.2f}s")
        with self._state_lock:
            if self._phase in (SessionPhase.READY, SessionPhase.STALE) and self._map_id is not None:
                if self._fail_streak.get("slow", 0) >= 3:
                    self._phase = SessionPhase.STALE
                elif self._phase == SessionPhase.STALE and self._fail_streak.get("slow", 0) == 0:
                    self._phase = SessionPhase.READY
            self._updated_at = time.time()
            self._emit_state_locked()

    def _dungeon_speed_requested(self) -> float | None:
        run = self._dungeon
        if (run is not None and run.active and getattr(run, "speed_target", None) is not None
                and not run.entry_only and run.matches_map(self._map_id)):
            return run.speed_target
        return None

    def _dungeon_speed_change_due(self) -> bool:
        requested = self._dungeon_speed_requested()
        return ((requested is not None and self._speed_target is None)
                or (requested is None and self._dungeon_speed_owned))

    def _tick_speed(self) -> None:
        pm, bridge = self._pm, self._bridge
        if pm is None or bridge is None:
            return
        with self._speed_lock:
            binding = self._position_binding
            if binding is not None:
                binding = self._validate_position_binding(pm, bridge, binding)
                self._position_binding = binding
            # 施法/切图时 manager 暂不可用；副本战斗不能在工作线程中做全堆扫描。
            if binding is None and self._dungeon is not None and self._dungeon.active:
                return
            try:
                current = float(read_current_speed(pm, bridge, move_binding=binding)["move_speed"])
            except Exception:
                current = None
            if current is None:
                self._mark_fail("slow", "speed")
                return
            self._clear_fail("slow", "speed")
            # 仅由速度线程切换，复用本轮校验过的角色绑定，避免出招时扫描或抢锁。
            # 不接管已手动开启的加速；切图未就绪时既不恢复也不学习临时值。
            if self._dungeon_speed_change_due():
                if not self._ready_for_hold() or not self._map_id or not math.isfinite(current) or current <= 0:
                    return
                requested = self._dungeon_speed_requested()
                if requested is not None:
                    self._speed_state.learn(current)
                    value = requested
                else:
                    value = self._speed_state.restore_target() or self._speed_baseline
                    if value is None:
                        return
                try:
                    result = apply_move_speed(pm, bridge, value, move_binding=binding)
                except Exception as exc:
                    self._log("副本", f"切换加速失败，等待重试：{exc}")
                    return
                with self._state_lock:
                    self._dungeon_speed_owned = requested is not None
                    self._speed_target = requested
                    self._speed = float(result["after"])
                    self._speed_baseline = self._speed_state.walk
                self._log("副本", f"进本开启加速：{value:g}" if requested is not None else f"关闭副本加速，恢复移速：{value:g}")
                return
            with self._state_lock:
                target = self._speed_target
                if target is None:
                    self._speed_state.learn(current)
                self._speed = current
                self._speed_baseline = self._speed_state.walk
            if target is not None and self._ready_for_hold():
                if not math.isclose(current, target, rel_tol=0.0, abs_tol=0.0001):
                    try:
                        result = apply_move_speed(pm, bridge, target, move_binding=binding)
                        with self._state_lock:
                            self._speed = float(result["after"])
                        self._emit("notice", f"加速保持：游戏覆盖 {current:.4f}，已恢复 {target:.4f}")
                    except Exception as exc:
                        self._log("速度", f"加速保持失败：{exc}", level=logging.WARNING)

    def _tick_camera(self) -> None:
        pm = self._pm
        if pm is None or self._flight_reflection is None or self._camera_layout_info is None:
            return
        with self._camera_lock:
            binding = self._read_camera_cached(pm)
            if binding is None:
                return
            self._clear_fail("slow", "camera")
            with self._state_lock:
                self._camera_height = binding.height
                self._camera_distance = binding.distance
                if self._camera_baseline is None:
                    self._camera_baseline = binding.height
                if self._camera_distance_baseline is None:
                    self._camera_distance_baseline = binding.distance
                target_height = self._camera_target
                target_distance = self._camera_distance_target
            if (target_height is None and target_distance is None) or not self._ready_for_hold():
                return
            desired_height = target_height if target_height is not None else binding.height
            desired_distance = target_distance if target_distance is not None else binding.distance
            if (
                math.isclose(binding.height, desired_height, rel_tol=0.0, abs_tol=0.0001)
                and math.isclose(binding.distance, desired_distance, rel_tol=0.0, abs_tol=0.0001)
            ):
                return
            try:
                result = set_camera_view(
                    pm,
                    self._flight_reflection,
                    desired_distance,
                    desired_height,
                    camera_address=binding.address,
                )
                with self._state_lock:
                    self._camera_height = float(result["after"]["height"])
                    self._camera_distance = float(result["after"]["distance"])
                self._emit(
                    "notice",
                    f"视距/视高保持：已恢复 距{desired_distance:g} 高{desired_height:g}",
                )
            except Exception as exc:
                self._log("视距", f"视距/视高保持失败：{exc}", level=logging.WARNING)

    def _read_camera_cached(self, pm: Any) -> Any:
        binding = self._camera_binding
        if binding is not None:
            fresh = read_camera_view_at(pm, binding)
            if fresh is not None:
                self._camera_binding = fresh
                return fresh
            self._camera_binding = None
        if self._dungeon is not None and self._dungeon.active:
            return None
        with self._state_lock:
            if self._camera_scan_token is not None or self._stop.is_set() or not self._scan_guard("camera"):
                return None
            token = object()
            self._camera_scan_token = token
            reflection = self._flight_reflection
            scene = self._scene_address

        def scan() -> None:
            from memory.session import ProcessSession
            fresh = None
            try:
                with ProcessSession(self.pid) as scan_pm:
                    fresh = read_camera_binding(scan_pm, reflection)
            except Exception:
                pass
            with self._state_lock:
                if self._camera_scan_token is not token:
                    return
                self._camera_scan_token = None
                if (fresh is None or self._stop.is_set() or self._pm is not pm
                        or self._flight_reflection != reflection or self._scene_address != scene):
                    return
                self._camera_binding = fresh
            self._persist_addresses()

        threading.Thread(target=scan, name=f"xyjz-camera-scan-{self.pid}", daemon=True).start()
        return None

    def _tick_map(self) -> None:
        pm = self._pm
        if pm is None or self._task_reflection is None or self._task_layout is None:
            return
        try:
            context = self._read_map_context(pm)
        except Exception as exc:
            self._log("地图", f"当前地图读取失败：{exc}", level=logging.WARNING)
            self._map_read_failed()
            return
        if not context:
            self._map_read_failed()
            return
        self._clear_fail("slow", "map")
        self._apply_map_context(context)

    def _map_read_failed(self) -> None:
        # 过渡期内读取中断，重新累计稳定时间，避免恢复后立即开放操作。
        with self._state_lock:
            if self._phase == SessionPhase.TRANSITION:
                self._transition_until = time.monotonic() + TRANSITION_SECONDS
        self._mark_fail("slow", "map")

    def _read_map_context(self, pm: Any) -> dict[str, Any] | None:
        scene = self._scene_address
        if scene and not _valid_game_scene(pm, scene, self._task_layout):
            scene = 0
        if scene:
            context = self._read_map_component_cheap(pm, scene)
            if context:
                return context
            component = find_registered_map_component(pm, scene)
            if component:
                self._map_component_address = component
                self._map_component_class = _read_ptr(pm, component)
                context = self._read_map_component_cheap(pm, scene)
                if context:
                    self._persist_addresses()
                    return context
        if time.monotonic() >= self._map_fast_rebind_until:
            self._start_map_scan(pm, scene)
        return None

    def _start_map_scan(self, pm: Any, scene: int) -> None:
        """后台定位失效的地图绑定，主线程继续处理坐标和操作。"""
        with self._state_lock:
            if self._map_scan_token is not None or self._stop.is_set():
                return
            if not self._scan_guard("map_component" if scene else "map"):
                return
            token = object()
            self._map_scan_token = token
            original_scene = self._scene_address
            original_component = self._map_component_address
            layout = self._task_layout
            reflection = self._task_reflection
            component_class = self._map_component_class

        def scan() -> None:
            from memory.session import ProcessSession
            found_scene, component = scene, 0
            try:
                with ProcessSession(self.pid) as scan_pm:
                    if not found_scene:
                        found_scene = _find_game_scene(scan_pm, layout)
                    if found_scene:
                        component = find_map_component_by_scene(scan_pm, found_scene)
                        if not component and not scan_in_progress(scan_pm, found_scene):
                            if not component_class:
                                component_class_found = discover_class_address(
                                    scan_pm, reflection, "MapSceneDataComponent", "Sining"
                                )
                            else:
                                component_class_found = component_class
                            if component_class_found:
                                ctx = read_current_map_context(
                                    scan_pm, reflection, scene_address=found_scene,
                                    component_class=component_class_found,
                                )
                                if ctx:
                                    component = int(str(ctx.get("component_address") or "0"), 0)
            except Exception as exc:
                self._log("地图", f"后台定位失败：{exc}", level=logging.WARNING)
            with self._state_lock:
                if self._map_scan_token is not token:
                    return
                self._map_scan_token = None
                if (not found_scene or not component or self._stop.is_set()
                        or self._pm is not pm or self._scene_address != original_scene
                        or self._map_component_address != original_component):
                    return
                # 后台结果可能已经过期，主线程仍会再次校验组件与场景。
                self._scene_address = found_scene
                self._map_component_address = component
                self._map_component_class = _read_ptr(pm, component)
                self._relocate_requested = True
            self._persist_addresses()

        threading.Thread(target=scan, name=f"xyjz-map-scan-{self.pid}", daemon=True).start()

    def _find_map_component_by_scene(self, pm: Any, scene: int) -> int:
        """反查引用 GameScene 的 MapSceneDataComponent 实例（共享内核）。"""
        return find_map_component_by_scene(pm, scene)

    def _read_map_component_cheap(self, pm: Any, scene: int) -> dict[str, Any] | None:
        """用缓存地址廉价读地图上下文（共享内核）。"""
        return read_map_component_cheap(
            pm,
            scene=scene,
            component_address=self._map_component_address,
            component_class=self._map_component_class,
        )

    def _apply_map_context(self, context: dict[str, Any]) -> None:
        new_map = int(context.get("map_id") or 0)
        if not new_map:
            self._mark_fail("slow", "map")
            return
        name = str(context.get("map_name") or "")
        resource = str(context.get("resource_name") or "").strip()
        with self._state_lock:
            previous = self._last_known_map_id
            previous_resource = self._map_resource_name
            self._map_id = new_map
            self._map_name = name if name else f"地图{new_map}"
            if resource:
                self._map_resource_name = resource.lower()
            elif previous is not None and previous != new_map:
                self._map_resource_name = ""
            if self._map_resource_name != previous_resource:
                self._map_bounds = None
            if previous is not None and previous != new_map:
                self._phase = SessionPhase.TRANSITION
                self._transition_until = time.monotonic() + TRANSITION_SECONDS
                self._last_known_map_id = new_map
                self._restore.clear()
                self._death_positions.clear()
                self._camera_baseline = None
                self._camera_target = None
                self._camera_distance_baseline = None
                self._camera_distance_target = None
                self._map_bounds = None
                if self._bigmap_ui is not None:
                    # 切图后大地图组件可能已重建，丢弃缓存，等待重新识别。
                    self._bigmap_ui.invalidate()
                self._emit("notice", f"检测到切图：{previous} → {new_map}，瞬移历史已清空")
            else:
                self._last_known_map_id = new_map
            if self._phase == SessionPhase.TRANSITION and time.monotonic() >= self._transition_until:
                self._phase = SessionPhase.READY
            if self._phase in (SessionPhase.WAITING_ROLE, SessionPhase.INITIALIZING):
                self._phase = SessionPhase.READY
        if previous and previous != new_map and self._bigmap_mark_map == previous:
            self._submit("points", "清除旧地图标注", lambda: self._clear_bigmap_annotations(previous))
        # 资源名已知时立即缓存碰撞范围；未知则留到瞬移前按需读取。
        if self._map_resource_name and self._map_bounds is None:
            self._map_bounds = self._bounds_for_resource(self._map_resource_name)
        self._persist_addresses()

    @staticmethod
    def _bounds_for_resource(resource: str) -> tuple[float, float, float, float] | None:
        try:
            from tools.map_walkable import load_collision

            grid = load_collision(resource)
            ox, oz = float(grid["origin_x"]), float(grid["origin_z"])
            width = float(grid["width"]) * float(grid["cell"])
            height = float(grid["height"]) * float(grid["cell"])
            return (ox, ox + width, oz, oz + height)
        except Exception:
            return None

    def _tick_role(self) -> None:
        pm = self._pm
        if pm is None or self._task_layout is None:
            return
        try:
            scene = self._scene_address
            if scene and not _valid_game_scene(pm, scene, self._task_layout):
                scene = 0
            if not scene:
                return
            hero = _read_ptr(pm, scene + 104)
            if _read_ptr(pm, hero) != self._task_layout.unit_class:
                return
            candidate = self._read_role_candidate(pm, hero)
        except Exception:
            return
        if not candidate:
            return
        with self._state_lock:
            if self._role_candidate == candidate:
                self._role_name = candidate
            else:
                self._role_candidate = candidate
                return
        title = f"侠义九州-{candidate}-{self.pid}"
        now = time.monotonic()
        if title != self._window_title and now >= self._window_title_retry_at:
            self._window_title_retry_at = now + 5.0
            try:
                if set_window_title_for_pid(self.pid, title):
                    self._window_title = title
            except Exception as exc:
                self._log("窗口", f"PID {self.pid} 设置标题失败：{exc}", level=logging.WARNING)

    def _read_role_candidate(self, pm: Any, hero: int) -> str:
        """只读、严格校验的角色名候选（best-effort，未验证时保持“角色读取中”）。

        hero+0x70 是实机验证的 UnitName 字段（例：“张三”为虚构角色名）。
        config+0x88 与 hero+0x210 实测为空，不能作为候选来源。
        """
        name = _read_utf16(pm, _read_ptr(pm, hero + 0x70))
        return name if _valid_role_name(name) else ""

    # ── 内部：写操作 ──────────────────────────────────────────

    def _require_usable(self) -> None:
        with self._state_lock:
            phase = self._phase
        if phase in (SessionPhase.CLOSING, SessionPhase.INJECTING):
            raise RuntimeError("会话正在启动或关闭中，请稍候")
        if phase in (SessionPhase.WAITING_ROLE, SessionPhase.INITIALIZING):
            raise RuntimeError("等待进入角色，初始化完成前不可操作")
        if phase in (SessionPhase.STALE, SessionPhase.TRANSITION):
            raise RuntimeError("场景状态不稳定，暂不可操作")

    def _ready_for_hold(self) -> bool:
        with self._state_lock:
            return self._phase == SessionPhase.READY and self._map_id is not None

    def _dungeon_transition_observable(self, map_id: int) -> bool:
        """只读检查过渡中的副本；不代表可以执行游戏操作。"""
        from tools.mail_object_reader import _read

        with self._state_lock:
            if (self._phase != SessionPhase.TRANSITION or self._map_id != map_id
                    or {"map", "position"} & self._stale_fields):
                return False
            pm, bridge, scene = self._pm, self._bridge, self._scene_address
            layout, binding = self._task_layout, self._position_binding
        if pm is None or bridge is None or layout is None or not scene or binding is None:
            return False
        try:
            if not _valid_game_scene(pm, scene, layout):
                return False
            context = self._read_map_component_cheap(pm, scene)
            if not context or int(context.get("map_id") or 0) != map_id:
                return False
            if self._validate_position_binding(pm, bridge, binding) is None:
                return False
            hero = _read_ptr(pm, scene + 104)
            return bool(hero and _read(pm, hero + 127, 1) == b"\x00")
        except Exception:
            return False

    def _submit(self, resource: str, name: str, fn: Callable[[], dict[str, Any]]) -> None:
        self._ops.put((resource, name, fn))

    def _drain_ops(self) -> None:
        locks = {
            "position": self._position_lock,
            "camera": self._camera_lock,
            "speed": self._speed_lock,
            "points": self._points_lock,
            "task": self._task_lock,
        }
        while not self._stop.is_set():
            try:
                resource, name, fn = self._ops.get_nowait()
            except queue.Empty:
                return
            lock = locks[resource]
            try:
                with lock:
                    result = fn()
            except Exception as exc:
                self.events.put(("result", {"ok": False, "action": name, "message": str(exc)}))
                continue
            self.events.put(
                ("result", {"ok": True, "action": name, "detail": result, "message": self._summary(name, result)})
            )

    def _teleport_binding(self) -> HeroMoveBinding | None:
        """获取瞬移用的有效移动绑定：校验缓存，失效则绕过冷却立即重解析。

        换地图后旧 HeroMoveControlManager 可能被销毁重建，缓存 binding 会指向
        已释放地址；主动瞬移前强制校验一次，避免写到旧场景对象。缓存仍有效时
        直接复用，不触发全量扫描。
        """
        pm, bridge = self._pm, self._bridge
        if pm is None or bridge is None or self._hero_move_manager_class == 0:
            return None
        binding = self._position_binding
        if binding is not None:
            fresh = self._validate_position_binding(pm, bridge, binding)
            if fresh is not None:
                self._position_binding = fresh
                return fresh
            self._position_binding = None
        try:
            from tools.live_movement import resolve_hero_move_binding

            fresh = resolve_hero_move_binding(pm, bridge)
            self._position_binding = fresh
            self._persist_addresses()
            return fresh
        except Exception:
            return None

    def _do_forward(self, distance: float) -> dict[str, Any]:
        result = drift_forward(
            self._pm,
            self._bridge,
            self._task_reflection,
            distance,
            scene_address=self._scene_address,
            move_binding=self._teleport_binding(),
        )
        self._record_teleport(result)
        return result

    def _do_npc(self, point_id: int) -> dict[str, Any]:
        if self._catalog is None:
            self._catalog = load_npc_catalog()
        with self._state_lock:
            map_id = self._map_id
        if not map_id:
            raise RuntimeError("当前地图未知")
        point = self._catalog.find(map_id, point_id)
        if point is None:
            raise RuntimeError("当前地图不存在该 NPC 点位")
        target = self._npc_stand_position(point.position)
        result = teleport_to_coordinates(
            self._pm,
            self._bridge,
            self._task_reflection,
            target,
            scene_address=self._scene_address,
            move_binding=self._teleport_binding(),
        )
        self._record_teleport(result)
        result = dict(result)
        result["npc"] = point.name
        result["point_id"] = point.point_id
        return result

    def _npc_stand_position(
        self, npc_position: tuple[float, float, float]
    ) -> tuple[float, float, float]:
        """NPC 配置坐标是 NPC 自身站位，直接瞬移会和 NPC 碰撞体重叠或落在网格外。

        往玩家当前方向退 2 米；碰撞网格与本地坐标同坐标系时再夹到网格内，
        保证落在可行走的平地上。
        """
        x, y, z = (float(value) for value in npc_position)
        with self._state_lock:
            current = self._last_position
        if current is not None:
            dx = float(current[0]) - x
            dz = float(current[2]) - z
            distance = math.hypot(dx, dz)
            if distance > 0.5:
                offset = min(2.0, distance)
                x += dx / distance * offset
                z += dz / distance * offset
        bounds = self._usable_map_bounds()
        if bounds is not None:
            x_min, x_max, z_min, z_max = bounds
            inset = 1.0
            x = min(max(x, x_min + inset), x_max - inset)
            z = min(max(z, z_min + inset), z_max - inset)
        return (x, y, z)

    def _do_capture_flight_point(self, name: str) -> dict[str, Any]:
        """读取当前地图/Transform 并保存自定义飞行点（worker 线程）。"""
        from tools.custom_flight_points import capture_and_save_flight_point

        if self._pm is None or self._bridge is None:
            raise RuntimeError("会话尚未就绪，不能记录飞行点")
        return capture_and_save_flight_point(
            self._pm,
            self._bridge,
            name,
            scene_address=self._scene_address,
        )

    def _do_restore(self) -> dict[str, Any]:
        with self._state_lock:
            if not self._restore:
                raise RuntimeError("还没有可复原的起点；请先执行一次瞬移")
            target = self._restore.pop()
        try:
            result = teleport_to_coordinates(
                self._pm,
                self._bridge,
                self._task_reflection,
                target,
                scene_address=self._scene_address,
                move_binding=self._teleport_binding(),
            )
        except Exception:
            with self._state_lock:
                self._restore.append(target)
            raise
        if result.get("status") != "success":
            with self._state_lock:
                self._restore.append(target)
            raise RuntimeError(f"复原未到位，目标 {target}，实际 {result.get('after')}，误差 {result.get('error_to_target')}，记录已保留")
        with self._state_lock:
            self._last_teleport_at = time.monotonic()
            result["history_depth"] = len(self._restore)
        return result

    def _record_teleport(self, result: dict[str, Any]) -> None:
        if result.get("status") not in ("success", "check_position"):
            return
        before = result.get("before")
        if not isinstance(before, (list, tuple)) or len(before) != 3:
            return
        point = tuple(float(value) for value in before)
        if not all(math.isfinite(value) for value in point):
            return
        with self._state_lock:
            self._restore.append(point)
            self._last_teleport_at = time.monotonic()
    def _do_set_camera(self, height: float) -> dict[str, Any]:
        pm = self._pm
        if pm is None or self._flight_reflection is None:
            raise RuntimeError("镜头读取尚未就绪")
        binding = self._read_camera_cached(pm)
        if binding is None:
            raise RuntimeError("当前镜头对象未就绪")
        result = set_camera_height_only(pm, self._flight_reflection, height, camera_address=binding.address)
        with self._state_lock:
            self._camera_target = height
            self._camera_height = float(result["after"]["height"])
        return result

    def _do_reset_camera(self) -> dict[str, Any]:
        with self._state_lock:
            baseline = self._camera_baseline
            self._camera_target = None
        if baseline is None:
            raise RuntimeError("尚未捕获当前场景原始视高；请先完成初始化")
        pm = self._pm
        if pm is None or self._flight_reflection is None:
            raise RuntimeError("镜头读取尚未就绪")
        binding = self._read_camera_cached(pm)
        if binding is None:
            raise RuntimeError("当前镜头对象未就绪")
        result = set_camera_height_only(pm, self._flight_reflection, baseline, camera_address=binding.address)
        with self._state_lock:
            self._camera_height = float(result["after"]["height"])
        return result

    def _do_set_camera_view(self, distance: float, height: float) -> dict[str, Any]:
        pm = self._pm
        if pm is None or self._flight_reflection is None:
            raise RuntimeError("镜头读取尚未就绪")
        binding = self._read_camera_cached(pm)
        if binding is None:
            raise RuntimeError("当前镜头对象未就绪")
        result = set_camera_view(
            pm,
            self._flight_reflection,
            distance,
            height,
            camera_address=binding.address,
        )
        with self._state_lock:
            self._camera_distance_target = distance
            self._camera_target = height
            self._camera_distance = float(result["after"]["distance"])
            self._camera_height = float(result["after"]["height"])
        return result

    def _do_reset_camera_view(self) -> dict[str, Any]:
        with self._state_lock:
            distance_baseline = self._camera_distance_baseline
            height_baseline = self._camera_baseline
            self._camera_distance_target = None
            self._camera_target = None
        if distance_baseline is None or height_baseline is None:
            raise RuntimeError("尚未捕获当前场景原始视距/视高；请先完成初始化")
        pm = self._pm
        if pm is None or self._flight_reflection is None:
            raise RuntimeError("镜头读取尚未就绪")
        binding = self._read_camera_cached(pm)
        if binding is None:
            raise RuntimeError("当前镜头对象未就绪")
        result = set_camera_view(
            pm,
            self._flight_reflection,
            distance_baseline,
            height_baseline,
            camera_address=binding.address,
        )
        with self._state_lock:
            self._camera_distance = float(result["after"]["distance"])
            self._camera_height = float(result["after"]["height"])
        return result

    def _do_set_speed(self, speed: float) -> dict[str, Any]:
        pm, bridge = self._pm, self._bridge
        if pm is None or bridge is None:
            raise RuntimeError("速度链路尚未就绪")
        # 已定位的角色绑定先验证后复用，避免切图后再次扫描漏掉当前分片。
        binding = self._teleport_binding() if self._position_binding is not None else None
        kwargs = {"move_binding": binding} if binding is not None else {}
        try:
            current = float(read_current_speed(pm, bridge, **kwargs)["move_speed"])
        except Exception as exc:
            raise RuntimeError(f"读取当前移速失败：{exc}") from exc
        if not math.isfinite(current) or current <= 0:
            raise RuntimeError("当前移速无效，未开启加速")
        with self._state_lock:
            starting = self._speed_target is None
            if starting:
                self._speed_state.learn(current)
        if binding is not None:
            binding = self._validate_position_binding(pm, bridge, binding)
            if binding is None:
                self._position_binding = None
                raise RuntimeError("角色移动控制器已变化，请等待场景稳定后重试")
            kwargs = {"move_binding": binding}
        result = apply_move_speed(pm, bridge, speed, **kwargs)
        with self._state_lock:
            self._speed_target = speed
            self._dungeon_speed_owned = False
            self._speed = float(result["after"])
            self._speed_baseline = self._speed_state.walk
        return result

    def _do_reset_speed(self) -> dict[str, Any]:
        pm, bridge = self._pm, self._bridge
        if pm is None or bridge is None:
            raise RuntimeError("速度链路尚未就绪")
        with self._state_lock:
            baseline = self._speed_state.restore_target() or self._speed_baseline
        if baseline is None:
            raise RuntimeError("尚未学习到原始移速；请先移动一次")
        result = apply_move_speed(pm, bridge, baseline)
        with self._state_lock:
            self._speed_target = None
            self._dungeon_speed_owned = False
            self._speed = float(result["after"])
        return result

    def _summary(self, name: str, result: dict[str, Any]) -> str:
        if name == "大地图标注":
            labels = {"all": ("怪物簇、矿点或门点", None), "monster": ("怪物族", "monster"),
                      "mineral": ("矿点", "mineral"), "gates": ("门点", "gate"),
                      "green_gate": ("绿门", "green_gate"),
                      "blue_gate": ("蓝门", "blue_gate"), "other_gate": ("其他门", "other_gate")}
            selected = list(result.get("categories") or ())
            if result.get("empty"):
                if selected and "all" not in selected:
                    detail = "、".join(labels[key][0] for key in selected)
                    return f"当前地图没有已采集的{detail}"
                return "当前地图没有已采集的怪物簇、矿点或门点"
            if selected and "all" not in selected:
                counts = "、".join(
                    f"{labels[key][0]} {result.get(labels[key][1], 0)}" for key in selected)
            else:
                counts = (f"怪物簇 {result.get('monster', 0)}、矿点 {result.get('mineral', 0)}、"
                          f"绿门 {result.get('green_gate', 0)}、蓝门 {result.get('blue_gate', 0)}")
                if result.get("other_gate"):
                    counts += f"、其他门 {result['other_gate']}"
            omitted = int(result.get("omitted") or 0)
            return f"已标注：{counts}" + (f"（另有 {omitted} 个超过显示上限）" if omitted else "")
        if name in ("清除地图标注", "清除旧地图标注"):
            return "已清除采集点标注" if result.get("cleared") else "没有需要清除的采集点标注"
        if name == "大地图瞬移" and result.get("height_source"):
            return (f"飞行完成，高度 {result.get('target_height'):.2f}，来源：{result['height_source']}；"
                    f"起点已记录（剩余 {self._restore_depth()} 步）")
        if name in ("向前瞬移", "NPC瞬移", "坐标瞬移", "大地图瞬移"):
            return (
                f"位移 {result.get('distance_moved')}，误差 {result.get('error_to_target')}，"
                f"起点已记录（剩余 {self._restore_depth()} 步）"
            )
        if name == "记录飞行点":
            operation = result.get("action") or "added"
            action_text = "已更新" if operation == "updated" else "已添加"
            return (
                f"{action_text}飞行点“{result.get('name')}”："
                f"{result.get('map_name') or result.get('map_id')}，"
                f"当前地图共 {result.get('map_point_count', 0)} 个"
            )
        if name == "恢复上一步":
            return (f"已恢复至 {result.get('after')}，位移 {result.get('distance_moved')} 米，"
                    f"误差 {result.get('error_to_target')} 米，剩余可回退 {result.get('history_depth', 0)} 步")
        if name == "应用视高":
            return f"视高 {result.get('after', {}).get('height')}（只写高度）"
        if name == "重置视高":
            return f"已恢复原始视高 {result.get('after', {}).get('height')}"
        if name == "应用视距":
            after = result.get("after", {}) or {}
            return f"视距 {after.get('distance')} / 视高 {after.get('height')}"
        if name == "复原视距":
            after = result.get("after", {}) or {}
            return f"已恢复原始视距 {after.get('distance')} / 视高 {after.get('height')}"
        if name == "应用速度":
            return f"速度 {result.get('after')}"
        if name == "重置速度":
            return f"已恢复原始移速 {result.get('after')}"
        if name == "读取任务":
            return (
                f"已接任务 {len(result.get('rows') or [])} 个，"
                f"服务端可接 {len(result.get('can_get') or [])} 个"
            )
        return str(result)

    def _restore_depth(self) -> int:
        with self._state_lock:
            return len(self._restore)

    # ── 内部：杂项 ────────────────────────────────────────────

    def _game_base(self) -> int:
        info = self._bridge_info
        if info is None:
            return 0
        try:
            return int(getattr(info, "game_assembly_base", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def _scan_guard(self, group: str = "global") -> bool:
        """按组限速全进程扫描；首次注入时各组互不阻塞，避免相机占坑拖慢地图。"""
        now = time.monotonic()
        with self._state_lock:
            if now - self._last_full_scan.get(group, 0.0) >= SCAN_COOLDOWN:
                self._last_full_scan[group] = now
                return True
            return False

    def _mark_fail(self, group: str, field: str) -> None:
        with self._state_lock:
            self._fail_streak[group] = self._fail_streak.get(group, 0) + 1
            self._stale_fields = frozenset(set(self._stale_fields) | {field})

    def _clear_fail(self, group: str, field: str) -> None:
        with self._state_lock:
            self._fail_streak[group] = 0
            self._stale_fields = frozenset(set(self._stale_fields) - {field})

    def _emit(self, kind: str, payload: Any) -> None:
        self.events.put((kind, payload))

    def _emit_state_locked(self) -> None:
        try:
            self.events.put(("state", self.snapshot()))
        except Exception as exc:
            # 状态快照失败会让面板永远停在旧相位；必须留证据而不是静默吞掉。
            message = f"{type(exc).__name__}: {exc}"
            if message != self._state_emit_error:
                self._state_emit_error = message
                disk_log_exception("状态快照", exc)

    def _log(self, tag: str, message: str, *, level: int = logging.INFO) -> None:
        disk_log(tag, message, level=level)
        if tag in ("每日任务", "远程操作", "双击寻路"):
            self._emit("task_log", {"tag": tag, "message": str(message)})


class SessionRegistry:
    """按游戏 PID 隔离的正式会话注册中心。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[int, FeatureSession] = {}

    def get(self, pid: int) -> FeatureSession | None:
        with self._lock:
            return self._sessions.get(int(pid))

    def add(self, session: FeatureSession) -> FeatureSession:
        with self._lock:
            existing = self._sessions.get(session.pid)
            if existing is not None:
                return existing
            self._sessions[session.pid] = session
            return session

    def remove(self, pid: int) -> None:
        with self._lock:
            self._sessions.pop(int(pid), None)

    def all(self) -> list[FeatureSession]:
        with self._lock:
            return list(self._sessions.values())

    def pids(self) -> list[int]:
        with self._lock:
            return list(self._sessions.keys())

    def clear(self) -> None:
        with self._lock:
            self._sessions.clear()
