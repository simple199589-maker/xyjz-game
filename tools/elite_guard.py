# -*- coding: utf-8 -*-
"""精英处理：避让与红圈躲避。

- 精英识别：命中离线配置表，或最大生命 ≥ ``ELITE_HP_THRESHOLD``。
- ``avoid``：进入仇恨范围就后撤到「仇恨 + 5m」外，精英离开后再回到触发点。
- ``fight``：照常攻击，扫描 ``FX_*RangeBomb*YuJing*`` 地面预警，站在圈内
  就跑到「半径 + 2m」外；圈心压在脚下时沿垂直方向闪避。

只读游戏内存，并通过 bridge 下发 ``HeroMoveControlManager.StartMoveByPoint``
走位，不瞬移。调用方必须传入**渲染坐标**（Transform），``Unit.position``
会滞后 10~15m。

dev 面板与正式会话共用这套内核；各自只负责把结果接到自己的日志/状态里。

@author by zb
"""
from __future__ import annotations

import json
import math
import time
from typing import Any, Callable

from tools import live_combat

ELITE_MODES = ("ignore", "avoid", "fight")
MODE_LABELS = {
    "ignore": "不处理",
    "avoid": "避让",
    "fight": "攻击+躲技能",
}
LABEL_MODES = {label: mode for mode, label in MODE_LABELS.items()}

HATE_MIN = 5.0
HATE_MAX = 60.0
AVOID_MARGIN = 5.0
AVOID_CLEAR_DELAY = 2.0
AVOID_RETURN_RADIUS = 2.5
MOVE_INTERVAL = 1.5
DODGE_STEP = 7.0
DODGE_MIN_INTERVAL = 0.4
PENDING_SECONDS = 6.0
DEFAULT_RADIUS = 10.0
WARN_PATH_LIMIT = 300
WARN_SEEN_LIMIT = 512


def normalize_mode(value: Any) -> str:
    """接受 ``ignore/avoid/fight`` 或中文标签，未知值按 ``ignore``。"""
    text = str(value or "").strip()
    lowered = text.lower()
    if lowered in ELITE_MODES:
        return lowered
    return LABEL_MODES.get(text, "ignore")


def clamp_hate(value: Any, default: float = 20.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return max(HATE_MIN, min(HATE_MAX, number))


def warning_radius(path: str) -> float:
    """从 ``FX_RangeBomb_YuJing_N`` 估算圈半径（N 通常对应米的量级）。"""
    import re

    match = re.search(r"YuJing_(\d+)", str(path))
    if match:
        try:
            return max(3.0, min(25.0, float(int(match.group(1)))))
        except (TypeError, ValueError):
            pass
    return DEFAULT_RADIUS


def has_horizontal(value: Any) -> bool:
    """位置向量是否带有效 x/z（预警圈常只有 y，不能当圈心）。"""
    if not value or len(value) < 3:
        return False
    try:
        return abs(float(value[0])) > 0.01 or abs(float(value[2])) > 0.01
    except (TypeError, ValueError):
        return False


def retreat_point(
    player: tuple[float, float, float] | list[float],
    threat: Any,
    distance: float,
) -> tuple[float, float, float] | None:
    """从威胁点沿「威胁→玩家」方向再退 ``distance`` 米的落点。"""
    if not threat or len(threat) < 3:
        return None
    try:
        px, pz = float(player[0]), float(player[2])
        tx, tz = float(threat[0]), float(threat[2])
    except (TypeError, ValueError, IndexError):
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


def _disk_log(tag: str, message: str) -> None:
    try:
        from app.core.logging import disk_log

        disk_log(tag, message)
    except Exception:  # noqa: BLE001
        pass


def _parse_entities(entities: Any) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    rows: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for row in entities or []:
        if not isinstance(row, dict):
            continue
        try:
            fields = json.loads(str(row.get("fields") or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(fields, dict):
            rows.append((row, fields))
    return rows


class EliteGuard:
    """有状态的精英避让/红圈躲避内核。

    每次自动打怪循环调用一次 :meth:`tick`；返回 ``handled=True`` 表示本次
    已经接管移动（避让或躲技能），调用方本 tick 不应再选怪/攻击。
    """

    def __init__(self, log: Callable[[str], None] | None = None) -> None:
        self._log = log or (lambda _message: None)
        self.reset()

    def reset(self) -> None:
        """停止/重开自动打怪时清掉目标与预警状态。"""
        self._elite_hp: dict[int, bool] = {}
        self._warn_seen: dict[int, int] = {}
        self._effect_paths: set[str] = set()
        self._pending: dict[int, dict[str, Any]] = {}
        self._dodge_side = 1
        self._avoiding = False
        self._avoid_anchor: tuple[float, float, float] | None = None
        self._avoid_clear_at = 0.0
        self._last_move_at = 0.0
        self._last_error_at = 0.0

    # ── 入口 ──────────────────────────────────────────────────

    def tick(
        self,
        pm: Any,
        bridge: Any,
        hero: int,
        player: tuple[float, float, float] | list[float],
        entities: Any,
        *,
        mode: Any,
        hate_radius: Any = 20.0,
        now: float | None = None,
    ) -> dict[str, Any]:
        """处理一个 tick；``entities`` 为任务快照的实体行列表。"""
        resolved = normalize_mode(mode)
        if resolved == "ignore" or not player or len(player) < 3:
            return {"handled": False, "mode": resolved}
        moment = time.monotonic() if now is None else float(now)
        rows = _parse_entities(entities)
        if resolved == "avoid":
            return self._handle_avoid(pm, bridge, player, rows, hate_radius, moment)
        return self._handle_dodge(pm, bridge, hero, player, rows, moment)

    # ── 精英避让 ──────────────────────────────────────────────

    def _handle_avoid(
        self,
        pm: Any,
        bridge: Any,
        player: tuple[float, float, float] | list[float],
        rows: list[tuple[dict[str, Any], dict[str, Any]]],
        hate_radius: Any,
        now: float,
    ) -> dict[str, Any]:
        hate = clamp_hate(hate_radius)
        elite_items: list[tuple[float, dict[str, Any], dict[str, Any]]] = []
        for row, fields in rows:
            if fields.get("config_type") != 3 or fields.get("is_dead"):
                continue
            distance = live_combat.unit_distance(player, fields.get("position"))
            if distance is None or not self._is_elite(pm, fields):
                continue
            elite_items.append((distance, row, fields))
        near = [item for item in elite_items if item[0] <= hate]
        if near:
            self._avoid_clear_at = 0.0
            distance, row, fields = min(near, key=lambda item: item[0])
            if not self._avoiding:
                self._avoiding = True
                self._avoid_anchor = (
                    float(player[0]),
                    float(player[1]),
                    float(player[2]),
                )
                self._log(f"发现精英 {row.get('name')}（{distance:.1f}m），开始避让")
            if now - self._last_move_at >= MOVE_INTERVAL:
                target = retreat_point(
                    player, fields.get("position"), hate + AVOID_MARGIN
                )
                if target and self._move_to(pm, bridge, target, now):
                    self._log(
                        f"避让精英 {row.get('name')}：后撤到 "
                        f"{hate + AVOID_MARGIN:.0f}m 外"
                    )
            return {
                "handled": True,
                "mode": "avoid",
                "reason": "elite-near",
                "name": row.get("name"),
                "distance": round(distance, 2),
            }
        if not self._avoiding:
            return {"handled": False, "mode": "avoid"}
        remaining = [
            item for item in elite_items if item[0] <= max(hate * 2.5, 60.0)
        ]
        if remaining:
            self._avoid_clear_at = 0.0
            return {"handled": True, "mode": "avoid", "reason": "elite-far"}
        if not self._avoid_clear_at:
            self._avoid_clear_at = now + AVOID_CLEAR_DELAY
            self._log("精英已离开仇恨范围，准备回到触发点")
        if now < self._avoid_clear_at:
            return {"handled": True, "mode": "avoid", "reason": "wait-clear"}
        anchor = self._avoid_anchor
        if anchor is None:
            self._avoiding = False
            return {"handled": False, "mode": "avoid"}
        remaining_distance = live_combat.unit_distance(player, anchor)
        if remaining_distance is not None and remaining_distance <= AVOID_RETURN_RADIUS:
            self._avoiding = False
            self._avoid_clear_at = 0.0
            self._avoid_anchor = None
            self._log("已回到触发点，继续自动打怪")
            return {"handled": False, "mode": "avoid"}
        if now - self._last_move_at >= MOVE_INTERVAL:
            self._move_to(pm, bridge, anchor, now)
        return {"handled": True, "mode": "avoid", "reason": "returning"}

    # ── 红圈躲避 ──────────────────────────────────────────────

    def _handle_dodge(
        self,
        pm: Any,
        bridge: Any,
        hero: int,
        player: tuple[float, float, float] | list[float],
        rows: list[tuple[dict[str, Any], dict[str, Any]]],
        now: float,
    ) -> dict[str, Any]:
        units = [hero]
        positions_by_id: dict[int, Any] = {}
        address_positions: dict[int, Any] = {hero: player}
        address_names: dict[int, str] = {hero: "玩家"}
        for row, fields in rows:
            unit_id = int(fields.get("unit_id") or 0)
            position = fields.get("position")
            positions_by_id[unit_id] = position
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
        if len(self._warn_seen) > WARN_SEEN_LIMIT:
            self._warn_seen.clear()
        if len(self._effect_paths) > WARN_PATH_LIMIT:
            self._effect_paths.clear()

        effects: list[dict[str, Any]] = []
        for unit in units:
            if not unit:
                continue
            since = self._warn_seen.get(unit)
            try:
                max_key, found = live_combat.read_warning_effects(pm, unit, since)
            except Exception:  # noqa: BLE001
                continue
            self._warn_seen[unit] = max_key
            for effect in found:
                effect["source"] = unit
                effect["source_position"] = address_positions.get(unit)
                effect["source_name"] = address_names.get(unit, "")
                path = str(effect.get("path") or "")
                if path and path not in self._effect_paths:
                    self._effect_paths.add(path)
                    _disk_log(
                        "精英特效",
                        f"新特效 {path} source={effect.get('source_name')} "
                        f"center={effect.get('center')} "
                        f"unit_pos={effect.get('unit_position')} "
                        f"owner=0x{int(effect.get('owner') or 0):X} "
                        f"scale={effect.get('scale')}",
                    )
                if effect.get("is_warning") and effect.get("effect"):
                    self._pending[int(effect["effect"])] = {
                        "first_seen": now,
                        "source": int(effect.get("source") or 0),
                        "direction": None,
                        "moved_at": 0.0,
                        "logged": False,
                        "radius": None,
                    }

        for address, state in list(self._pending.items()):
            age = now - float(state.get("first_seen") or 0.0)
            if age > PENDING_SECONDS:
                self._pending.pop(address, None)
                continue
            try:
                effect = live_combat.read_effect_snapshot(pm, address)
            except Exception:  # noqa: BLE001
                effect = None
            if not effect or not effect.get("is_warning"):
                self._pending.pop(address, None)
                continue
            radius = float(
                state.get("radius")
                or warning_radius(str(effect.get("path") or ""))
            )
            state["radius"] = radius
            source_position = address_positions.get(int(state.get("source") or 0))
            center = effect.get("center")
            if not has_horizontal(center):
                center = effect.get("unit_position")
            if not has_horizontal(center):
                owner = int(effect.get("owner") or 0)
                center = address_positions.get(owner) or positions_by_id.get(owner)
            if not has_horizontal(center):
                center = source_position
            center_valid = has_horizontal(center)
            circle_distance: float | None = None
            if center_valid:
                circle_distance = live_combat.unit_distance(player, center)
                if circle_distance is not None and circle_distance > radius + 1.0:
                    # 已经走出圈：停止跑位，恢复打怪。
                    self._pending.pop(address, None)
                    continue
            elif age < 1.0:
                # 特效创建当帧还没有世界坐标，等下一帧再读。
                continue
            if center_valid:
                dx = float(player[0]) - float(center[0])
                dz = float(player[2]) - float(center[2])
                length = math.hypot(dx, dz)
                if length < 0.5:
                    # 圈心压在脚下：以「玩家→预警来源」的垂直方向闪避。
                    if has_horizontal(source_position):
                        rx = float(source_position[0]) - float(player[0])
                        rz = float(source_position[2]) - float(player[2])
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
                    if not has_horizontal(source_position):
                        self._pending.pop(address, None)
                        continue
                    dx = float(source_position[0]) - float(player[0])
                    dz = float(source_position[2]) - float(player[2])
                    length = math.hypot(dx, dz)
                    if length < 0.1:
                        dx, dz, length = 1.0, 0.0, 1.0
                    self._dodge_side *= -1
                    side = float(self._dodge_side)
                    direction = (-dz / length * side, dx / length * side)
                    state["direction"] = direction
                target = (
                    float(player[0]) + direction[0] * DODGE_STEP,
                    float(player[1]),
                    float(player[2]) + direction[1] * DODGE_STEP,
                )
                label = "左右闪避"
            if now - float(state.get("moved_at") or 0.0) < DODGE_MIN_INTERVAL:
                return {"handled": True, "mode": "fight", "reason": "dodging"}
            if self._move_to(pm, bridge, target, now):
                state["moved_at"] = now
                if not state.get("logged"):
                    state["logged"] = True
                    detail = (
                        f"半径 {radius:.0f}m，距圈心 {circle_distance:.1f}m"
                        if center_valid and circle_distance is not None
                        else "圈心/半径未读到，先横向闪避"
                    )
                    self._log(f"红圈预警：{label}（{detail}）")
            return {"handled": True, "mode": "fight", "reason": "dodge"}
        return {"handled": False, "mode": "fight"}

    # ── 基础能力 ──────────────────────────────────────────────

    def _is_elite(self, pm: Any, fields: dict[str, Any]) -> bool:
        """精英识别：配置 ID 命中离线表，或最大生命 ≥ 阈值。"""
        config_id = int(fields.get("config_id") or 0)
        if live_combat.is_elite_config(config_id):
            return True
        if config_id and config_id in self._elite_hp:
            return self._elite_hp[config_id]
        try:
            address = int(str(fields.get("unit_address") or "0"), 0)
        except (TypeError, ValueError):
            return False
        health = live_combat.read_unit_health(pm, address) if address else None
        verdict = bool(health and health[1] >= live_combat.ELITE_HP_THRESHOLD)
        if config_id:
            self._elite_hp[config_id] = verdict
        return verdict

    def _move_to(
        self,
        pm: Any,
        bridge: Any,
        target: tuple[float, float, float],
        now: float,
    ) -> bool:
        """用 ``HeroMoveControlManager.StartMoveByPoint`` 走位（不是瞬移）。"""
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
            if now - self._last_error_at >= 10.0:
                self._last_error_at = now
                self._log(f"精英移动失败：{exc}")
            return False
        self._last_move_at = now
        return True
