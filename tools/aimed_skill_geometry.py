# -*- coding: utf-8 -*-
"""Read-only caster pose and geometry for Boss skills aimed from the caster."""
from __future__ import annotations

import json
import math
import struct
from typing import Any

from tools.elite_guard import has_horizontal

FAN_LIANG_FAN = 521162
FAN_LIANG_RECT = 521163
FAN_LIANG_BOMB = 521164
AIMED_SKILLS = {FAN_LIANG_FAN, FAN_LIANG_RECT}
FAN_ORIGIN_ADVANCE = 3.0
FAN_LIANG_LEGACY_SKILLS = {"fan": FAN_LIANG_FAN, "rect": FAN_LIANG_RECT, "bomb": FAN_LIANG_BOMB}
_FAN_LIANG_MARKERS = (("fan", "扇形"), ("rect", "矩形"), ("bomb", "炸弹"))


def resolve_fan_liang_skills(catalog: Any) -> dict[str, int]:
    """按技能表描述定位范亮极的各招编号，游戏改号后无需硬编码。

    返回 ``fan/rect/bomb``；技能表里找不到范亮极时沿用旧编号，保持
    旧版配置表和离线合成目录可用。
    """
    found: dict[str, int] = {}
    skills = getattr(catalog, "skills", None)
    if isinstance(skills, dict):
        for raw_id, skill in sorted(skills.items()):
            try:
                skill_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            text = f"{getattr(skill, 'name', '') or ''}{getattr(skill, 'description', '') or ''}"
            if "范亮极" not in text:
                continue
            for key, marker in _FAN_LIANG_MARKERS:
                if key not in found and marker in text:
                    found[key] = skill_id
    if not found:
        return dict(FAN_LIANG_LEGACY_SKILLS)
    return {key: found.get(key, -1) for key in ("fan", "rect", "bomb")}



def world_point(value: Any) -> tuple[float, float, float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    try:
        point = tuple(map(float, value))
    except (TypeError, ValueError):
        return None
    return point if all(map(math.isfinite, point)) and has_horizontal(point) else None


def swept_fan_contains(player: Any, center: Any, fan: tuple, radius: float,
                        advance: float, margin: float) -> bool:
    """Union of sectors with the same axis and any origin along the advance."""
    ax, az, half = fan
    dx, dz = player[0] - center[0], player[2] - center[2]
    along, side = dx*ax + dz*az, abs(-dx*az + dz*ax)
    radicand = (radius + margin)**2 - side**2
    if radicand < 0.0:
        return False
    # Among radial-valid origins, the largest along value is easiest to fit
    # inside both angled planes. This also covers origins between the ends.
    reach = math.sqrt(radicand)
    front = min(along, reach)
    return (front >= max(along - advance, -reach)
            and front * math.sin(half) - side * math.cos(half) >= -margin)


def axis_toward(origin: Any, player: Any) -> tuple[float, float] | None:
    if origin is None or player is None:
        return None
    return normalized_axis(player[0] - origin[0], player[2] - origin[2])


def normalized_axis(x: Any, z: Any) -> tuple[float, float] | None:
    try:
        x, z = float(x), float(z)
    except (TypeError, ValueError):
        return None
    norm = math.hypot(x, z)
    return (x / norm, z / norm) if math.isfinite(norm) and norm > 0.1 else None


class CasterPoseReader:
    def __init__(self) -> None:
        self._models: dict[int, int] = {}
        self._probe_after: dict[int, float] = {}

    def read(self, pm: Any, bridge: Any, source: int, reference: Any, now: float,
             *, position_only: bool = False) -> tuple[tuple | None, tuple | None]:
        """Read the caster's live model pose, including monster UTransformComponent."""
        from tools.live_combat import _find_child_component
        from tools.mail_object_reader import _read, _read_ptr
        from tools.task_live_reader import il2cpp_class_name

        if pm is None or bridge is None or not source:
            return None, None
        origin = facing = None
        transform = 0
        live_unit_transform = False
        try:
            model = self._models.get(source, 0)
            if (not model or _read_ptr(pm, model + 80) != source
                    or _read(pm, model + 32, 1) != b"\x00"):
                # 2026-12-14 现场反射和只读回读：怪物没有 RoleModelComponent，
                # UTransformComponent.Unit +80 / ControlTransform +112 才是实时位置。
                # RendererTransform +104 与 ControlTransform 的 XZ 回读一致。
                model = (_find_child_component(pm, source, "Sining.UTransformComponent")
                         or _find_child_component(pm, source, "Sining.RoleModelComponent"))
            if (model and _read_ptr(pm, model + 80) == source
                    and _read(pm, model + 32, 1) == b"\x00"):
                live_unit_transform = (il2cpp_class_name(pm, _read_ptr(pm, model))
                                       == "Sining.UTransformComponent")
                transform = _read_ptr(pm, model + 112)
                if transform and il2cpp_class_name(pm, _read_ptr(pm, transform)) == "UnityEngine.Transform":
                    self._models[source] = model
                    reply = json.loads(bridge.transform_position(transform_address=transform, timeout=0.12))
                    origin = world_point(reply.get("position"))
                else:
                    transform = 0
        except Exception:  # noqa: BLE001 — 模型读取失败时尝试重新解析。
            transform = 0
        if origin is None and now >= self._probe_after.get(source, 0.0):
            try:
                self._probe_after[source] = now + 10.0
                # 此桥接读法按模型组件持有的 Unit 匹配，NPC 与玩家使用同一解析器。
                data = json.loads(bridge.player_transform_position(hero_address=source, timeout=0.12))
                origin = world_point(data.get("position"))
                transform = int(str(data.get("transform") or 0), 0)
                model = int(str(data.get("role_model") or 0), 0)
                if origin is not None and model:
                    self._models[source] = model
            except Exception:  # noqa: BLE001 — 无模型时继续用施法消息和单位坐标。
                pass
        # Unit.position 对会移动的 BOSS 可能长期停在出生点；已验证归属的
        # UTransform 不能仅因离出生点超过 12m 就被丢弃，再触发远距离兜底。
        if (origin is not None and not live_unit_transform and has_horizontal(reference)
                and math.hypot(origin[0] - reference[0], origin[2] - reference[2]) > 12.0):
            origin = None
        if position_only:
            return origin, None
        if transform and origin is not None:
            try:
                rotation = json.loads(bridge.transform_rotation(transform_address=transform, timeout=0.12))["rotation"]
                facing = self._quaternion_axis(rotation)
            except Exception:  # noqa: BLE001
                pass
        if facing is None:
            try:
                raw = _read(pm, source + 172, 16)  # Unit.Rotation
                if raw and len(raw) == 16:
                    rotation = struct.unpack("<4f", raw)
                    if rotation[:3] != (0.0, 0.0, 0.0):
                        facing = self._quaternion_axis(rotation)
            except (OSError, TypeError, ValueError):
                pass
        return origin, facing

    @staticmethod
    def _quaternion_axis(rotation: Any) -> tuple[float, float] | None:
        x, y, z, w = map(float, rotation)
        if not all(map(math.isfinite, (x, y, z, w))) or not 0.95 <= x*x + y*y + z*z + w*w <= 1.05:
            return None
        vx, vz = 2.0 * (x*z + w*y), 1.0 - 2.0 * (x*x + y*y)
        norm = math.hypot(vx, vz)
        return (vx / norm, vz / norm) if norm > 0.1 else None



def refine_cast(zone: dict, cast: dict, origin: Any, facing: Any, player: Any) -> None:
    """Freeze the first pose; a later skill message may refine only the direction."""
    if not zone.get("aimed_geometry"):
        anchor = origin or world_point(zone.get("source_position"))
        zone.update(aimed_geometry=True, center=anchor, source_position=anchor,
                    player_center=None, targeted=False, axis=None,
                    cast_aim_player=world_point(player), cast_model_axis=facing,
                    cast_origin_source="BOSS 模型施法位置" if origin else "BOSS 单位坐标（兜底）")
        if zone.get("shape") == "fan" and origin is None:
            zone["fan_forward_uncertainty"] = FAN_ORIGIN_ADVANCE
    aim = axis_toward(zone.get("center"), zone.get("cast_aim_player"))
    facing = zone.get("cast_model_axis")
    if facing and aim and facing[0] * aim[0] + facing[1] * aim[1] < 0.5:
        facing = None  # The model may not have turned yet.
    message = normalized_axis(cast.get("dir_x"), cast.get("dir_z"))
    if message and aim and message[0] * aim[0] + message[1] * aim[1] < 0:
        message = None
    axis = message or zone.get("axis") or facing or aim
    zone["axis"] = axis
    if message:
        zone["aim_axis_source"] = "技能消息"
    elif axis and not zone.get("aim_axis_source"):
        zone["aim_axis_source"] = "模型朝向" if facing else "施法初始朝向（估计）"
    if zone.get("shape") == "fan" and axis:
        angle = float(zone.get("width") or 0)
        if 0 < angle <= 180:
            # These recorded Fan Liangji casts use the table's opening angle.
            zone.update(verified_fan_axis=axis, verified_fan_half_angle_deg=angle / 2)


def inherit_effect(zone: dict, cast: dict | None, source_position: Any) -> None:
    """Do not rebuild the axis using the already-moving player's position."""
    zone.update(aimed_geometry=True, retain_outside=True, player_center=None, targeted=False,
                axis=None, center=world_point(source_position))
    if cast:
        for key in ("center", "source_position", "axis", "cast_origin_source", "aim_axis_source",
                    "verified_fan_axis", "verified_fan_half_angle_deg", "fan_forward_uncertainty"):
            if key in cast:
                zone[key] = cast[key]


def effect_anchor(zone: dict, snapshot: dict) -> tuple[Any, str]:
    anchor = zone.get("source_position")
    if zone.get("cast_origin_source") != "BOSS 模型施法位置":
        world = world_point(snapshot.get("center"))
        if (not zone.get("effect_cast_anchor") and world is not None and
                (not has_horizontal(anchor) or math.hypot(world[0] - anchor[0], world[2] - anchor[2]) <= 12)):
            zone["effect_cast_anchor"] = world
            zone.pop("fan_forward_uncertainty", None)
            zone["center_source_logged"] = False
    if zone.get("effect_cast_anchor") is not None:
        return zone["effect_cast_anchor"], "特效世界坐标（施法锚点）"
    return anchor, zone.get("cast_origin_source") or "BOSS 单位坐标（兜底）"


def rect_contains(player: Any, center: Any, zone: dict, margin: float) -> bool:
    ax, az = zone["axis"]
    dx, dz = player[0] - center[0], player[2] - center[2]
    along, side = dx * ax + dz * az, -dx * az + dz * ax
    return (-margin <= along <= float(zone["length"]) + margin
            and abs(side) <= float(zone["width"]) / 2 + margin)
