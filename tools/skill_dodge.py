# -*- coding: utf-8 -*-
"""Boss/精英技能范围躲避（只读内存 + ``StartMoveByPoint`` 走位）。

实战机制（流光炎魔熊，2026-11-16 采集）：

- BOSS 开始前摇时，地图上出现技能范围特效（``FX_221112_attackNN``）；
- 范围形状/半径来自技能表 ``shape_params``：
  ``511132`` 扇形半径 6m、``511133`` 米字半径 6m、``511134`` 圆形半径 4m；
- 站在范围里会持续掉血，必须走出去。

反应速度是这套逻辑的关键：红圈出现后必须在几百毫秒内停止攻击并走位，
不能等到下一次自动打怪循环（旧版 0.9~2 秒才响应，技能已经放完）。

两条触发路径：

- ``USkillComponent.CacheSkillStartMessage``（技能开始消息）：BOSS 一开始
  读条就注册范围，并带上 ``hit_time`` 用于多技能连放时的优先级；
- ``UEffectComponent`` 地面特效：兜底，按技能表 ``shape_params`` 还原真实
  形状（矩形按宽度横向逃，圆形/扇形按半径径向逃）。

因此本模块提供两种驱动方式：

1. :meth:`SkillDodge.tick`：同步扫描一次（单测/一次性调用）；
2. :meth:`SkillDodge.start` + :meth:`SkillDodge.update_context`：独立高频
   看门线程（``WATCH_INTERVAL`` 0.08s）扫描 BOSS，发现范围立即
   「清攻击目标 → 下发一次走位 → 持续回读坐标直到走出」，自动打怪主循环
   只负责喂玩家/怪物上下文并在 :attr:`active` 为真时停止攻击。

``active`` 为真时主循环不要再选怪/攻击；走位由看门线程负责。
"""
from __future__ import annotations

import json
import math
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from tools import aimed_skill_geometry as aimed
from tools import live_combat
from tools.dodge_routes import JOIN_DISTANCE, ArenaRoutes, Escape, Point, choose_escape, distance_to_leg, read_route
from tools.elite_guard import has_horizontal
from tools.skill_catalog import token_candidates

# 看门线程扫描间隔：红圈出现到开始走位的上限约等于这个值。
WATCH_INTERVAL = 0.08
# 走位目标：走到「边界 + MARGIN」的落点；实际走出 EXIT_MARGIN 就停（见下）。
# 两者分开是为了不贴着红圈边缘刹停，也不会多跑一大段。
MARGIN = 1.2
# 判断「范围是否覆盖角色」的容差：坐标有轻微滞后，给 0.3m 余量。
# 超过 ``半径 + INSIDE_TOLERANCE`` 就认为没踩到，绝不走位。
INSIDE_TOLERANCE = 0.3
MIN_RADIUS = 3.0
MAX_RADIUS = 20.0
RADIUS_INDEX = 1
# 地面红圈 ``FX_RangeBomb_YuJing_N`` 的 N 是特效资源编号（1~14 共用同一套
# 预警资产，不是米）：112 个「脚下炸弹」Buff 分别用 11/13 两套图。
# 未知预警保留保守兜底。秦啸天狂暴后的持续掉血不能用来反推炸弹半径。
WARNING_RADIUS = 6.0
# 奇遇宝藏 20:31:14 脚下圈的屏幕横径约为 20:31:24 六米大圈的一半，
# 取 3.5m 估计，另加出圈和收步余量。仅绑定已识别技能，不按资源名猜。
SKILL_RADIUS_ESTIMATES = {512133: 3.0, 690123: 3.5}
ZONE_TTL = 12.0
# 特效单位被回收后，仍按最后一次读到的中心继续躲这么久（秒）。
ZONE_HOLD_SECONDS = 5.0
# 地面红圈连续这么久读不到特效就当作已落地，立即停止躲避。
# 给 0.3s 是为了躲过偶发的单帧读取失败。
WARNING_GONE_SECONDS = 0.3
# 大圈特效回收后只给一个短读取抖动窗口，避免单帧丢读又把角色拉远。
EFFECT_GONE_GRACE = 0.15
# 除 BOSS/精英外，还扫描这个距离内的单位（「实体炸弹」等特殊实体挂红圈）。
ENTITY_SCAN_RADIUS = 30.0
# 单轮最多扫描的单位数，避免人多时每 0.08s 读几十个特效字典。
ENTITY_SCAN_LIMIT = 24
# 旧离线单位表没有这个实战名称（runtime/reports/unit_config_names.json）。
# 只用于决定扫描哪个怪物，具体技能仍由实时动作/技能消息识别。
CAST_SCAN_BOSS_NAMES = frozenset({"“夜摘星”范亮极"})
# 技能特效一直读不到世界坐标时，等这么久后按施法者位置兜底。
CENTER_FALLBACK_SECONDS = 0.25
# 看门线程自己重读地图单位的间隔（及时发现新刷出的炸弹/机关）。
# 躲避中也要刷新：连放时第二个炸弹是新单位。
CONTEXT_REFRESH_SECONDS = 0.25
# 未识别技能的地面特效：只要世界坐标离玩家这么近，就当伤害圈处理。
GENERIC_TRIGGER_RADIUS = 10.0
GENERIC_ZONE_RADIUS = 10.0
# 持续走位：角色每 0.08s 只需移动这么多（米）就算在走，不再重复下指令。
WALK_PROGRESS = 0.02
# 刚下发走位后给游戏起步/转向的时间，期间不要重复下发。
WALK_GRACE = 0.25
# 尚未观察到起步时，每个扫描周期允许重试，模拟持续牵引；
# 起步后沿用较长宽限，避免重复指令打断正在进行的移动。
WALK_START_RETRY = 0.08
# 走位指令不是持续移动：实测约 0.5s 后 manager 会自己停下（active=0）。
# 读不到 active 时退回这个定时续发。
WALK_REISSUE = 0.35
# 到拐角附近就衔接下一段；直线路点已经合并，不在长直道上反复转向。
ARENA_CORNER_REACH = 0.15
ARENA_STALL_SECONDS = 0.45
# 已经实际起步后，约三个扫描间隔内仍没有明显位移就换方向。
# 起步前的攻击动作锁不按碰撞处理；实际响应仍受扫描与游戏调度延迟影响。
OBSTACLE_CHECK_SECONDS = 0.24
OBSTACLE_PROGRESS = 0.15
# 出圈余量：离开边界这么多米就算安全。太大就会出现「红圈已经走出来了
# 还在向前走」，太小又会贴着边缘停下（实机反馈过「差一点点」）。
EXIT_MARGIN = 0.6
# 已确认是狂化/溅射的全屏伤害，不触发走位；副本和范围挂机共用。
IGNORE_DODGE_SKILLS = frozenset({512135, 690125})
BOSS_LARGE_CIRCLES = frozenset({512134, 690124})
# 矩形技能横向逃出时，在宽度边缘外再留的余量（米）。
RECT_MARGIN = 1.0

# HeroMoveControlManager 字段（运行时反射 + 实机验证，2026-11-16）。
MOVE_ACTIVE_OFFSET = 16
MOVE_ATTACK_TARGET_OFFSET = 112
MOVE_CAN_MOVE_OFFSET = 44
MOVE_STATE_OFFSET = 20


def zone_radius(shape_params: Any) -> float | None:
    """从技能 ``shape_params`` 取范围半径；取不到或越界返回 ``None``。

    已校准：``(99, 6, 45, 0)`` → 6，``(99, 6, 1, 8, 45, 0)`` → 6，
    ``(99, 4, 0)`` → 4。普通攻击/自身 Buff 没有形状参数，返回 ``None``。
    """
    try:
        params = [int(value) for value in shape_params or ()]
    except (TypeError, ValueError):
        return None
    if len(params) <= RADIUS_INDEX:
        return None
    radius = float(params[RADIUS_INDEX])
    if not MIN_RADIUS <= radius <= MAX_RADIUS:
        return None
    return radius


def classify_shape(shape_params: Any) -> tuple[str, float, float]:
    """技能形状 → ``(kind, length, width)``。

    已用技能表全量统计确认：圆形 ``(99,R,0)``、扇形 ``(99,R,角,0)``、
    半圆 ``(99,R,90,0)``、米字 ``(99,R,1,N,角,0)``、矩形 ``(99,长,宽,1,0,0)``。
    矩形必须单独处理：沿长轴逃要跑 8m，横向逃只要 1m。
    """
    try:
        params = [int(value) for value in shape_params or ()]
    except (TypeError, ValueError):
        return "circle", 0.0, 0.0
    if len(params) <= RADIUS_INDEX:
        return "circle", 0.0, 0.0
    length = float(params[RADIUS_INDEX])
    if len(params) >= 6 and params[3] == 1 and params[4] == 0 and params[5] == 0 and params[2] >= 2:
        return "rect", length, float(params[2])
    if len(params) >= 5 and params[2] == 1 and params[4] != 0:
        return "mystar", length, 0.0
    if len(params) >= 4 and params[2] >= 2 and params[3] == 0:
        # 扇形/半圆：顶点在施法者身上，圈心不能取目标位置。
        return "fan", length, float(params[2])
    return "circle", length, 0.0


def escape_target(
    player: tuple[float, float, float] | list[float],
    center: Any,
    radius: float,
    *,
    margin: float = MARGIN,
    fallback: Any = None,
) -> tuple[float, float, float] | None:
    """返回「中心 → 玩家」方向上、距中心 ``radius + margin`` 的落点。"""
    if not center or len(center) < 3 or not player or len(player) < 3:
        return None
    try:
        px, pz = float(player[0]), float(player[2])
        cx, cz = float(center[0]), float(center[2])
    except (TypeError, ValueError):
        return None
    dx, dz = px - cx, pz - cz
    length = math.hypot(dx, dz)
    if length < 0.1:
        # 中心压在脚下：用「中心 → 来源」的反方向兜底。
        if fallback and len(fallback) >= 3:
            dx = px - float(fallback[0])
            dz = pz - float(fallback[2])
            length = math.hypot(dx, dz)
        if length < 0.1:
            dx, dz, length = 1.0, 0.0, 1.0
    distance = radius + margin
    return (
        cx + dx / length * distance,
        float(player[1]),
        cz + dz / length * distance,
    )


def _parse_entities(
    entities: Any,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """复用共享快照解析缓存，避免挂机/副本/躲避重复 json.loads。"""
    return live_combat.parsed_entities(entities)


def _address_of(fields: dict[str, Any]) -> int:
    try:
        return int(str(fields.get("unit_address") or "0"), 0)
    except (TypeError, ValueError):
        return 0


@dataclass
class ArenaWalk:
    escape: Escape
    progress: Point
    progress_at: float
    leg: int = 1

    @property
    def target(self) -> Point:
        return self.escape.path[self.leg]


class SkillDodge:
    """技能范围躲避内核。

    自动打怪循环调用 :meth:`start` 启动看门线程，每个循环用
    :meth:`update_context` 更新玩家/BOSS 上下文；看门线程发现红圈后会
    立即停止攻击并走位，主循环读到 :attr:`active` 为真时不要再攻击。

    ``read_only=True`` 时只做识别/覆盖判断并输出日志，不暂停攻击、不走位，
    供探针等只读监听复用同一套识别结果。
    """

    # 首次读到某单位的技能开始消息时是否只记录基线。躲避模式需要，
    # 只读探针需要立刻拿到第一个技能，因此可以关闭。
    PRIME_CAST_BASELINE = True

    def __init__(
        self,
        catalog: Any,
        log: Callable[[str], None] | None = None,
        *,
        teleport_escape: Callable[..., Any] | None = None,
        path_move: Callable[..., Any] | None = None,
    ) -> None:
        self.catalog = catalog
        self._fan_liang_skills = aimed.resolve_fan_liang_skills(catalog)
        self._aimed_skills = {
            skill_id for key in ("fan", "rect")
            if (skill_id := int(self._fan_liang_skills.get(key) or 0)) > 0
        }
        self._teleport_escape = teleport_escape
        self._path_move = path_move
        self._log = log or (lambda _message: None)
        # 只读识别模式：只报告技能和覆盖结果，不暂停攻击、不走位。
        self.read_only = False
        self._recent_recognition: dict[tuple[int, int], float] = {}
        self._lock = threading.RLock()
        # 走位互斥锁：躲避走位期间自动打怪主循环不能同时下发寻路/攻击，
        # 否则两个移动指令互相覆盖，表现就是「走一下停一下」。
        self.move_lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._refresh_thread: threading.Thread | None = None
        self._stop_event: threading.Event | None = None
        self._pm: Any = None
        self._bridge: Any = None
        self._scene = 0
        self._hero = 0
        self._player: tuple[float, float, float] | None = None
        self._units: list[tuple[int, Any]] = []
        self._layout: Any = None
        self._unit_component = 0
        self._task_component = 0
        self._manager = 0
        self._transform = 0
        self._anim_reader: Any = None
        self._anim_pid = 0
        self._cast_reader: Any = None
        self._cast_pid = 0
        self._cast_primed: set[int] = set()
        # BOSS 出招动作：比地面特效更早，是识别技能的实时信号。
        self._anim_seen: dict[int, tuple[str, int, int]] = {}
        # 已快进过的攻击动作（wait_info 地址 + 起始时间），避免重复写。
        self._broken_wait: tuple[int, int] | None = None
        # 上次清 AnimTypeState 的时间：游戏会改回去，按时间节流重复写。
        self._state_reset_at = 0.0
        self._hero_unit_id = 0
        self._hero_unit_id_at = 0
        # 当前躲避合并方向：多圈重叠时保持不变，避免来回拉扯。
        self._walk_dir: tuple[float, float] | None = None
        # 上次出圈方向仅供状态记录，下一招重新选路。
        self._last_dir: tuple[float, float] | None = None
        self._walk_owner: Any = None
        # 只有精英模式为「攻击+躲技能」时才启用看门线程。
        self._enabled = False
        # 主循环高频读取的轻量标志，避免为了判断状态去抢锁。
        self.active = False
        # BOSS 正在放危险技能：自动打怪这期间不要出手，避免攻击动作锁住走位。
        self.casting = False
        self._casting_until = 0.0
        self._slow_log_at = 0.0
        self.reset()

    def reset(self) -> None:
        # 直接换新字典：停止/切模式可能发生在看门线程走位途中，不能阻塞 UI。
        self._seen = {}
        self._zones = {}
        self._last_error_at = 0.0
        self._dead_logged = False
        self._positions_by_id = {}
        self._boss_positions: list[Any] = []
        self._boss_origins: list[tuple[Any, Any]] = []
        self._select_cache: dict[int, int] = {}
        self._boss_addresses: set[int] = set()
        self._boss_configs: dict[int, int] = {}
        self._cast_primed = set()
        self._cast_reader = None
        self._cast_pid = 0
        self._anim_reader = None
        self._anim_pid = 0
        self._walk_dir = None
        self._last_dir = None
        self._walk_owner = None
        self._anim_seen = {}
        self._recent_recognition = {}
        self._broken_wait = None
        self._state_reset_at = 0.0
        self.active = False
        self.casting = False
        self._casting_until = 0.0
        self._slow_log_at = 0.0
        self._arena = ArenaRoutes()
        self._arena_walk: ArenaWalk | None = None
        self._caster_pose_reader = aimed.CasterPoseReader()
        self._arena_key = None
        self._arena_probe_after = 0.0
        self._arena_fallback_logged = False
        self._arena_blocked: list[tuple[tuple[float, float], tuple[float, float], float]] = []

    # ── 看门线程 ──────────────────────────────────────────────

    def start(self, stop_event: threading.Event) -> None:
        """启动扫描线程和单位刷新线程；``stop_event`` 由调用方持有。"""
        thread = self._thread
        if thread is not None and thread.is_alive() and self._stop_event is None:
            # 上一轮已请求退出：等它真正结束再决定复用还是新建。
            thread.join(timeout=WATCH_INTERVAL * 3)
        self._stop_event = stop_event
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._watch_loop,
                name="xyjz-skill-dodge",
                daemon=True,
            )
            self._thread.start()
        if self._refresh_thread is None or not self._refresh_thread.is_alive():
            # 单位列表刷新单独一个线程：全量读单位字典会拖慢 0.08s 扫描周期。
            self._refresh_thread = threading.Thread(
                target=self._refresh_loop,
                name="xyjz-skill-entities",
                daemon=True,
            )
            self._refresh_thread.start()

    def stop(self) -> None:
        """请求看门线程退出（最多 0.1s 内结束）。"""
        self._stop_event = None
        self.active = False

    def set_enabled(self, enabled: bool) -> None:
        """切换是否响应红圈（非「攻击+躲技能」模式时关闭）。"""
        self._enabled = bool(enabled)
        if not self._enabled:
            self._zones = {}
            self._arena_walk = None
            self._walk_owner = None
            self._walk_dir = None
            self.active = False
            self.casting = False
            self._casting_until = 0.0

    def update_context(
        self,
        pm: Any,
        bridge: Any,
        player: tuple[float, float, float] | list[float],
        entities: Any,
        *,
        scene_address: int = 0,
        hero: int = 0,
        layout: Any = None,
        unit_component: int = 0,
        task_component: int = 0,
    ) -> None:
        """由自动打怪主循环喂入最新的玩家坐标与需要扫描的单位地址。

        除了 BOSS/精英，还要扫附近的特殊实体：地面红圈
        ``FX_RangeBomb_YuJing_N`` 实际挂在独立单位「实体炸弹」上，
        只扫 BOSS 会完全看不到大红圈。

        同时保存场景/组件/layout，让看门线程能自己刷新单位列表：
        新刷出来的「实体炸弹」不必等下一次主循环（旧版会晚 1~2 秒）。
        """
        with self._lock:
            self._pm = pm
            self._bridge = bridge
            scene = int(scene_address or 0)
            if scene and scene != self._scene:
                # 切图后单位地址全部失效：技能消息缓存必须重建。
                self._cast_reader = None
                self._cast_pid = 0
                self._cast_primed = set()
                self._anim_reader = None
                self._anim_pid = 0
                self._anim_seen = {}
            arena_key = (pm, scene, hero, unit_component)
            if self._arena_key != arena_key:
                self._arena = ArenaRoutes()
                self._arena_walk = None
                self._caster_pose_reader = aimed.CasterPoseReader()
                self._arena_key = arena_key
                self._arena_probe_after = 0.0
                self._arena_fallback_logged = False
                self._arena_blocked.clear()
            self._scene = scene
            self._hero = int(hero or 0)
            self._layout = layout
            self._unit_component = int(unit_component or 0)
            self._task_component = int(task_component or 0)
            self._player = (
                tuple(float(value) for value in player[:3])
                if player and len(player) >= 3
                else None
            )
            self._units, self._positions_by_id = self._collect_units(player, entities)
            # 已登记但未覆盖角色的预警仍保留用于路径避让，不代表正在躲避。

    def _refresh_entities(self, pm: Any) -> None:
        """重读地图单位，及时发现刚刷出的炸弹/机关（由刷新线程调用）。"""
        layout = self._layout
        if layout is None or not self._unit_component:
            return
        try:
            from tools.task_live_reader import read_bound_task_state

            snapshot = read_bound_task_state(
                pm,
                layout,
                scene=self._scene,
                unit_component=self._unit_component,
                task_component=self._task_component,
            )
        except Exception:  # noqa: BLE001
            return
        if snapshot is None:
            return
        player = self._player
        if not player:
            return
        units, positions = self._collect_units(player, snapshot.entities)
        with self._lock:
            self._units = units
            self._positions_by_id = positions

    def _collect_units(
        self,
        player: tuple[float, float, float] | list[float],
        entities: Any,
    ) -> tuple[list[tuple[int, Any]], dict[int, Any]]:
        """BOSS/精英不限距离；其它实体只取身边 ``ENTITY_SCAN_RADIUS`` 内。

        同时返回 ``unit_id → position``：地面红圈的 owner 是单位 ID，
        用它才能找到「实体炸弹」脚下的真实圈心。
        """
        bosses: list[tuple[int, Any]] = []
        configs: dict[int, int] = {}
        origins: list[tuple[Any, Any]] = []
        nearby: list[tuple[float, int, Any]] = []
        positions: dict[int, Any] = {}
        for row, fields in _parse_entities(entities):
            unit_id = int(fields.get("unit_id") or 0)
            if unit_id:
                positions[unit_id] = fields.get("position")
            if fields.get("is_dead"):
                continue
            unit_type = int(fields.get("unit_type") or 0)
            config_type = int(fields.get("config_type") or 0)
            config_id = int(fields.get("config_id") or 0)
            if config_type == 3 and self._is_boss(
                config_id,
                action_id=fields.get("unit_action_id"),
                names=(row.get("name"), fields.get("unit_name"), fields.get("config_name")),
            ):
                address = _address_of(fields)
                if address:
                    bosses.append((address, fields.get("position")))
                    configs[address] = config_id
                    position = fields.get("position")
                    if has_horizontal(position):
                        try:
                            from tools.monster_points import points_for
                            points = points_for(config_id)
                            point = min(points, key=lambda p: math.hypot(float(position[0]) - float(p["position"][0]), float(position[2]) - float(p["position"][2])), default=None)
                            if point and live_combat.unit_distance(position, point["position"]) <= 30.0:
                                origins.append((position, point["position"]))
                        except (OSError, ValueError, TypeError):
                            pass
                continue
            if config_type == 1 or unit_type == 1000:
                # 玩家/其他角色的技能特效不该触发躲避（避免误判）。
                continue
            address = _address_of(fields)
            if not address:
                continue
            distance = live_combat.unit_distance(player, fields.get("position"))
            if distance is None or distance > ENTITY_SCAN_RADIUS:
                continue
            nearby.append((distance, address, fields.get("position")))
        nearby.sort(key=lambda item: item[0])
        units = bosses + [(address, position) for _d, address, position in nearby]
        # 技能开始消息只读 BOSS/精英：普通单位没有 USkillComponent，
        # 每 0.08s 去扫一次子组件会白白拖慢扫描。
        self._boss_configs = configs
        self._boss_addresses = set(configs)
        self._boss_positions = [
            position for _address, position in bosses if has_horizontal(position)
        ]
        self._boss_origins = origins
        return units[:ENTITY_SCAN_LIMIT], positions

    def update_player(
        self,
        pm: Any,
        bridge: Any,
    ) -> None:
        """躲技能期间只刷新角色坐标（主循环此时跳过全量单位扫描）。"""
        with self._lock:
            self._pm = pm
            self._bridge = bridge
        position = self._refresh_player(pm, bridge)
        if position is not None:
            with self._lock:
                self._player = position

    def _watch_loop(self) -> None:
        while True:
            stop_event = self._stop_event
            if stop_event is None or stop_event.is_set():
                return
            try:
                self._watch_once()
            except Exception as exc:  # noqa: BLE001
                now = time.monotonic()
                if now - self._last_error_at >= 5.0:
                    self._last_error_at = now
                    self._log(f"躲避扫描异常：{exc}")
            time.sleep(WATCH_INTERVAL)

    def _refresh_loop(self) -> None:
        """独立线程刷新地图单位：新刷出的「实体炸弹」也能在 0.25s 内被发现。

        躲避过程中也要刷新：BOSS 连放时第二个炸弹是全新单位，
        跳过刷新会整轮看不到它。
        """
        while True:
            stop_event = self._stop_event
            if stop_event is None or stop_event.is_set():
                return
            if self._enabled:
                with self._lock:
                    pm = self._pm
                if pm is not None:
                    try:
                        self._refresh_entities(pm)
                        self._survey_arena(pm)
                    except Exception:  # noqa: BLE001
                        pass
            time.sleep(CONTEXT_REFRESH_SECONDS)

    def _survey_arena(self, pm: Any) -> None:
        """Explore the nearby exits while idle, outside the dodge/movement locks."""
        from tools.live_pathing import find_path

        now = time.monotonic()
        with self._lock:
            player, bridge, scene, hero = self._player, self._bridge, self._scene, self._hero
            if (not self._enabled or self.active or self.casting or self._pm is not pm
                    or not (bridge and scene and hero and player and self._boss_addresses)
                    or now < self._arena_probe_after):
                return
            arena = self._arena
            probe = arena.next_probe((player[0], player[2]))
        if probe is None:
            return
        start, goal = probe
        try:
            route = read_route(find_path(pm, bridge, scene, hero, start, goal, timeout=0.25), start, goal)
        except Exception:  # noqa: BLE001
            with self._lock:
                if arena is self._arena:
                    self._arena_probe_after = now + 2.0
            return
        with self._lock:
            if arena is self._arena and self._enabled:
                first = bool(route) and not arena.paths
                arena.remember(route)
                if first:
                    self._log("已预探副本走位区域，优先使用客户端确认的路线")

    def _actions_allowed(self) -> bool:
        return True

    def _watch_once(self) -> None:
        if not self._enabled or not self._actions_allowed():
            return
        with self._lock:
            pm, bridge = self._pm, self._bridge
            units = list(self._units)
            scene, hero = self._scene, self._hero
            player = self._player
        if pm is None or bridge is None:
            return
        if self._player_dead(pm):
            # 死亡状态下移动一定失败，别再把「走位未生效」刷满日志。
            self._on_player_dead()
            return
        if not units and self._walk_owner is None:
            self.casting = False
            return
        now = time.monotonic()
        # 出招抑制标志必须在扫描前刷新，避免主循环读到上一帧的旧值。
        self.casting = now < self._casting_until
        started = time.monotonic()
        with self._lock:
            self._scan_units(pm, units, now, player)
            if self._enabled and self._actions_allowed() and player and (self._zones or self._walk_owner is not None):
                result = self._dodge(pm, bridge, player, now, scene, hero)
                self.active = bool(result.get("handled")) and self._enabled and self._actions_allowed()
            else:
                self.active = False
            # 关闭期间在途扫描仍可能登记施法；不能把旧状态留给下次开启。
            if not self._enabled or not self._actions_allowed():
                self._zones.clear()
                self._walk_owner = None
                self._casting_until = 0.0
            self.casting = now < self._casting_until
        cost = time.monotonic() - started
        if cost >= 0.2 and now - self._slow_log_at >= 10.0:
            # 扫描一圈超过 0.2s 会直接拖慢识别，打日志便于复盘。
            self._slow_log_at = now
            self._log(f"扫描耗时 {cost:.2f}s（单位 {len(units)} 个），可能影响实时性")

    def _player_dead(self, pm: Any, hero: int | None = None) -> bool:
        """读取英雄 ``Unit+127`` 的死亡标记。"""
        unit = int(hero if hero is not None else self._hero)
        if not unit:
            return False
        try:
            from tools.mail_object_reader import _read

            raw = _read(pm, unit + 127, 1)
        except Exception:  # noqa: BLE001
            return False
        return bool(raw and raw[0])

    def _on_player_dead(self) -> None:
        had_zones = bool(self._zones)
        self._zones = {}
        self._arena_walk = None
        self._walk_owner = None
        self._walk_dir = None
        self.active = False
        self.casting = False
        if had_zones or not self._dead_logged:
            self._dead_logged = True
            self._log("角色已死亡，停止躲避，等待复活")

    # ── 入口（同步）───────────────────────────────────────────

    def tick(
        self,
        pm: Any,
        bridge: Any,
        player: tuple[float, float, float] | list[float],
        entities: Any,
        *,
        now: float | None = None,
        scene_address: int = 0,
        hero: int = 0,
    ) -> dict[str, Any]:
        if not player or len(player) < 3:
            return {"handled": False}
        if self._player_dead(pm, hero):
            self._on_player_dead()
            return {"handled": False}
        moment = time.monotonic() if now is None else float(now)
        units, positions = self._collect_units(player, entities)
        with self._lock:
            self._scene = int(scene_address or 0)
            self._hero = int(hero or 0)
            self._positions_by_id = positions
            self._scan_units(pm, units, moment, player)
            result = self._dodge(
                pm, bridge, player, moment, scene_address, hero
            )
            self.active = bool(result.get("handled"))
            self.casting = moment < self._casting_until
        return result

    # ── 扫描新范围 ────────────────────────────────────────────

    def _scan_units(
        self,
        pm: Any,
        units: list[tuple[int, Any]],
        now: float,
        player: Any = None,
    ) -> None:
        for address, source_position in units:
            # 最快信号：BOSS 一抬手（攻击动作切换）就登记范围，不等特效。
            if address in self._boss_addresses:
                self._scan_animation(pm, address, source_position, now, player)
                cast = self._read_cast(pm, address)
                if cast:
                    self._register_cast(pm, cast, source_position, now, player, source_address=address)
            try:
                max_key, effects = live_combat.read_warning_effects(
                    pm, address, self._seen.get(address)
                )
            except Exception:  # noqa: BLE001
                continue
            self._seen[address] = max_key
            for effect in effects:
                self._register(effect, source_position, now, player, source_address=address)

    def _is_boss(self, config_id: int, *, action_id: Any = None, names: tuple = ()) -> bool:
        """历史方法名：仅判断高频技能扫描资格，不能用作挂机精英身份。"""
        if any(name in CAST_SCAN_BOSS_NAMES for name in names if isinstance(name, str)):
            return True
        try:
            recognize = getattr(self.catalog, "has_scannable_skills", None)
            if recognize and recognize(config_id, action_id=action_id, names=names):
                return True
            if config_id and (
                self.catalog.is_boss_or_elite(config_id)
                or self.catalog.unit_skill_family(config_id)
            ):
                return True
            # 当前客户端的 UnitConfig 不一定出现在离线目录里；动作资源仍可
            # 对应已知技能组。普通怪不因有普攻动作就进入高频施法扫描。
            for token in token_candidates(action_id):
                for skill in self.catalog.family(token):
                    if zone_radius(skill.shape_params) is not None:
                        return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _drop_cast_zone(self, skill_id: int = 0, bomb: bool = False, *, source_address: int = 0) -> Any:
        """真实特效出现时合并掉同一次施法的「读条范围」。

        读条范围（施法当帧注册）和特效范围（特效出现当帧注册）同时存在时，
        两套圈心会互相打架：一条说已走出、一条说还在里面，角色就一直往前跑。
        返回读条范围记下的玩家锚点，供目标类技能复用。
        """
        anchor = None
        for key, zone in list(self._zones.items()):
            if not zone.get("cast_zone"):
                continue
            if bomb:
                if not zone.get("ground_bomb"):
                    continue
            elif skill_id:
                if int(zone.get("skill_id") or 0) != int(skill_id):
                    continue
                if source_address and zone.get("source_address") not in (0, None, source_address):
                    continue
            else:
                continue
            if not has_horizontal(anchor):
                anchor = zone.get("player_center") or zone.get("center")
            self._zones.pop(key, None)
        return anchor

    def _register(
        self,
        effect: dict[str, Any],
        source_position: Any,
        now: float,
        player: Any = None,
        *,
        source_address: int = 0,
    ) -> None:
        path = str(effect.get("path") or "")
        address = int(effect.get("effect") or 0)
        if not path or not address or address in self._zones:
            return
        try:
            hint = self._effect_hint(path, source_address)
        except Exception:  # noqa: BLE001
            return
        fallback = False
        generic = False
        targeted = False
        skill = None
        center_hint = None
        bomb_anchor = None
        bomb_skill_id = 0
        if hint.get("warning"):
            # 地面红圈（FX_*RangeBomb*YuJing_N）：N 是特效资源编号，不是米。
            radius = self._warning_radius(effect)
            if radius is None:
                return
            # 预警资源可能被多种技能共用，只在存在对应的脚下炸弹施法
            # 记录时继承该技能的范围估计，不能按技能释放顺序猜测。
            bomb_zones = [z for z in self._zones.values()
                          if z.get("cast_zone") and z.get("ground_bomb")]
            try:
                warning_scale = float(effect.get("scale") or 0.0)
            except (TypeError, ValueError):
                warning_scale = 0.0
            if len(bomb_zones) == 1 and not (4.0 <= warning_scale <= MAX_RADIUS):
                cast_skill_id = int(bomb_zones[0].get("skill_id") or 0)
                if cast_skill_id in SKILL_RADIUS_ESTIMATES:
                    radius = SKILL_RADIUS_ESTIMATES[cast_skill_id]
                    bomb_skill_id = cast_skill_id
            skill_id = 0
            label = f"地面红圈 {path}"
            # owner 是单位 ID，指向「实体炸弹」；红圈中心在它脚下。
            owner_position = self._positions_by_id.get(int(effect.get("owner") or 0))
            if has_horizontal(owner_position):
                source_position = owner_position
            # 红圈出现说明炸弹已经落地：读条范围（圈心是施法当帧的玩家位置）
            # 已经过时，合并掉，避免两套圈心互相打架、一直往前跑。
            cast_anchor = self._drop_cast_zone(bomb=True)
            bomb_anchor = owner_position if has_horizontal(owner_position) else cast_anchor
        else:
            exact_id = int(hint.get("exact_skill_id") or 0)
            if exact_id:
                skill = self.catalog.skill(exact_id)
                radius = zone_radius(skill.shape_params) if skill else None
                if skill is None or radius is None:
                    # 技能表里没有范围（普攻/自身 Buff）：只有地面预警特效
                    # （红圈）压在脚下时才按伤害圈处理，避免被 Buff 特效误触发。
                    if not effect.get("is_warning"):
                        return
                    radius = self._generic_zone(effect, player, hint)
                    if radius is None:
                        return
                    center_hint = effect.get("center")
                    if not has_horizontal(center_hint):
                        center_hint = effect.get("unit_position")
                    skill_id = exact_id
                    label = f"地面范围 {path}"
                    generic = True
            else:
                # 特效名没有 ``_attackNN`` 时，用同一 token 技能组里最大的范围兜底。
                skill, radius = self._family_fallback(hint.get("skill_ids") or ())
                fallback = True
                if skill is None or radius is None:
                    # 完全未知的技能：只要特效世界坐标压在玩家脚下，就当成
                    # 地面伤害圈立刻走（不关心是哪个技能）。
                    radius = self._generic_zone(effect, player, hint)
                    if radius is None:
                        return
                    center_hint = effect.get("center")
                    if not has_horizontal(center_hint):
                        center_hint = effect.get("unit_position")
                    skill_id = 0
                    label = f"未知地面范围 {path}"
                    generic = True
            if not generic:
                skill_id = skill.skill_id
                label = skill.description or skill.name
                # 目标类技能的特效可能完全没有世界坐标：用玩家脚下兜底。
                targeted = self._is_targeted(skill) or int(
                    getattr(skill, "target_type", 0) or 0
                ) == 3
        shape, length, width = (
            classify_shape(skill.shape_params)
            if skill
            else ("circle", float(radius), 0.0)
        )
        axis = None
        if shape == "rect":
            axis = self._rect_axis(center_hint, source_position, player)
        # 特效出现后「读条范围」就过时了：同技能的读条圈一律合并掉，
        # 否则两套圈心一条说已走出、一条说还在里面，角色会一直往前跑。
        matched_aimed_cast = None
        if self._teleport_escape is None and skill_id in self._aimed_skills and source_address:
            matched_aimed_cast = next((z for z in self._zones.values()
                                       if z.get("cast_zone") and z.get("skill_id") == skill_id
                                       and z.get("source_address") == source_address
                                       and now <= float(z.get("hit_at") or 0) + 0.5), None)
        cast_fan_center = None
        if shape == "fan" and source_address:
            for zone in self._zones.values():
                if (zone.get("cast_zone") and zone.get("skill_id") == skill_id
                        and zone.get("source_address") == source_address
                        and now <= float(zone.get("hit_at") or 0) + 0.5):
                    cast_fan_center = zone.get("center")
                    break
        anchor = self._drop_cast_zone(skill_id=skill_id, source_address=source_address) if skill_id else None
        player_center = None
        if hint.get("warning") and has_horizontal(bomb_anchor):
            # 红圈没有可读坐标时优先使用特效所属实体的位置，否则沿用
            # 施法时的脚下锚点；特效实际坐标仍在 _dodge 中优先。
            targeted = True
            player_center = bomb_anchor
        if targeted and not hint.get("warning"):
            # 目标类技能的落点固定在「施法当帧的玩家位置」；特效自己的坐标
            # 实测会偏好几米（矩形/圆形都出现过），按它算会误判成
            # 「未覆盖角色」或多走一段。
            anchor_point = anchor
            if not has_horizontal(anchor_point) and player and len(player) >= 3:
                anchor_point = tuple(float(value) for value in player[:3])
            if shape == "fan":
                # 扇形顶点在施法者身上：圈心必须是 BOSS。锚在玩家身上会把
                # 「离 BOSS 几米」当成「离圈心几米」，要多跑一倍距离。
                if has_horizontal(source_position):
                    center_hint = source_position
            elif has_horizontal(anchor_point):
                player_center = anchor_point
                center_hint = anchor_point
                if shape == "rect":
                    # 矩形朝目标方向展开：长轴取 施法者 → 玩家。
                    axis = self._rect_axis(anchor_point, source_position, player)
        hit_seconds = float(getattr(skill, "hit_seconds", 0.0) or 0.0) if skill else 0.0
        self._dead_logged = False
        self._zones[address] = {
            "skill_id": skill_id,
            "label": label,
            "radius": radius,
            "exit_margin": 0.3 if bomb_skill_id == 512133 else EXIT_MARGIN,
            "source_position": source_position,
            "center": center_hint,
            # 「读条目标圆形」这类技能以玩家为圈心；特效没有世界坐标时
            # 必须用检测当帧的玩家坐标，不能用施法者位置（否则会误判圈外）。
            "player_center": player_center,
            "source_address": source_address,
            "cast_fan_center": cast_fan_center,
            "targeted": targeted,
            "shape": shape,
            "length": float(length),
            "width": float(width),
            "axis": axis,
            "hit_at": now
            + (hit_seconds if hit_seconds > 0 else (2.0 if hint.get("warning") else 1.5)),
            "first_seen": now,
            "last_seen": now,
            "halted": False,
            "logged": False,
            "recycled_logged": False,
            "fallback": fallback,
            "warning": bool(hint.get("warning")),
            "generic": generic,
            "recognition_source": "特效",
        }
        if self._teleport_escape is None and skill_id in self._aimed_skills:
            aimed.inherit_effect(self._zones[address], matched_aimed_cast, source_position)
        self.active = True
        try:
            effect_scale = float(effect.get("scale") or 0.0)
        except (TypeError, ValueError):
            effect_scale = 0.0
        if not self.read_only:
            self._log(
                f"检测到范围 {label}{f'({skill_id})' if skill_id else ''} "
                f"半径≈{radius:.0f}m{'（技能组兜底）' if fallback else ''}"
                f"（scale={effect_scale:.2f}），判断是否覆盖角色"
            )

    @staticmethod
    def _is_targeted(skill: Any) -> bool:
        """技能是否以玩家为目标（描述里的「读条目标圆形」等）。

        这类技能的红圈以玩家坐标为中心，特效本身没有世界坐标时只能按
        检测当帧的玩家位置反推圈心。
        """
        text = f"{getattr(skill, 'description', '') or ''}{getattr(skill, 'name', '') or ''}"
        return "目标" in text

    @staticmethod
    def _rect_axis(
        center: Any, source: Any, player: Any
    ) -> tuple[float, float] | None:
        """矩形的长轴方向：优先「施法者 → 圈心」，其次「施法者 → 玩家」。

        三个点都拿不到时返回 ``None``：调用方会按圆形保守处理，
        绝不默认成某个方向（默认成 +x 会把「明明覆盖」判成「未覆盖」）。
        """
        pairs = ((source, center), (source, player), (center, player))
        for origin, point in pairs:
            if not has_horizontal(origin) or not point or len(point) < 3:
                continue
            try:
                dx = float(point[0]) - float(origin[0])
                dz = float(point[2]) - float(origin[2])
            except (TypeError, ValueError):
                continue
            length = math.hypot(dx, dz)
            if length > 0.1:
                return (dx / length, dz / length)
        return None

    def _rect_axis_of(
        self,
        zone: dict[str, Any],
        center: Any,
        player: Any,
    ) -> tuple[float, float] | None:
        """取矩形长轴：注册时没算出来就用「施法者 → 目标锚点」补算并缓存。"""
        axis = zone.get("axis")
        if axis is not None:
            try:
                ax, az = float(axis[0]), float(axis[1])
            except (TypeError, ValueError, IndexError):
                ax = az = 0.0
            if math.hypot(ax, az) > 0.2:
                return (ax, az)
        if zone.get("aimed_geometry"):
            return None  # A late effect must not aim at the player's new position.
        resolved = self._rect_axis(
            zone.get("player_center") or center,
            zone.get("source_position"),
            player,
        )
        if resolved is not None:
            zone["axis"] = resolved
        return resolved

    def _effect_hint(self, path: str, source_address: int) -> dict[str, Any]:
        # 野外和奇遇的秦啸天共用 212611，按整个模型排序会把 attack4st 当成矩形。
        # 只对已核对的施法者和技能组消歧，不改公用炸弹资源或真实技能消息。
        hint = self.catalog.effect_hint(path)
        if self._boss_configs.get(source_address) == 690121 and '212611' in hint.get('tokens', ()):
            variant = hint.get('variant_index')
            if variant in (1, 2, 3, 4, 5):
                skill_id = 690120 + variant
                if skill_id in hint['skill_ids']:
                    return {**hint, 'exact_skill_id': skill_id, 'exact_confidence': 'caster-variant'}
        return hint

    def _scan_animation(
        self,
        pm: Any,
        address: int,
        source_position: Any,
        now: float,
        player: Any = None,
    ) -> None:
        """BOSS 攻击动作一出现就登记范围（比地面特效更早）。

        动作名形如 ``212541@attack2``，``attackN`` 与特效
        ``FX_212541_attack02`` 的变体规则一致，可直接复用
        ``effect_hint`` 拿到精确技能 ID，不用等地面特效。
        """
        if pm is None:
            return
        try:
            pid = int(getattr(pm, "process_id", 0) or 0)
            if self._anim_reader is None or self._anim_pid != pid:
                from tools.skill_runtime import AnimationReader

                self._anim_reader = AnimationReader(pm)
                self._anim_pid = pid
                self._anim_seen = {}
            info = self._anim_reader.read(int(address))
        except Exception:  # noqa: BLE001
            return
        if not info:
            return
        key = int(address)
        name = str(info.get("anim_name") or "")
        signature = (name, int(info.get("start_time") or 0), int(info.get("unit_id") or 0))
        if self._anim_seen.get(key) == signature:
            return
        self._anim_seen[key] = signature
        # 不看 ``AnimTypeState``：不同兵种枚举不完全一致，动作名带 ``@attackN``
        # 就是攻击动作；普攻没有范围，后面会被过滤掉。
        if "attack" not in name.lower():
            return
        try:
            hint = self._effect_hint(name, address)
        except Exception:  # noqa: BLE001
            return
        skill_id = int(hint.get("exact_skill_id") or 0)
        skill = self.catalog.skill(skill_id) if skill_id else None
        if skill is None:
            return
        cast = {
            "skill_id": skill_id,
            # 没有 start_time 的怪也会重复出同一招；动作切换是新事件，
            # 不能因地址/动作名相同而复用上一轮施法的键。
            "rpc_id": f"anim:{key:X}:{signature[2]}:{signature[1]}:{name}:{now}",
            "source": "anim",
            "target_id": 0,
            "x": 0.0,
            "z": 0.0,
            "dir_x": 0.0,
            "dir_z": 0.0,
            "hit_time": 0,
        }
        self._register_cast(pm, cast, source_position, now, player, source_address=address)

    def _read_cast(self, pm: Any, address: int) -> dict[str, Any] | None:
        """读取该单位的技能开始消息（``USkillComponent.CacheSkillStartMessage``）。

        第一次读到某个单位时只记录基线：缓存里可能是启用前/切图前的旧技能，
        当成新技能会触发一次莫名其妙的走位。
        """
        try:
            pid = int(getattr(pm, "process_id", 0) or 0)
            if self._cast_reader is None or self._cast_pid != pid:
                from tools.skill_runtime import SkillStartReader

                self._cast_reader = SkillStartReader(pm)
                self._cast_pid = pid
                self._cast_primed = set()
            key = int(address)
            event = self._cast_reader.read(key)
            if key not in self._cast_primed:
                # 第一轮没读到技能也是基线。以后读到的首个技能不能再丢掉。
                self._cast_primed.add(key)
                if self.PRIME_CAST_BASELINE:
                    return None
            return event
        except Exception:  # noqa: BLE001
            return None

    def _hero_id(self, pm: Any) -> int:
        hero = int(self._hero or 0)
        if not hero:
            return 0
        if self._hero_unit_id_at == hero and self._hero_unit_id:
            return self._hero_unit_id
        try:
            from tools.mail_object_reader import _read_i64

            value = int(_read_i64(pm, hero + 16) or 0)
        except Exception:  # noqa: BLE001
            value = 0
        self._hero_unit_id = value
        self._hero_unit_id_at = hero
        return value

    def _register_cast(
        self,
        pm: Any,
        cast: dict[str, Any],
        source_position: Any,
        now: float,
        player: Any = None,
        *,
        source_address: int = 0,
    ) -> None:
        """按「技能开始消息 / BOSS 出招动作」提前注册范围，不等地面特效。"""
        skill_id = int(cast.get("skill_id") or 0)
        skill = self.catalog.skill(skill_id)
        if skill is None:
            return
        radius = zone_radius(skill.shape_params)
        ground_bomb = False
        if radius is None:
            # 普通攻击/自身 Buff：没有范围，交给特效逻辑处理。
            # 「瞬发脚下炸弹」这类技能表里也没写范围，但圈心就在玩家脚下，
            # 提前按预警半径走能抢在红圈出现前离开。
            text = f"{getattr(skill, 'description', '')}{getattr(skill, 'name', '')}"
            if "炸弹" in text or "脚下" in text:
                ground_bomb = True
                radius = SKILL_RADIUS_ESTIMATES.get(skill_id, WARNING_RADIUS)
            else:
                return
        raw_rpc = cast.get("rpc_id")
        try:
            rpc_key: Any = int(raw_rpc or 0)
        except (TypeError, ValueError):
            rpc_key = str(raw_rpc or 0)
        key = ("cast", rpc_key, skill_id, source_address)
        if key in self._zones:
            return
        # ``target_type == 3``（对目标施放）的 AOE 锚点在目标脚下：
        # 探针实测张彪 ``FX_211061_attack02`` 的特效坐标就压在玩家身上。
        # 只按描述里的「目标」二字判断会漏掉「读条矩形减防/圆形减移速」
        # 这类描述，导致 6m 圈被当成以 BOSS 为圈心、判成圈外不躲。
        targeted = (
            self._is_targeted(skill)
            or ground_bomb
            or int(getattr(skill, "target_type", 0) or 0) == 3
        )
        # 同一次施法会被「出招动作」「技能开始消息」「特效」重复上报：
        # 命中时间还没到就再来一条，说明是同一个技能，不能按玩家新位置
        # 再注册一个圈心（会越躲越偏）。
        for zone in self._zones.values():
            if int(zone.get("skill_id") or 0) != skill_id:
                continue
            if source_address and zone.get("source_address") not in (0, None, source_address):
                continue
            if now < float(zone.get("hit_at") or 0.0) + 0.5:
                if zone.get("cast_zone") and zone.get("aimed_geometry"):
                    aimed.refine_cast(zone, cast, None, None, player)
                return
        target_id = int(cast.get("target_id") or 0)
        hero_id = self._hero_id(pm)
        center = None
        if targeted or (target_id and hero_id and target_id == hero_id):
            targeted = True
            if player and len(player) >= 3:
                center = tuple(float(value) for value in player[:3])
        if not has_horizontal(center):
            try:
                cx = float(cast.get("x") or 0.0)
                cz = float(cast.get("z") or 0.0)
            except (TypeError, ValueError):
                cx = cz = 0.0
            if abs(cx) > 0.01 or abs(cz) > 0.01:
                y = (
                    float(source_position[1])
                    if has_horizontal(source_position)
                    else float(player[1]) if player and len(player) >= 3 else 0.0
                )
                center = (cx, y, cz)
        shape, length, width = classify_shape(skill.shape_params)
        if shape == "fan" and has_horizontal(source_position):
            # 扇形顶点在施法者身上：圈心取 BOSS，不取目标。
            center = tuple(float(value) for value in source_position[:3])
        axis = None
        if shape == "rect":
            try:
                dir_x = float(cast.get("dir_x") or 0.0)
                dir_z = float(cast.get("dir_z") or 0.0)
            except (TypeError, ValueError):
                dir_x = dir_z = 0.0
            norm = math.hypot(dir_x, dir_z)
            axis = (
                (dir_x / norm, dir_z / norm)
                if norm > 0.1
                else self._rect_axis(center, source_position, player)
            )
        hit_ms = float(cast.get("hit_time") or 0.0)
        hit_seconds = hit_ms / 1000.0 if hit_ms > 0 else 0.0
        if hit_seconds <= 0:
            hit_seconds = float(getattr(skill, "hit_seconds", 0.0) or 0.0)
        if hit_seconds <= 0:
            hit_seconds = 1.5
        distance = live_combat.unit_distance(player, source_position)
        if ground_bomb or (distance is not None and distance <= radius + 5.0):
            # 两种早期信号都应阻止新普攻抢占走位；后来的短施法不缩短窗口。
            hold = float(getattr(skill, "action_seconds", 0.0) or 0.0)
            self._casting_until = max(self._casting_until, now + max(0.8, hold) + 0.2)
            self.casting = True
        self._dead_logged = False
        self._zones[key] = {
            "skill_id": skill_id,
            "label": skill.description or skill.name,
            "radius": float(radius),
            "exit_margin": 0.3 if skill_id == 512133 else EXIT_MARGIN,
            "source_position": source_position,
            "center": center,
            "source_address": source_address,
            "player_center": (
                tuple(float(value) for value in player[:3])
                if targeted and shape != "fan" and player and len(player) >= 3
                else None
            ),
            "targeted": targeted,
            "shape": shape,
            "length": float(length),
            "width": float(width),
            "axis": axis,
            "cast_zone": True,
            "ground_bomb": ground_bomb,
            "hit_at": now + hit_seconds,
            "first_seen": now,
            "last_seen": now,
            "halted": False,
            "logged": False,
            "recycled_logged": False,
            "fallback": False,
            "warning": False,
            "generic": False,
            "recognition_source": (
                "出招动作" if cast.get("source") == "anim" else "技能开始"
            ),
        }
        zone = self._zones[key]
        if self._teleport_escape is None and skill_id in self._aimed_skills:
            origin, facing = self._caster_pose_reader.read(pm, self._bridge, source_address, source_position, now)
            aimed.refine_cast(zone, cast, origin, facing, player)
        self.active = True
        origin = "BOSS 出招" if cast.get("source") == "anim" else "技能开始"
        geometry = (f"，锚点：{zone['cast_origin_source']}，朝向：{zone.get('aim_axis_source') or '未知，按圆形兜底'}"
                    if zone.get("aimed_geometry") else "")
        if not self.read_only:
            self._log(
                f"{origin} {skill.description or skill.name}({skill_id}) "
                f"半径≈{radius:.0f}m，提前判断是否覆盖角色{geometry}"
            )

    def _family_fallback(self, skill_ids: Any) -> tuple[Any, float | None]:
        """同一技能组里按最大范围兜底；返回 (skill, radius)。"""
        best = None
        best_radius = 0.0
        for raw_id in skill_ids:
            try:
                skill = self.catalog.skill(int(raw_id))
            except (TypeError, ValueError):
                continue
            radius = zone_radius(skill.shape_params) if skill else None
            if radius and radius > best_radius:
                best, best_radius = skill, radius
        return best, (best_radius or None)

    def _warning_radius(self, effect: dict[str, Any]) -> float | None:
        """地面红圈的真实半径。

        优先用特效缩放（同一个预警预制体靠缩放变化时它就是半径）；
        ``FX_RangeBomb_YuJing_N`` 的 N 只是资源编号，不能当米用。
        缩放多半是预制体倍率（1~2），只有落在 AOE 半径量级时才采信。
        """
        try:
            scale = float(effect.get("scale") or 0.0)
        except (TypeError, ValueError):
            scale = 0.0
        if 4.0 <= scale <= MAX_RADIUS:
            return scale
        return WARNING_RADIUS

    def _generic_zone(
        self,
        effect: dict[str, Any],
        player: Any,
        hint: dict[str, Any],
    ) -> float | None:
        """未识别技能的地面特效：压在脚下就当伤害圈，返回半径。

        半径优先用特效 ``scale``（地面圈/预警的实际尺寸），读不到时用
        ``GENERIC_ZONE_RADIUS``。只有玩家确实站在特效坐标附近才返回数值，
        避免远处施法者的 Buff 特效触发躲避。
        """
        if hint.get("is_buff") or not player:
            return None
        center = effect.get("center")
        if not has_horizontal(center):
            center = effect.get("unit_position")
        if not has_horizontal(center):
            return None
        radius = GENERIC_ZONE_RADIUS
        try:
            scale = float(effect.get("scale") or 0)
        except (TypeError, ValueError):
            scale = 0.0
        if MIN_RADIUS <= scale <= MAX_RADIUS:
            radius = scale
        under = live_combat.unit_distance(player, center)
        if under is None or under > max(radius, GENERIC_TRIGGER_RADIUS) + INSIDE_TOLERANCE:
            return None
        return radius

    # ── 停止攻击 ──────────────────────────────────────────────

    def _halt_attack(self, pm: Any, bridge: Any, zone: dict[str, Any], scene_address: int = 0) -> None:
        """通过游戏自身的暂停自动攻击处理器停手，并解析移动管理器。"""
        zone["halted"] = True
        if scene_address:
            try:
                bridge.pause_auto_attack(scene_address=scene_address)
                self._log("已请求暂停自动攻击，准备躲避")
            except Exception as exc:  # noqa: BLE001
                self._log(f"暂停自动攻击失败：{exc}")
        if self._path_move is not None and self._manager:
            # 同步副本刚从当前场景刷新过移动控制器，不再对同一个对象重复定位。
            return
        try:
            from tools.live_movement import resolve_hero_move_binding

            binding = resolve_hero_move_binding(pm, bridge)
        except Exception as exc:  # noqa: BLE001
            self._log(f"停止攻击失败：{exc}")
            return
        self._manager = int(binding.manager)
        self._transform = int(getattr(binding, "transform", 0) or 0)

    def _deselect(
        self,
        pm: Any,
        scene_address: int,
        zone: dict[str, Any],
    ) -> None:
        """取消客户端选中，强制中断攻击姿态（点空地取消锁定的等价操作）。"""
        if not scene_address:
            return
        try:
            from tools.mail_object_reader import _read_ptr

            component = self._select_cache.get(int(scene_address), 0)
            if not component:
                component = live_combat.find_select_component(pm, scene_address)
                if component:
                    self._select_cache[int(scene_address)] = component
            if not component:
                return
            current = _read_ptr(pm, component + 88)
            if not current:
                return
            pm.write(component + 88, b"\x00" * 8, reason="skill dodge: deselect target")
            cleared = not _read_ptr(pm, component + 88)
            self._log(
                f"取消选中以中断攻击（0x{current:X} → "
                f"{'0' if cleared else hex(current)}），{zone['label']}"
            )
        except Exception as exc:  # noqa: BLE001
            self._log(f"取消选中失败：{exc}")

    # ── 走出范围 ──────────────────────────────────────────────

    def _effect_anchor(self, zone: dict, snapshot: dict) -> tuple[Any, str] | None:
        """Allow specialized consumers to keep a fixed cast anchor."""
        return aimed.effect_anchor(zone, snapshot) if zone.get("aimed_geometry") else None

    def _dodge(
        self,
        pm: Any,
        bridge: Any,
        player: tuple[float, float, float] | list[float],
        now: float,
        scene_address: int = 0,
        hero: int = 0,
    ) -> dict[str, Any]:
        # 走位期间主循环可能来不及喂坐标，这里用渲染 Transform 刷新一次。
        refreshed = self._refresh_player(pm, bridge)
        if refreshed is not None:
            player = refreshed
        covering: list[tuple[float, Any, dict[str, Any], tuple[float, float, float], float | None, float]] = []
        for address, zone in list(self._zones.items()):
            last_seen = float(zone.get("last_seen") or zone.get("first_seen") or 0.0)
            if now - last_seen > ZONE_TTL or now > zone.get("expires_at", math.inf):
                self._zones.pop(address, None)
                continue
            if zone.get("cast_zone"):
                # 技能开始消息注册的范围没有特效对象：命中后留 0.5s 缓冲就结束。
                if now > float(zone.get("hit_at") or 0.0) + 0.5:
                    self._zones.pop(address, None)
                    continue
                center = zone.get("center")
            else:
                try:
                    snapshot = live_combat.read_effect_snapshot(pm, address)
                except Exception:  # noqa: BLE001
                    snapshot = None
                if snapshot:
                    zone["last_seen"] = now
                    # Keep the effect owner's current position for consumers
                    # that need to compare it with the original cast anchor.
                    if has_horizontal(snapshot.get("unit_position")):
                        zone["effect_unit_position"] = snapshot["unit_position"]
                    center = snapshot.get("center")
                    center_source = "特效世界坐标"
                    if not has_horizontal(center) and has_horizontal(zone.get("cast_fan_center")):
                        # The effect owner can move after the cast. Keep the cast origin
                        # unless the effect itself has an explicit world position.
                        center = zone["cast_fan_center"]
                        center_source = "同次扇形施法锚点"
                    if not has_horizontal(center):
                        center = snapshot.get("unit_position")
                        center_source = "特效实体坐标"
                    if not has_horizontal(center) and zone.get("targeted") and has_horizontal(zone.get("player_center")):
                        # 实际特效位置不可读时才使用施法时的目标位置。
                        center = zone.get("player_center")
                        center_source = "目标或特效所属实体位置（兜底）"
                    if (zone.get("targeted") and not zone.get("warning")
                            and has_horizontal(zone.get("player_center"))):
                        # 目标类技能的落点固定在施法当帧的玩家位置；特效实体
                        # 坐标实测会偏 1~几米，按它算会让同一技能在读条圈和
                        # 特效圈各瞬移一次（总距离翻倍）。
                        center = zone.get("player_center")
                        center_source = "目标类技能施法锚点"
                    if zone.get("boss_anchored") and has_horizontal(zone.get("source_position")):
                        center = zone["source_position"]
                        center_source = "BOSS 施法位置"
                    anchor = self._effect_anchor(zone, snapshot)
                    if anchor is not None:
                        center, center_source = anchor
                    if has_horizontal(center):
                        if not zone.get("center_source_logged"):
                            zone["center_source_logged"] = True
                            self._log(f"{zone['label']} 范围中心来源：{center_source} {tuple(round(float(v), 2) for v in center)}")
                        zone["center"] = center
                else:
                    if zone.get("stop_on_effect_gone"):
                        missing_since = zone.get("effect_missing_since")
                        if missing_since is None:
                            zone["effect_missing_since"] = now
                            center = zone.get("center")
                        elif now - float(missing_since) < EFFECT_GONE_GRACE:
                            center = zone.get("center")
                        else:
                            self._zones.pop(address, None)
                            if zone.get("logged"):
                                self._log(f"{zone['label']} 特效消失，立即结束躲避")
                            continue
                    if zone.get("warning"):
                        # 红圈特效消失 = 技能已经落地：再跑没有意义，
                        # 继续走只会在圈外白跑（实测会跑到地图边上）。
                        if now - last_seen >= WARNING_GONE_SECONDS:
                            self._zones.pop(address, None)
                            if zone.get("logged"):
                                self._log(f"{zone['label']} 红圈消失，结束躲避")
                            continue
                        center = zone.get("center")
                    elif now - last_seen < ZONE_HOLD_SECONDS:
                        # 特效单位可能已经回收，但范围伤害仍在持续：用缓存中心继续躲。
                        center = zone.get("center")
                        if has_horizontal(center) and not zone.get("recycled_logged") and zone.get("logged"):
                            zone["recycled_logged"] = True
                            self._log(
                                f"{zone['label']} 特效已回收，按缓存中心继续走位"
                            )
                    else:
                        self._zones.pop(address, None)
                        if zone.get("logged"):
                            detail = ""
                            distance = (
                                live_combat.unit_distance(player, zone.get("center"))
                                if zone.get("center")
                                else None
                            )
                            if distance is not None:
                                detail = f"（距中心 {distance:.1f}m / 半径 {float(zone['radius']):.0f}m）"
                            self._log(f"{zone['label']} 范围结束{detail}")
                        continue
            if not has_horizontal(center):
                center = zone.get("center")
            if not has_horizontal(center):
                player_center = zone.get("player_center")
                if zone.get("targeted") and has_horizontal(player_center):
                    # 目标圆形/矩形：圈心就在玩家脚下，不必等特效坐标。
                    center = player_center
                    zone["center"] = center
                    if not zone.get("center_fallback_logged"):
                        zone["center_fallback_logged"] = True
                        self._log(
                            f"{zone['label']} 特效无世界坐标，按玩家脚下位置判断"
                        )
            if not has_horizontal(center):
                # 特效本身没有世界坐标：红圈特效挂在「实体炸弹」这类单位上，
                # 直接用实体/施法者位置当圈心；技能特效给 0.25s 等坐标写入。
                wait = (
                    0.0
                    if (zone.get("warning") or zone.get("cast_zone"))
                    else CENTER_FALLBACK_SECONDS
                )
                fallback = zone.get("source_position")
                if (
                    not zone.get("generic")
                    and now - float(zone.get("first_seen") or 0.0) >= wait
                    and has_horizontal(fallback)
                ):
                    center = fallback
                    zone["center"] = center
                    if not zone.get("center_fallback_logged"):
                        zone["center_fallback_logged"] = True
                        self._log(
                            f"{zone['label']} 特效无世界坐标，按实体/施法者位置判断"
                        )
            if not has_horizontal(center):
                # 连实体位置都没读到：0.08s 后再试。
                continue
            # 合并方向计算要用到每个圈的真实圈心。
            zone["_center"] = center
            if self.read_only:
                # 只读监听：报告识别结果和是否覆盖角色，不做任何攻击/移动操作。
                self._report_recognition(zone, player, center, now)
                continue
            inside, target, distance = self._zone_escape(player, center, zone)
            if not inside:
                # 角色没踩在范围内：不打断攻击、不走位。
                # 保留读条锚点等特效接管，避免出圈后拿新脚下位置再躲一轮。
                # 其它人的地面圈也可能挡住下一步的路径；保留至特效消失。
                keep_zone = bool(zone.get("warning") or zone.get("cast_zone") or zone.get("retain_outside"))
                zone["halted"] = False
                # Keep the current command intact until the next owner takes it
                # over. Leaving one overlapping zone needn't interrupt the leg.
                if zone is not self._walk_owner:
                    zone["walk_issued"] = False
                if not keep_zone:
                    self._zones.pop(address, None)
                if zone.get("outside_logged"):
                    continue
                zone["outside_logged"] = True
                if zone.get("logged"):
                    self._log(f"已走出 {zone['label']} 范围")
                else:
                    # 只有一次机会：范围对象马上就被移除，日志用来复盘误判。
                    self._log(
                        f"{zone['label']} 未覆盖角色：{self._geometry_detail(player, center, zone)}"
                    )
                continue
            zone["outside_logged"] = False
            if not zone.get("halted"):
                # 首个覆盖范围暂停游戏内自动攻击，重叠范围不重复暂停。
                if self._walk_owner is None:
                    self._halt_attack(pm, bridge, zone, scene_address)
                else:
                    zone["halted"] = True
            if zone.get("logged") and now - float(zone.get("progress_log_at") or 0.0) >= 1.5:
                # 每 1.5s 记录一次圈内距离，复盘时能看出是真在走还是被卡住。
                zone["progress_log_at"] = now
                detail = f"距中心 {distance:.1f}m" if distance is not None else "中心未知"
                self._log(
                    f"{zone['label']} 躲避中：{detail} / 半径 {float(zone['radius']):.0f}m"
                )
            try:
                required = math.hypot(
                    float(target[0]) - float(player[0]),
                    float(target[2]) - float(player[2]),
                )
            except (TypeError, ValueError):
                required = 0.0
            covering.append((
                float(zone.get("hit_at") or (now + 99.0)),
                address,
                zone,
                target,
                distance,
                required,
            ))
        if not covering:
            # 记录这次方向；下一招重新选路线。
            if self._walk_dir is not None:
                self._last_dir = self._walk_dir
            self._walk_dir = None
            if self._walk_owner is not None:
                # 已经出圈：撤销上一条走位指令，别再多跑几米。
                # 之后主循环会立刻恢复攻击/追击，不在这里站着等。
                self._stop_walk(bridge, player, now)
                self._walk_owner["walk_issued"] = False
                self._casting_until = 0.0
                self.casting = False
            self._walk_owner = None
            self._arena_walk = None
            self._arena_fallback_logged = False
            return {"handled": False}
        if self._teleport_escape is not None:
            # 正式副本复用预警识别，但瞬移无需探路、绕路或检测走位线段。
            # 落点和牵引终点的安全性由调用方一起验证。
            if self._teleport_escape(player, covering, now) is False:
                # 副本已有安全牵引在执行时，允许状态机继续确认真实位移。
                return {"handled": False}
            return {"handled": True, "reason": "teleport-dodge"}
        # BOSS 连放时几个圈重叠，优先最近的安全出口；走出边界后
        # 立即恢复攻击，不能因为另一个圈的目标更远而继续白跑。
        owner = min(covering, key=lambda item: item[5])
        # 切换到另一技能时，上一段的卡顿计时不能用于新方向。
        previous = self._walk_owner
        next_zone = owner[2]
        if previous is not None and previous is not next_zone:
            old_skill = int(previous.get("skill_id") or 0)
            new_skill = int(next_zone.get("skill_id") or 0)
            if old_skill and new_skill and old_skill != new_skill:
                for key in ("obstacle_anchor", "obstacle_since", "detour_direction",
                            "detour_base", "detour_side"):
                    previous.pop(key, None)
        old_route = self._arena_walk
        direct = self._direct_escape_target(player, covering)
        if direct is not None:
            target, zone, distance = direct
            planned = None
            combined = None
        else:
            planned = self._plan_arena_escape(player, covering, now)
            combined = self._combined_escape(player, covering) if planned is None else None
        if planned is None and direct is None and self._enabled and not self._arena_fallback_logged:
            self._arena_fallback_logged = True
            self._log("区域走位：预探尚无可用出口，先按技能范围紧急避让")
        if planned is not None:
            self._walk_dir = None
            zone = owner[2]
            distance = owner[4]
            x, z = planned.target
            target = (x, float(player[1]), z)
            if planned is not old_route:
                escape = planned.escape
                self._log(f"区域走位：预计 {escape.length:.1f}m 出范围，落脚点附近已探 {escape.room} 个方向")
        elif direct is not None:
            self._walk_dir = None
        elif combined is None:
            _deadline, _address, zone, target, distance, _required = min(
                covering, key=lambda item: item[0]
            )
        else:
            direction, need = combined
            detour, detour_need = self._avoid_stalled_direction(player, covering, direction, need, now)
            if self._path_avoids_other_warnings(player, detour, detour_need, covering):
                direction, need = detour, detour_need
            target = (
                float(player[0]) + direction[0] * need,
                float(player[1]),
                float(player[2]) + direction[1] * need,
            )
            zone = owner[2]
            distance = owner[4]
        if self._walk_owner is not zone:
            # 主方向的圈变了：把走位进度一并带过去，方向没变就继续走，
            # 不能因为换了「最大的圈」就重新下发（会走一下停一下）。
            previous = self._walk_owner
            if previous is None:
                zone["walk_dir"] = None
                zone["walk_issued"] = False
            else:
                for key in (
                    "walk_issued",
                    "walk_from",
                    "walk_dir",
                    "walk_target",
                    "walk_routed",
                    "walk_progress_at",
                    "issued_at",
                    "first_issue_at",
                    "first_progress_logged",
                    "obstacle_anchor",
                    "obstacle_since",
                    "detour_direction",
                    "detour_base",
                    "detour_side",
                    "walk_stall",
                    "stuck_log_at",
                    "logged",
                    "progress_log_at",
                ):
                    zone[key] = previous.get(key)
                if all(item[2] is not previous for item in covering):
                    previous["walk_issued"] = False
            self._walk_owner = zone
        zone["arena_planned"] = planned is not None
        self._update_walk(
            pm, bridge, zone, target, player, now, scene_address, hero, distance
        )
        return {"handled": True, "reason": "dodge", "skill_id": zone["skill_id"]}

    def _route_segment_allowed(self, a: Point, b: Point, covering: list[tuple]) -> bool:
        """Hook for mode-specific constraints on a planned escape leg."""
        return True

    def _direct_escape_target(
        self,
        player: tuple[float, float, float] | list[float],
        covering: list[tuple],
    ) -> tuple[tuple[float, float, float], dict[str, Any], float | None] | None:
        """Return the nearest already-computed safe exit when a mode requests it.

        Arena route candidates are useful around walls, but they can be much longer
        than the radial exit from a circle.  A dungeon adapter can mark a circle
        ``prefer_direct_escape`` so the combat loop leaves it and resumes attacking
        as soon as the boundary is crossed.
        """
        # 多个同时覆盖的技能交给联合出口规划；只对单个大圈使用径向短步，
        # 避免沿大圈方向重新穿过脚下炸弹或另一块范围。
        if len(covering) != 1:
            return None
        candidates: list[tuple[float, tuple[float, float, float], dict[str, Any], float | None]] = []
        for _deadline, _address, zone, target, distance, _required in covering:
            if not zone.get("prefer_direct_escape") or target is None:
                continue
            try:
                length = math.hypot(
                    float(target[0]) - float(player[0]),
                    float(target[2]) - float(player[2]),
                )
            except (TypeError, ValueError):
                continue
            if length < 0.05:
                continue
            # The endpoint must be outside every currently covering zone.
            endpoint = (float(target[0]), float(player[1]), float(target[2]))
            if not all(
                self._route_endpoint_safe(endpoint, item[2].get("_center"), item[2])
                for item in covering
                if item[2].get("_center") is not None
            ):
                continue
            direction = ((endpoint[0] - float(player[0])) / length,
                         (endpoint[2] - float(player[2])) / length)
            if not self._path_avoids_other_warnings(player, direction, length, covering):
                continue
            candidates.append((length, endpoint, zone, distance))
        if not candidates:
            return None
        _length, target, zone, distance = min(candidates, key=lambda item: item[0])
        return target, zone, distance

    def _route_corner_reach(self) -> float:
        return ARENA_CORNER_REACH

    def _route_corner_join_allowed(self, start: Point, target: Point, now: float) -> bool:
        return True

    def _route_endpoint_safe(self, player: Any, center: Any, zone: dict) -> bool:
        return not (self._aimed_contains(player, center, zone, float(zone.get("exit_margin", EXIT_MARGIN)))
                    if zone.get("aimed_geometry") else self._zone_escape(player, center, zone)[0])

    def _plan_arena_escape(self, player: Any, covering: list[tuple], now: float, *,
                           prefer_path: Callable[[tuple[Point, ...]], bool] | None = None) -> ArenaWalk | None:
        if not self._arena.paths:
            self._arena_walk = None
            return None
        start = (float(player[0]), float(player[2]))
        current = self._walk_owner or {}
        walk = self._arena_walk
        old_target = walk.target if walk else None
        self._arena_blocked = [block for block in self._arena_blocked if block[2] > now]
        zones = [({**zone, "walk_issued": True}, zone["_center"])
                 for _, _, zone, _, _, _ in covering if zone.get("_center") is not None]

        def is_safe(point: tuple[float, float]) -> bool:
            pos = (point[0], player[1], point[1])
            return all(self._route_endpoint_safe(pos, center, zone) for zone, center in zones)

        def segment_ok(a: tuple[float, float], b: tuple[float, float]) -> bool:
            length = math.dist(a, b)
            if length < 1e-6:
                return True
            direction = ((b[0] - a[0]) / length, (b[1] - a[1]) / length)
            if not self._route_segment_allowed(a, b, covering):
                return False
            for blocked_start, blocked_end, _ in self._arena_blocked:
                if math.dist(a, blocked_start) > 0.7:
                    continue
                length2 = math.dist(blocked_start, blocked_end)
                if length2 > 0 and sum(v * (end - begin) / length2 for v, begin, end in
                                       zip(direction, blocked_start, blocked_end)) > 0.92:
                    return False
            return self._path_avoids_other_warnings((a[0], player[1], a[1]), direction, length, covering)

        if walk is not None:
            path = walk.escape.path
            if (walk.leg < len(path) - 1 and math.dist(start, walk.target) <= self._route_corner_reach()
                    and segment_ok(start, path[walk.leg + 1])
                    and self._route_corner_join_allowed(start, path[walk.leg + 1], now)):
                # Hand over near the verified vertex, never skip a bend by metres.
                walk.leg += 1
                walk.progress, walk.progress_at = start, now
            target = walk.target
            if math.dist(walk.progress, target) - math.dist(start, target) >= OBSTACLE_PROGRESS:
                walk.progress, walk.progress_at = start, now
            elif (current.get("first_progress_logged") and current.get("walk_target") == target
                    and now - walk.progress_at >= ARENA_STALL_SECONDS
                    and math.dist(start, target) > ARENA_CORNER_REACH):
                self._arena_blocked.append((start, target, now + 2.0))
            remaining = (start, *path[walk.leg:])
            if (distance_to_leg(start, path[walk.leg - 1], target) <= JOIN_DISTANCE
                    and is_safe(walk.escape.end)
                    and all(segment_ok(a, b) for a, b in zip(remaining, remaining[1:]))):
                return walk

        source = covering[0][2].get("source_position")
        origin = None
        if has_horizontal(source):
            match = min(self._boss_origins, key=lambda pair: live_combat.unit_distance(source, pair[0]), default=None)
            home = match[1] if match and live_combat.unit_distance(source, match[0]) < 3.0 else source
            origin = (float(home[0]), float(home[2]))
        # An effect-only detection may already be late. Reserve longer detours
        # for early detections with time left to reach the wider exit.
        budget = 0.25 if any(not item[2].get("cast_zone") or item[0] - now < 1.5
                             for item in covering) else 1.25
        escape = choose_escape(self._arena.from_player(start), self._arena.paths, is_safe, segment_ok,
                               origin=origin, previous=old_target, room_budget=budget,
                               prefer_path=prefer_path)
        self._arena_walk = ArenaWalk(escape, start, now) if escape else None
        return self._arena_walk

    def _avoid_stalled_direction(self, player: Any, covering: list[tuple],
                                 direction: tuple[float, float], need: float,
                                 now: float) -> tuple[tuple[float, float], float]:
        """起步后长时间原地受阻时尝试侧向出圈，不在攻击起步期间误判。"""
        owner = self._walk_owner
        if not owner or not owner.get("first_progress_logged"):
            return direction, need
        pos = (float(player[0]), float(player[2]))
        anchor = owner.get("obstacle_anchor")
        since = owner.get("obstacle_since")
        if anchor is None or since is None or math.hypot(pos[0] - anchor[0], pos[1] - anchor[1]) >= OBSTACLE_PROGRESS:
            owner["obstacle_anchor"] = pos
            owner["obstacle_since"] = now
            owner.pop("detour_direction", None)
            owner.pop("detour_base", None)
            owner.pop("detour_side", None)
            return direction, need
        if now - float(since) >= OBSTACLE_CHECK_SECONDS:
            side = int(owner.get("detour_side") or 0) + 1
            owner["detour_side"] = side
            owner["obstacle_since"] = now
            base = owner.get("detour_base") or owner.get("walk_dir") or direction
            owner["detour_base"] = base
            rect = next((zone for _, _, zone, _, _, _ in covering
                         if zone.get("shape") == "rect" and zone.get("_center") is not None
                         and float(zone.get("width") or 0) > 0), None)
            axis = self._rect_axis_of(rect, rect["_center"], player) if rect else None
            if axis is not None:
                normal = (-float(axis[1]), float(axis[0]))
                sign = 1 if base[0] * normal[0] + base[1] * normal[1] >= 0 else -1
                # 保持朝原侧出圈，同时沿长轴斜行避障；不要穿过矩形掉头。
                along_sign = 1 if side % 2 else -1
                detour = ((normal[0] * sign + float(axis[0]) * along_sign) / math.sqrt(2),
                          (normal[1] * sign + float(axis[1]) * along_sign) / math.sqrt(2))
            else:
                sign = 1 if side % 2 else -1
                detour = (-base[1] * sign, base[0] * sign)
            owner["detour_direction"] = detour
            self._log(f"{owner['label']} 位移不足，尝试{'沿原侧斜向' if axis is not None else '侧向'}绕开障碍")
        detour = owner.get("detour_direction")
        if detour is None:
            return direction, need
        detour_need = max(
            (self._exit_distance(player, detour, zone.get("_center"), zone)
             for _, _, zone, _, _, _ in covering if zone.get("_center") is not None),
            default=float("inf"),
        )
        if not math.isfinite(detour_need):
            return direction, need
        return detour, detour_need

    @staticmethod
    def _verified_fan(zone: dict[str, Any]) -> tuple[float, float, float] | None:
        """Use sector geometry only when the producer explicitly supplies verified data.

        The angle is a half-angle in degrees; cast direction and table angle have
        not yet been validated, so neither is implicitly promoted to this format.
        """
        if zone.get("shape") != "fan":
            return None
        try:
            ax, az = map(float, zone["verified_fan_axis"])
            angle = float(zone["verified_fan_half_angle_deg"])
            norm = math.hypot(ax, az)
            if not all(map(math.isfinite, (ax, az, angle, norm))) or norm < 1e-6 or not 0 < angle <= 90:
                return None
            return ax / norm, az / norm, math.radians(angle)
        except (KeyError, TypeError, ValueError):
            return None

    @staticmethod
    def _fan_planes(fan: tuple[float, float, float]) -> tuple[tuple[float, float], tuple[float, float]]:
        ax, az, angle = fan
        sine, cosine = math.sin(angle), math.cos(angle)
        return ((ax * sine - az * cosine, az * sine + ax * cosine),
                (ax * sine + az * cosine, az * sine - ax * cosine))

    def _aimed_contains(self, player: Any, center: Any, zone: dict, margin: float) -> bool:
        fan = self._verified_fan(zone)
        if fan is not None:
            return aimed.swept_fan_contains(player, center, fan, float(zone["radius"]),
                                           float(zone.get("fan_forward_uncertainty") or 0), margin)
        if zone.get("shape") == "rect" and zone.get("axis"):
            return aimed.rect_contains(player, center, zone, margin)
        return math.hypot(player[0] - center[0], player[2] - center[2]) <= float(zone["radius"]) + margin

    def _report_recognition(
        self,
        zone: dict[str, Any],
        player: Any,
        center: Any,
        now: float,
    ) -> None:
        """只读模式：每个技能范围只报告一次识别与覆盖结果。"""
        if zone.get("recognition_logged"):
            return
        skill_id = int(zone.get("skill_id") or 0)
        source_address = int(zone.get("source_address") or 0)
        # 同一次技能可能挂多个特效实体：非红圈/炸弹在 1 秒内只报一条，
        # 避免同一技能连续刷屏；红圈和脚下炸弹每个落点都保留。
        if not (zone.get("warning") or zone.get("ground_bomb")):
            key = (source_address, skill_id)
            recent = self._recent_recognition.get(key)
            if recent is not None and now - recent < 1.0:
                zone["recognition_logged"] = True
                return
            self._recent_recognition[key] = now
        zone["recognition_logged"] = True
        inside, _target, distance = self._zone_escape(player, center, zone)
        # 出招动作先于技能消息/特效到达时，矩形/扇形的朝向只能靠模型朝向
        # 或「Boss→玩家」估算；此时覆盖判断只能算「可能」。
        early_axis_estimate = bool(
            zone.get("recognition_source") == "出招动作"
            and zone.get("shape") in ("rect", "fan")
            and not zone.get("rect_axis_from_message")
            and not zone.get("fan_axis_from_message")
        )
        uncertain = bool(
            zone.get("fallback")
            or zone.get("farm_unknown_direction")
            or zone.get("farm_target_unknown")
            or zone.get("rect_uncertain_axis")
            or zone.get("fan_forward_uncertainty")
            or early_axis_estimate
            or (zone.get("shape") in ("rect", "fan") and not zone.get("axis"))
        )
        if inside:
            coverage = "可能覆盖" if uncertain else "覆盖"
        else:
            coverage = "可能未覆盖" if uncertain else "未覆盖"
        source = str(
            zone.get("recognition_source")
            or ("技能开始" if zone.get("cast_zone") else "特效")
        )
        skill = self.catalog.skill(skill_id) if skill_id and self.catalog else None
        action = float(getattr(skill, "action_seconds", 0.0) or 0.0) if skill else 0.0
        hit = float(getattr(skill, "hit_seconds", 0.0) or 0.0) if skill else 0.0
        from tools.skill_recognition_log import skill_recognition

        distance_note = f"，距圈心={distance:.2f}m" if distance is not None else ""
        timing_note = f"，读条={action:.1f}s，命中={hit:.1f}s" if skill else ""
        category = zone.get("skill_category")
        category_note = f"，类别={category}" if category else ""
        line = (
            f"{skill_recognition(zone, source)}{category_note}{distance_note}"
            f"{timing_note}，角色={coverage}"
        )
        self._log(line)
        try:
            self._on_recognition(zone, player, inside, distance, line)
        except Exception:  # noqa: BLE001 — 只读监听回调异常不能影响识别。
            pass

    def _on_recognition(
        self,
        zone: dict[str, Any],
        player: Any,
        inside: bool,
        distance: float | None,
        line: str,
    ) -> None:
        """只读识别回调；探针等外部监听者可以覆盖。"""

    def _zone_escape(
        self,
        player: tuple[float, float, float] | list[float],
        center: Any,
        zone: dict[str, Any],
    ) -> tuple[bool, tuple[float, float, float] | None, float | None]:
        """按技能真实形状判断是否在范围内，并给出逃出点。

        - 圆形/扇形/米字：按半径径向逃（圆内径向就是最短出圈路径）；
        - 矩形：就近原则，比「到长边的距离」和「到短端的距离」，谁近往谁走；
        - 矩形朝向算不出来时按圆形保守处理：宁可多走，也不能漏躲。
        """
        radius = float(zone["radius"])
        fan = self._verified_fan(zone)
        if zone.get("aimed_geometry"):
            margin = float(zone.get("exit_margin", EXIT_MARGIN)) if zone.get("walk_issued") else INSIDE_TOLERANCE
            inside = self._aimed_contains(player, center, zone, margin)
            distance = math.hypot(player[0] - center[0], player[2] - center[2])
            if not inside:
                return False, None, distance
            axis = zone.get("axis")
            if axis is None:
                return True, escape_target(player, center, radius, fallback=self._escape_fallback(player, center, zone)), distance
            ax, az = axis
            directions = [(ax, az), (-ax, -az), (-az, ax), (az, -ax)]
            if fan is not None:
                directions.extend((-nx, -nz) for nx, nz in self._fan_planes(fan))
                if distance > 1e-6:
                    directions.append(((player[0] - center[0]) / distance, (player[2] - center[2]) / distance))
            need, direction = min((self._exit_distance(player, d, center, zone), d) for d in directions)
            return True, (player[0] + direction[0] * need, player[1], player[2] + direction[1] * need), distance
        if fan is not None:
            dx = float(player[0]) - float(center[0])
            dz = float(player[2]) - float(center[2])
            margin = float(zone.get("exit_margin", EXIT_MARGIN)) if zone.get("walk_issued") else INSIDE_TOLERANCE
            planes = self._fan_planes(fan)
            inside = math.hypot(dx, dz) <= radius + margin and all(dx * nx + dz * nz >= -margin for nx, nz in planes)
            # Compare the two sides, the tip, and the outer arc.  Plane normals
            # include paths toward and past the caster when those are shortest.
            directions = [(-nx, -nz) for nx, nz in planes]
            distance = math.hypot(dx, dz)
            if distance > 1e-6:
                directions.append((dx / distance, dz / distance))
                directions.append((-dx / distance, -dz / distance))
            direction = min(directions, key=lambda d: self._exit_distance(player, d, center, zone))
            need = self._exit_distance(player, direction, center, zone)
            target = (float(player[0]) + direction[0] * need, float(player[1]), float(player[2]) + direction[1] * need)
            return inside, target, distance
        axis = (
            self._rect_axis_of(zone, center, player)
            if zone.get("shape") == "rect" and float(zone.get("width") or 0) > 0
            else None
        )
        if axis is not None:
            width = float(zone["width"])
            length = float(zone.get("length") or radius)
            ux, uz = float(axis[0]), float(axis[1])
            dx = float(player[0]) - float(center[0])
            dz = float(player[2]) - float(center[2])
            along = dx * ux + dz * uz
            perp = -dx * uz + dz * ux
            # 特效坐标可能是「施法点」「目标点」或「矩形中点」，无法确定
            # 矩形朝哪一侧展开：按双向判断，宁可多躲一次也不漏躲。
            # 已经开始走位就一直走到「边界 + 余量」附近才算出圈，
            # 否则会在红圈边缘刹停（实机反馈「差一点点」）。
            walking = bool(zone.get("walk_issued"))
            margin = float(zone.get("exit_margin", EXIT_MARGIN)) if walking else INSIDE_TOLERANCE
            perp_limit = width / 2.0 + margin
            along_limit = length + margin
            inside = abs(along) <= along_limit and abs(perp) <= perp_limit
            # 就近原则：先看离长边（横向）近，还是离短端（沿轴）近。
            if max(0.0, length - abs(along)) < max(0.0, width / 2.0 - abs(perp)):
                direction = 1.0 if along >= 0 else -1.0
                move = direction * (length + RECT_MARGIN) - along
                target = (
                    float(player[0]) + ux * move,
                    float(player[1]),
                    float(player[2]) + uz * move,
                )
                return inside, target, abs(perp)
            side = 1.0 if perp >= 0 else -1.0
            offset = width / 2.0 + RECT_MARGIN
            target = (
                float(center[0]) + ux * along - uz * side * offset,
                float(player[1]),
                float(center[2]) + uz * along + ux * side * offset,
            )
            return inside, target, abs(perp)
        distance = live_combat.unit_distance(player, center)
        limit = radius + (
            float(zone.get("exit_margin", EXIT_MARGIN)) if zone.get("walk_issued") else INSIDE_TOLERANCE
        )
        inside = distance is None or distance <= limit
        target = escape_target(
            player,
            center,
            radius,
            fallback=self._escape_fallback(player, center, zone),
        )
        return inside, target, distance

    def _escape_fallback(
        self,
        player: tuple[float, float, float] | list[float],
        center: Any,
        zone: dict[str, Any],
    ) -> Any:
        """圈心正好压在脚下时的兜底方向点。

        炸弹圈心就在脚下时，「中心 → 玩家」方向退化成随机方向，
        容易一路跑到地图边缘；改成「远离最近的 BOSS」最稳。
        """
        try:
            near_center = (
                center is not None
                and math.hypot(
                    float(player[0]) - float(center[0]),
                    float(player[2]) - float(center[2]),
                )
                < 0.5
            )
        except (TypeError, ValueError):
            near_center = False
        if near_center:
            nearest = None
            nearest_distance = float("inf")
            for position in self._boss_positions:
                distance = live_combat.unit_distance(player, position)
                if distance is not None and distance > 0.5 and distance < nearest_distance:
                    nearest, nearest_distance = position, distance
            if nearest is not None:
                return nearest
        return zone.get("source_position")

    def _geometry_detail(
        self,
        player: tuple[float, float, float] | list[float],
        center: Any,
        zone: dict[str, Any],
    ) -> str:
        """一行几何信息，用于复盘「为什么这个范围没判定到脚下」。"""
        try:
            px, pz = float(player[0]), float(player[2])
            cx, cz = float(center[0]), float(center[2])
        except (TypeError, ValueError):
            return "中心未知"
        dx, dz = px - cx, pz - cz
        if zone.get("aimed_geometry") and zone.get("shape") == "fan" and self._verified_fan(zone):
            return (f"扇形 全角{zone['width']:.0f}°，距顶点 {math.hypot(dx, dz):.1f}m，"
                    f"顶点({cx:.1f},{cz:.1f})，朝向：{zone.get('aim_axis_source') or '未知'}")
        if zone.get("shape") == "rect" and float(zone.get("width") or 0) > 0:
            axis = self._rect_axis_of(zone, center, player)
            if axis is None:
                return (
                    f"矩形 长{float(zone.get('length') or 0):.0f}m "
                    f"宽{float(zone['width']):.0f}m，朝向未知，"
                    f"距中心 {math.hypot(dx, dz):.1f}m，中心({cx:.1f},{cz:.1f})"
                )
            ux, uz = float(axis[0]), float(axis[1])
            along = dx * ux + dz * uz
            perp = -dx * uz + dz * ux
            return (
                f"矩形 长{float(zone.get('length') or 0):.0f}m 宽{float(zone['width']):.0f}m，"
                f"沿轴 {along:.1f}m / 横偏 {perp:.1f}m，中心({cx:.1f},{cz:.1f})"
            )
        return (
            f"圆形 距中心 {math.hypot(dx, dz):.1f}m / 半径 {float(zone['radius']):.0f}m，"
            f"中心({cx:.1f},{cz:.1f})"
        )

    def _combined_escape(
        self,
        player: tuple[float, float, float] | list[float],
        covering: list[tuple],
    ) -> tuple[tuple[float, float], float] | None:
        """多圈重叠时的合并逃出方向：一条直线走出全部圈。

        候选方向取每个圈自己的逃出方向；对每个方向计算「沿它走多远才能
        同时离开所有圈」，选最短的那个。这样不会出现「先躲 A 再往回躲 B」
        的反复走位。上一个方向只要不比最优差 0.5m 就继续沿用，保持稳定。
        """
        candidates: list[tuple[float, float]] = []
        for _deadline, _address, _zone, target, _distance, _required in covering:
            try:
                dx = float(target[0]) - float(player[0])
                dz = float(target[2]) - float(player[2])
            except (TypeError, ValueError):
                continue
            length = math.hypot(dx, dz)
            if length > 0.05:
                unit = (dx / length, dz / length)
                if unit not in candidates:
                    candidates.append(unit)
        origin = None
        if self._boss_origins:
            source = covering[0][2].get("source_position")
            if has_horizontal(source):
                match = min(self._boss_origins, key=lambda pair: math.hypot(float(source[0]) - float(pair[0][0]), float(source[2]) - float(pair[0][2])))
                distance = live_combat.unit_distance(source, match[0])
                if distance is not None and distance < 3.0:
                    origin = match[1]
        if origin is not None:
            dx, dz = float(origin[0]) - float(player[0]), float(origin[2]) - float(player[2])
            length = math.hypot(dx, dz)
            if length > 0.05:
                candidates.append((dx / length, dz / length))
            candidates.extend([(-x, -z) for x, z in list(candidates)])
        # 多个圈重叠或靠近时，需要额外候选，避免径直穿过旁边的圈。
        if any(z.get("warning") and z.get("_center") is not None for z in self._zones.values()):
            candidates.extend((math.cos(i * math.pi / 8), math.sin(i * math.pi / 8)) for i in range(16))
        if not candidates:
            return None
        best: tuple[float, float] | None = None
        best_need = float("inf")
        best_score = float("inf")
        evaluated: list[tuple[tuple[float, float], float]] = []
        for direction in candidates:
            need = 0.0
            for _deadline, _address, zone, _target, _distance, _required in covering:
                center = zone.get("_center")
                if center is None:
                    continue
                need = max(need, self._exit_distance(player, direction, center, zone))
            if not math.isfinite(need):
                continue
            evaluated.append((direction, need))
        safe = [(d, n) for d, n in evaluated if self._path_avoids_other_warnings(player, d, n, covering)]
        if safe:
            evaluated = safe
        shortest = min((need for _, need in evaluated), default=float("inf"))
        for direction, need in evaluated:
            # 向出生点走若明显绕远，优先尽快逃离，避免穿过整个伤害范围。
            if need > shortest + 0.25:
                continue
            score = need
            if origin is not None:
                end_x = float(player[0]) + direction[0] * need
                end_z = float(player[2]) + direction[1] * need
                score += 0.8 * math.hypot(end_x - float(origin[0]), end_z - float(origin[2]))
            if score < best_score:
                best, best_need = direction, need
                best_score = score
        previous = self._walk_dir
        if origin is None and previous is not None and best is not None:
            prev_need = 0.0
            for _deadline, _address, zone, _target, _distance, _required in covering:
                center = zone.get("_center")
                if center is None:
                    continue
                prev_need = max(
                    prev_need, self._exit_distance(player, previous, center, zone)
                )
                if prev_need >= best_need + 0.5:
                    break
            if prev_need <= best_need + 0.5 and self._path_avoids_other_warnings(player, previous, prev_need, covering):
                best, best_need = previous, prev_need
        if best is None or not math.isfinite(best_need):
            # 该方向被某个矩形卡住（与长轴平行）：退回「走得最远」的圈。
            self._walk_dir = None
            return None
        self._walk_dir = best
        return best, max(0.0, best_need)

    def pursuit_crosses_warning(self, player: Any, target: Any) -> bool:
        if not aimed.world_point(player) or not aimed.world_point(target):
            return False
        dx, dz = float(target[0]) - float(player[0]), float(target[2]) - float(player[2])
        length = math.hypot(dx, dz)
        if length < 0.1:
            return False
        with self._lock:
            steps = max(1, math.ceil(length / 0.3))
            for zone in self._zones.values():
                center = zone.get('_center')
                if center is None:
                    continue
                for index in range(steps + 1):
                    point = (player[0] + dx * index / steps, player[1], player[2] + dz * index / steps)
                    if self._zone_escape(point, center, zone)[0]:
                        return True
            return False

    def _path_avoids_other_warnings(self, player: Any, direction: tuple[float, float],
                                    length: float, covering: list[tuple]) -> bool:
        """检查走位线段是否进入当前尚未覆盖角色的地面预警圈。"""
        active_ids = {id(item[2]) for item in covering}
        px, pz = float(player[0]), float(player[2])
        for zone in self._zones.values():
            center = zone.get("_center")
            if center is None or id(zone) in active_ids:
                continue
            if zone.get("aimed_geometry"):
                steps = max(1, math.ceil(length / 0.20))
                if any(self._aimed_contains((px + direction[0] * length * i / steps, player[1],
                                             pz + direction[1] * length * i / steps), center, zone,
                                            INSIDE_TOLERANCE) for i in range(steps + 1)):
                    return False
                continue
            if not (zone.get("warning") or zone.get("cast_zone") or zone.get("avoid_path")):
                continue
            if zone.get("shape") == "rect" or self._verified_fan(zone) is not None:
                steps = max(1, math.ceil(length / 0.20))
                if any(self._zone_escape((px + direction[0] * length * i / steps, player[1],
                                          pz + direction[1] * length * i / steps), center, zone)[0]
                       for i in range(steps + 1)):
                    return False
                continue
            dx, dz = float(center[0]) - px, float(center[2]) - pz
            t = max(0.0, min(length, dx * direction[0] + dz * direction[1]))
            if math.hypot(dx - t * direction[0], dz - t * direction[1]) <= float(zone["radius"]) + INSIDE_TOLERANCE:
                return False
        return True

    def _exit_distance(
        self,
        player: tuple[float, float, float] | list[float],
        direction: tuple[float, float],
        center: Any,
        zone: dict[str, Any],
    ) -> float:
        """沿 ``direction`` 走多远可以离开这个范围（米）；走不出去返回 inf。"""
        px, pz = float(player[0]), float(player[2])
        if zone.get("aimed_geometry") and zone.get("axis"):
            margin = max(INSIDE_TOLERANCE, float(zone.get("exit_margin", EXIT_MARGIN))) + 0.15
            if not self._aimed_contains(player, center, zone, margin):
                return 0.0
            # Both shapes (including the swept fan) are convex. Starting inside,
            # a ray crosses the boundary once. Bound the search beyond the shape.
            low, high = 0.0, 2 * (float(zone["radius"]) + float(zone.get("fan_forward_uncertainty") or 0)
                                  + float(zone.get("width") or 0) * (zone["shape"] == "rect") + margin) + 1
            for _ in range(11):
                mid = (low + high) / 2
                point = (px + direction[0] * mid, player[1], pz + direction[1] * mid)
                if self._aimed_contains(point, center, zone, margin):
                    low = mid
                else:
                    high = mid
            return high
        fan = self._verified_fan(zone)
        if fan is not None:
            dx, dz = px - float(center[0]), pz - float(center[2])
            radius = float(zone["radius"]) + MARGIN
            planes = self._fan_planes(fan)
            if math.hypot(dx, dz) >= radius or any(dx * nx + dz * nz <= -MARGIN for nx, nz in planes):
                return 0.0
            projection = -(dx * direction[0] + dz * direction[1])
            discriminant = projection * projection + radius * radius - dx * dx - dz * dz
            exits = [projection + math.sqrt(max(0.0, discriminant))]
            for nx, nz in planes:
                rate = direction[0] * nx + direction[1] * nz
                if rate < -1e-9:
                    exits.append((-MARGIN - dx * nx - dz * nz) / rate)
            return max(0.0, min(exits))
        axis = (
            self._rect_axis_of(zone, center, player)
            if zone.get("shape") == "rect" and float(zone.get("width") or 0) > 0
            else None
        )
        if axis is not None:
            ax, az = float(axis[0]), float(axis[1])
            nx, nz = -az, ax
            dx = px - float(center[0])
            dz = pz - float(center[2])
            along = dx * ax + dz * az
            perp = dx * nx + dz * nz
            length = float(zone.get("length") or zone["radius"])
            # 这里算的是「走位目标」的距离，必须和 ``escape_target`` 的
            # 余量一致（MARGIN/RECT_MARGIN），不能用出圈判定的 EXIT_MARGIN。
            along_limit = length + RECT_MARGIN
            perp_limit = float(zone["width"]) / 2.0 + RECT_MARGIN
            if abs(along) >= along_limit or abs(perp) >= perp_limit:
                return 0.0
            # 射线与矩形求交：沿这个方向先碰到哪个边，就走那么远。
            rate_along = direction[0] * ax + direction[1] * az
            rate_perp = direction[0] * nx + direction[1] * nz
            exits: list[float] = []
            for value, limit, rate in (
                (along, along_limit, rate_along),
                (perp, perp_limit, rate_perp),
            ):
                if abs(rate) < 0.05:
                    continue
                edge = limit if rate > 0 else -limit
                distance = (edge - value) / rate
                if distance >= 0.0:
                    exits.append(distance)
            if not exits:
                return float("inf")
            return min(exits)
        vx = float(center[0]) - px
        vz = float(center[2]) - pz
        projection = vx * direction[0] + vz * direction[1]
        perp2 = vx * vx + vz * vz - projection * projection
        radius = float(zone["radius"]) + MARGIN
        if perp2 >= radius * radius:
            return 0.0
        return max(0.0, projection + math.sqrt(max(0.0, radius * radius - perp2)))

    def _move_active(self, pm: Any) -> bool | None:
        """移动管理器是否还在推进这段走位；读不到返回 ``None``。"""
        manager = int(self._manager or 0)
        if pm is None or not manager:
            return None
        try:
            from tools.mail_object_reader import _read

            raw = _read(pm, manager + MOVE_ACTIVE_OFFSET, 1)
        except Exception:  # noqa: BLE001
            return None
        if not raw:
            return None
        return bool(raw[0])

    def _update_walk(
        self,
        pm: Any,
        bridge: Any,
        zone: dict[str, Any],
        target: tuple[float, float, float] | None,
        player: tuple[float, float, float] | list[float],
        now: float,
        scene_address: int,
        hero: int,
        distance: float | None,
    ) -> None:
        """持续走向圈外：角色在走就不重复下发，停住才重新下发。"""
        if target is None:
            return
        routed = bool(zone.get("arena_planned"))
        walk_dir = zone.get("walk_dir")
        if routed:
            # Compare the fixed waypoint, not the heading from a noisy position
            # sample. A new leg needs a command even if its heading barely changes.
            target_changed = zone.get("walk_target") != (target[0], target[2])
        else:
            # Emergency unplanned exits can move with the player; compare headings.
            dx = float(target[0]) - float(player[0])
            dz = float(target[2]) - float(player[2])
            length = math.hypot(dx, dz)
            target_changed = (length <= 0.05 or walk_dir is None
                              or dx * walk_dir[0] + dz * walk_dir[1] < 0.94 * length)
        target_changed = target_changed or routed != bool(zone.get("walk_routed"))
        last = zone.get("walk_from")
        moved = (0.0, 0.0)
        try:
            if last and len(last) >= 3:
                moved = (
                    float(player[0]) - float(last[0]),
                    float(player[2]) - float(last[2]),
                )
        except (TypeError, ValueError):
            moved = (0.0, 0.0)
        walked = math.hypot(moved[0], moved[1])
        # 只看「有没有动」不够：游戏里可能还在执行上一条朝怪走的指令，
        # 角色在动但方向是错的。必须确认位移方向朝着出圈方向。
        aligned = (
            walked > 0.0
            and walk_dir is not None
            and (moved[0] * walk_dir[0] + moved[1] * walk_dir[1]) / walked >= 0.5
        )
        if zone.get("walk_issued") and not target_changed:
            if walked >= WALK_PROGRESS and aligned:
                if not zone.get("first_progress_logged"):
                    zone["first_progress_logged"] = True
                    first_issue = zone.get("first_issue_at")
                    total = now - float(first_issue if first_issue is not None else now)
                    self._log(f"{zone['label']} 已实际起步：位移 {walked:.2f}m，距首次下发 {total:.2f}s")
                # 角色在走：记录进度。走位指令是脉冲式的，等游戏的 active
                # 归 0 再续发；active 还在推进时重复下发会打断插值（一走一顿）。
                zone["walk_from"] = (float(player[0]), float(player[1]), float(player[2]))
                zone["walk_stall"] = 0
                zone["walk_progress_at"] = now
                issued_at = float(zone.get("issued_at") or 0.0)
                elapsed = now - issued_at
                if elapsed < WALK_GRACE:
                    return
                active = self._move_active(pm)
                if active is True:
                    return
                if active is None and (routed or elapsed < WALK_REISSUE):
                    return
                self._issue_walk(
                    pm, bridge, zone, target, player, now, scene_address, hero, distance
                )
                return
            grace = WALK_GRACE if zone.get("first_progress_logged") else WALK_START_RETRY
            since = zone.get("issued_at")
            # 位移采样可能低于单次进度阈值；从最近一次确认的进度计时，
            # 避免普通直线牵引被过期的首次下发时间反复打断。
            if zone.get("walk_progress_at") is not None:
                since = zone["walk_progress_at"]
            if now - float(since or 0.0) < grace:
                # 刚下发，给游戏起步/转向时间。
                return
            zone["walk_stall"] = int(zone.get("walk_stall") or 0) + 1
            if now - float(zone.get("stuck_log_at") or 0.0) >= 1.0:
                zone["stuck_log_at"] = now
                self._log(
                    f"{zone['label']} 走位停顿，重新下发 {self._state_detail(pm)}"
                )
        self._issue_walk(pm, bridge, zone, target, player, now, scene_address, hero, distance)

    def _issue_walk(
        self,
        pm: Any,
        bridge: Any,
        zone: dict[str, Any],
        target: tuple[float, float, float],
        player: tuple[float, float, float] | list[float],
        now: float,
        scene_address: int,
        hero: int,
        distance: float | None,
    ) -> None:
        manager = int(self._manager or 0)
        if not manager:
            return
        before = (float(player[0]), float(player[1]), float(player[2]))
        stall = int(zone.get("walk_stall") or 0)
        # 尚未起步时优先持续直接牵引，避免攻击动作延迟期间反复启动 A*。
        attempt = 2 if stall >= 3 and zone.get("first_progress_logged") and not zone.get("arena_planned") else 0
        try:
            # 与自动打怪主循环互斥：躲避走位期间不允许它再下发寻路/攻击。
            with self.move_lock:
                if not self._actions_allowed():
                    return
                response = self._issue_move(
                    pm, bridge, manager, target, before, attempt, scene_address, hero
                )
        except Exception as exc:  # noqa: BLE001
            if now - self._last_error_at >= 10.0:
                self._last_error_at = now
                self._log(f"躲技能移动失败：{exc}")
            zone["walk_issued"] = False
            return
        if self._path_move is not None:
            from tools.live_pathing import move_command_accepted
            accepted = (bool(response["moved"]) if isinstance(response, dict) and "moved" in response
                        else move_command_accepted(response))
            if not accepted:
                # 明确拒绝不是起步。下一次扫描立即重试，不等待进度宽限或触发绕障。
                zone["walk_issued"] = False
                zone.setdefault("first_issue_at", now)
                if not zone.get("rejection_logged"):
                    zone["rejection_logged"] = True
                    self._log(f"{zone['label']} 走位未起步，下轮重试：{response}")
                return
        zone["walk_issued"] = True
        zone["walk_from"] = before
        zone["walk_target"] = (target[0], target[2])
        zone["walk_routed"] = bool(zone.get("arena_planned"))
        zone["walk_progress_at"] = None
        try:
            dx = float(target[0]) - before[0]
            dz = float(target[2]) - before[2]
            length = math.hypot(dx, dz)
            zone["walk_dir"] = (dx / length, dz / length) if length > 0.05 else None
        except (TypeError, ValueError):
            zone["walk_dir"] = None
        # 目标计算和 bridge 调用均可能耗时；宽限期从实际下发完成开始。
        zone["issued_at"] = time.monotonic() if self._enabled else now
        if zone.get("first_issue_at") is None:
            zone["first_issue_at"] = zone["issued_at"]
        if not zone.get("move_response_logged"):
            zone["move_response_logged"] = True
            self._log(f"{zone['label']} 走位已下发：起点 {before}，目标 {target}，响应 {response}")
        if not zone.get("logged"):
            zone["logged"] = True
            detail = f"距中心 {distance:.1f}m" if distance is not None else "中心未知"
            self._log(
                f"躲技能 {zone['label']}：半径 {float(zone['radius']):.0f}m，"
                f"{detail}，持续走到圈外"
            )

    def _force_move_state(self, pm: Any, zone: dict[str, Any]) -> None:
        """把移动管理器拨回「移动态」，让 ``OnUpdate`` 真正驱动位移。

        ``HeroMoveControlManager.MoveState`` 是枚举（+20）。实机对比：
        ``move_state=1`` 时 ``StartMoveByPoint`` 能驱动位移，
        ``move_state=2`` 时指令石沉大海——而且和动画状态无关（
        ``anim=zhandoudaiji`` 待机时也会卡在 2），所以这里不加动画判断。
        只在状态不是 1 时写，平时完全不碰，避免影响正常走位。
        """
        manager = int(self._manager or 0)
        if pm is None or not manager:
            return
        try:
            from tools.mail_object_reader import _read

            raw = _read(pm, manager + MOVE_STATE_OFFSET, 4)
            if not raw or len(raw) != 4:
                return
            state = int.from_bytes(raw, "little", signed=False)
            if state == 1:
                return
            pm.write(
                manager + MOVE_STATE_OFFSET,
                (1).to_bytes(4, "little"),
                reason="skill dodge: resume move state",
            )
            # IsActiveState 必须同时为 1，OnUpdate 才会推进 TargetPoint。
            pm.write(
                manager + MOVE_ACTIVE_OFFSET,
                b"\x01",
                reason="skill dodge: keep move active",
            )
        except Exception:  # noqa: BLE001
            return
        if not zone.get("move_state_logged"):
            zone["move_state_logged"] = True
            self._log(f"移动被拒（move_state={state}），已拨回移动态")

    def _break_attack_animation(self, pm: Any, zone: dict[str, Any]) -> None:
        """把角色正在播放的攻击/施法动作快进结束，立刻恢复可移动。

        游戏在动作播放期间会拒绝 ``StartMoveByPoint``（实测 ``active=0``、
        动作名 ``man_gong@attack1`` 持续 1~2 秒）。只清
        ``AnimWaitInfo.start_time``：它是这次动作的等待起点（毫秒），置 0 后
        本次动作立即完成。读到指针量级的值就不动，避免写坏引用字段。
        """
        hero = int(self._hero or 0)
        if pm is None or not hero:
            return
        anim_name = ""
        try:
            if self._anim_reader is None:
                from tools.skill_runtime import AnimationReader

                self._anim_reader = AnimationReader(pm)
                self._anim_pid = int(getattr(pm, "process_id", 0) or 0)
            reader = self._anim_reader
            info = reader.read(hero)
            if not info:
                return
            anim_name = str(info.get("anim_name") or "")
            if int(info.get("type_state") or 0) != 5:
                return
            component = reader.component(hero)
            if not component:
                return
            from tools.mail_object_reader import _read_i64, _read_ptr
            from tools.skill_runtime import (
                ANIM_WAIT_INFO_OFFSET,
                ANIM_WAIT_START_OFFSET,
            )

            wait = int(_read_ptr(pm, component + ANIM_WAIT_INFO_OFFSET) or 0)
            if not wait:
                # 玩家角色的 AnimWaitInfo 指针可能为空：退回到「清动画状态」。
                self._log_anim_layout(pm, component, zone)
                self._reset_anim_state(pm, component, info, zone)
                return
            start = int(_read_i64(pm, wait + ANIM_WAIT_START_OFFSET) or 0)
            # start_time 可能是「进程启动后的毫秒数」（几百万）或 Unix 毫秒
            # （1.7e12），两者都合法；只排除 0/负数/指针量级（≈1.4e14）。
            if not 0 < start < 10**14:
                self._reset_anim_state(pm, component, info, zone)
                self._log_anim_skip(zone, info, start)
                return
            if self._broken_wait == (wait, start):
                return
            self._broken_wait = (wait, start)
            pm.write(
                wait + ANIM_WAIT_START_OFFSET,
                b"\x00" * 8,
                reason="skill dodge: finish attack animation",
            )
        except Exception:  # noqa: BLE001
            return
        if not zone.get("anim_broken"):
            zone["anim_broken"] = True
            self._log(f"打断攻击动作 {anim_name}，立刻走位")

    def _reset_anim_state(
        self,
        pm: Any,
        component: int,
        info: dict[str, Any],
        zone: dict[str, Any],
    ) -> bool:
        """兜底：把 ``AnimTypeState`` 清 0（None），让移动状态机不再认为在攻击。

        ``AnimWaitInfo`` 指针为空时没有别的可靠字段可写；枚举清 0 不涉及
        指针解引用。游戏会按动画状态每帧改回去，所以这里按时间节流重复写
        （0.3s 一次），否则清一次之后马上又被恢复成「技能中」。
        """
        from tools.mail_object_reader import _read_i32
        from tools.skill_runtime import ANIM_TYPE_STATE_OFFSET

        if int(info.get("type_state") or 0) != 5 or not component:
            return False
        now = time.monotonic()
        if now - float(self._state_reset_at or 0.0) < 0.3:
            return False
        self._state_reset_at = now
        try:
            pm.write(
                component + ANIM_TYPE_STATE_OFFSET,
                b"\x00" * 4,
                reason="skill dodge: clear AnimTypeState",
            )
        except Exception:  # noqa: BLE001
            return False
        if not zone.get("anim_broken"):
            zone["anim_broken"] = True
            self._log(
                f"强制结束动作 {info.get('anim_name') or ''}"
                f"（type_state → {int(_read_i32(pm, component + ANIM_TYPE_STATE_OFFSET) or 0)}）"
            )
        return True

    def _log_anim_layout(
        self,
        pm: Any,
        component: int,
        zone: dict[str, Any],
    ) -> Any:
        """``wait_info`` 读成空时输出一次组件原始字节，便于核对偏移。"""
        now = time.monotonic()
        if now - float(zone.get("anim_log_at") or 0.0) < 5.0:
            return
        zone["anim_log_at"] = now
        try:
            from tools.mail_object_reader import _read

            raw = _read(pm, component + 184, 48) or b""
        except Exception:  # noqa: BLE001
            raw = b""
        self._log(
            "攻击动作无法快进：wait_info 为空，组件 0x%X 原始字节 %s"
            % (component, raw.hex())
        )

    def _log_anim_skip(
        self,
        zone: dict[str, Any],
        info: dict[str, Any],
        start: int,
    ) -> None:
        """动作读出来但不敢写时输出一次现场参数，便于校准偏移。"""
        now = time.monotonic()
        if now - float(zone.get("anim_log_at") or 0.0) < 2.0:
            return
        zone["anim_log_at"] = now
        self._log(
            "攻击动作无法快进："
            f"state={info.get('type_state')} start={start} "
            f"speed={info.get('speed')} "
            f"wait={info.get('wait_name') or ''} "
            f"anim={info.get('anim_name') or ''}"
        )

    def _stop_walk(
        self,
        bridge: Any,
        player: tuple[float, float, float] | list[float],
        now: float,
    ) -> None:
        """出圈后把角色叫停：最后一条走位指令会走到「半径+余量」，
        不撤销就会多跑半米到一米。把终点设成脚下即可立刻停住。
        """
        manager = int(self._manager or 0)
        if not manager or self._walk_owner is None:
            return
        try:
            with self.move_lock:
                if not self._actions_allowed():
                    return
                response = bridge.hero_start_move_by_point(
                    manager_address=manager,
                    target=(
                        float(player[0]),
                        float(player[1]),
                        float(player[2]),
                    ),
                )
                self._log(f"出范围后请求停止走位：位置 {tuple(round(float(v), 2) for v in player)}，响应 {response}")
        except Exception:  # noqa: BLE001
            return

    def _refresh_player(
        self,
        pm: Any,
        bridge: Any,
    ) -> tuple[float, float, float] | None:
        try:
            from tools.live_movement import resolve_hero_move_binding

            binding = resolve_hero_move_binding(pm, bridge)
        except Exception:  # noqa: BLE001
            return None
        self._manager = int(binding.manager)
        self._transform = int(getattr(binding, "transform", 0) or 0)
        return tuple(float(value) for value in binding.position)

    # ── 走位 ──────────────────────────────────────────────────

    def _issue_move(
        self,
        pm: Any,
        bridge: Any,
        manager: int,
        target: tuple[float, float, float],
        before: tuple[float, float, float],
        attempt: int,
        scene_address: int,
        hero: int,
    ) -> Any:
        """有共享寻路钩子时优先 A*，无路用 ≤3m 短直步兜底；无钩子保留原逻辑。"""
        if self._path_move is not None:
            # 旧的瞬移副本躲避 walk() 每次下发前都会先解除残留普攻动作与
            # MoveState=2；改成共享步行后漏了这一步，StartMoveByPoint 会返回
            # active=0 或走两步就被攻击姿态卡住（实机 12:51 矩形只挪了 0.24m
            # 就停顿，随后被砸中）。FarmDodge 重写了 _issue_move 自己处理，
            # 这里只影响使用共享寻路钩子的步行躲避（副本）。
            state = self._walk_owner if isinstance(self._walk_owner, dict) else {}
            self._break_attack_animation(pm, state)
            self._force_move_state(pm, state)
            # 首次打断攻击只等一帧，续步不再为起步重复阻塞。
            if state.get("first_issue_at") is None:
                time.sleep(0.035)
            detected = None
            if scene_address and hero:
                try:
                    detected = self._path_move(
                        pm, bridge, before, (float(target[0]), float(target[2])),
                        scene_address, hero,
                    )
                except Exception:  # noqa: BLE001
                    detected = None
            if detected is not None:
                if not (isinstance(detected, dict) and detected.get("reason") == "move-inactive"
                        and detected.get("waypoint")):
                    return detected
                # 已有可达路线但客户端拒绝移动，重发原安全路点，不切成 3m 直线。
                move_target = tuple(detected["waypoint"])
            else:
                dx, dz = float(target[0]) - before[0], float(target[2]) - before[2]
                ratio = min(1.0, 3.0 / max(math.hypot(dx, dz), 0.01))
                move_target = (before[0] + dx * ratio, float(target[1]), before[2] + dz * ratio)
                response = bridge.hero_start_move_by_point(
                    manager_address=int(manager), target=move_target)
                from tools.live_pathing import move_command_accepted
                if move_command_accepted(response):
                    return response
            time.sleep(0.035)
            self._break_attack_animation(pm, state)
            self._force_move_state(pm, state)
            return bridge.hero_start_move_by_point(manager_address=int(manager), target=move_target)
        if attempt >= 2 and scene_address and hero:
            try:
                from tools.live_pathing import step_move_toward

                return step_move_toward(
                    pm,
                    bridge,
                    scene_address,
                    hero,
                    before,
                    (float(target[0]), float(target[2])),
                    stop_distance=1.0,
                )
            except Exception:  # noqa: BLE001
                pass
        return bridge.hero_start_move_by_point(
            manager_address=int(manager),
            target=(
                float(target[0]),
                float(target[1]),
                float(target[2]),
            ),
        )

    def _state_detail(self, pm: Any) -> str:
        """失败时输出移动/动画状态，便于定位是攻击锁还是碰撞阻挡。"""
        from tools.mail_object_reader import _read, _read_i64

        parts: list[str] = []
        if self._manager:
            try:
                active = _read(pm, self._manager + MOVE_ACTIVE_OFFSET, 1)
                can_move = _read(pm, self._manager + MOVE_CAN_MOVE_OFFSET, 1)
                move_state = _read(pm, self._manager + MOVE_STATE_OFFSET, 1)
                parts.append(
                    "active=%s can_move=%s move_state=%s"
                    % (
                        active[0] if active else "?",
                        can_move[0] if can_move else "?",
                        move_state[0] if move_state else "?",
                    )
                )
                attack_target = _read_i64(pm, self._manager + MOVE_ATTACK_TARGET_OFFSET)
                parts.append(f"attack_target={int(attack_target or 0)}")
            except Exception:  # noqa: BLE001
                pass
        if self._hero:
            try:
                from tools.skill_runtime import AnimationReader

                pid = int(getattr(pm, "process_id", 0) or 0)
                if self._anim_reader is None or self._anim_pid != pid:
                    self._anim_reader = AnimationReader(pm)
                    self._anim_pid = pid
                info = self._anim_reader.read(self._hero) or {}
                name = info.get("anim_name") or info.get("wait_name") or "-"
                parts.append(
                    f"anim_state={info.get('type_state')} anim={name}"
                )
            except Exception:  # noqa: BLE001
                pass
        return " ".join(parts)
