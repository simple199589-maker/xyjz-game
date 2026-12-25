# -*- coding: utf-8 -*-
"""Direct, live-validated movement controls for the experimental panel."""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, replace
from typing import Any

from tools.mail_object_reader import _class_instances, _read, _read_ptr, remember_object
from tools.task_live_reader import (
    _find_game_scene,
    _read_vec3,
    il2cpp_class_name,
    layout_from_reflection,
)
from tools.wsp_adapter import set_wsp_player_coord


_HERO_MOVE_CACHE: dict[tuple[int, int], int] = {}
_HERO_MOVE_CLASS_CACHE: dict[int, int] = {}
# 反射字段偏移缓存：按 PID 存 HeroMoveControlManager 的字段偏移，
# 避免把 +24/+40/+48 这类偏移写死（换客户端版本后字段偏移可能变化）。
_HERO_MOVE_OFFSET_CACHE: dict[int, dict[str, int]] = {}

_MOVE_CONTROL_FALLBACK_OFFSETS = {
    "Transform": 24,
    "CharacterController": 32,
    "Gravity": 40,
    "IsCanMove": 44,
    "MoveSpeed": 48,
    "MoveSpeedModify": 52,
}

_GAME_BASE_CACHE: dict[int, int] = {}


def _persisted_manager(pm: Any, bridge: Any, offsets: dict[str, int]) -> int:
    """冷启动复用面板持久化的移动管理器地址，跳过约 5 秒的全进程扫描。

    只做廉价校验（Transform/CharacterController 指针与缓存一致），
    完整校验仍由调用方的 ``validate`` 完成；不一致返回 0 走扫描。
    """
    process_id = int(getattr(pm, "process_id", 0) or 0)
    if not process_id:
        return 0
    base = _GAME_BASE_CACHE.get(process_id, 0)
    if not base:
        try:
            base = int(bridge.ping().game_assembly_base)
        except Exception:  # noqa: BLE001
            return 0
        _GAME_BASE_CACHE[process_id] = base
    try:
        from app.core import address_cache

        entry = address_cache.load_addresses(process_id, base) or {}
        manager = int(entry.get("move_manager") or 0)
        transform = int(entry.get("move_transform") or 0)
        controller = int(entry.get("move_controller") or 0)
    except Exception:  # noqa: BLE001
        return 0
    if not (manager and transform and controller):
        return 0
    if _read_ptr(pm, manager + offsets["Transform"]) != transform:
        return 0
    if _read_ptr(pm, manager + offsets["CharacterController"]) != controller:
        return 0
    return manager


def _field_offset(reflection_raw: str, class_name: str, field_name: str) -> int:
    """从运行时反射结果里按字段名取偏移；取不到返回 0。"""
    try:
        data = json.loads(reflection_raw)
    except (TypeError, ValueError):
        return 0
    rows = data.get("classes") if isinstance(data, dict) else None
    for row in rows or []:
        if not isinstance(row, dict) or row.get("class") != class_name:
            continue
        for field in row.get("fields") or []:
            raw_name = str(field.get("name") or "")
            short = raw_name.replace("k__BackingField", "").strip("<>").strip()
            if short == field_name:
                return int(field.get("offset") or 0)
    return 0


def _move_control_offsets(reflection_raw: str) -> dict[str, int]:
    """解析 HeroMoveControlManager 字段偏移，缺失项回退到已验证值。"""
    offsets = dict(_MOVE_CONTROL_FALLBACK_OFFSETS)
    for name in offsets:
        value = _field_offset(reflection_raw, "HeroMoveControlManager", name)
        if value:
            offsets[name] = value
    return offsets


@dataclass(frozen=True)
class PlayerBinding:
    scene: int
    hero: int
    position: tuple[float, float, float]
    angle_y: float
    unit_class: int


@dataclass(frozen=True)
class HeroMoveBinding:
    manager: int
    transform: int
    character_controller: int
    position: tuple[float, float, float]
    speed: float
    gravity: float


def read_player_binding(pm: Any, reflection_raw: Any, *, scene_address: int = 0) -> PlayerBinding:
    """Resolve the active HeroUnit every time; addresses are never cached."""
    layout = reflection_raw if hasattr(reflection_raw, "scene_class") else layout_from_reflection(reflection_raw)
    scene = scene_address if scene_address and _read_ptr(pm, scene_address) == layout.scene_class else _find_game_scene(pm, layout)
    if not scene:
        raise RuntimeError("未发现已初始化的 GameScene")
    hero = _read_ptr(pm, scene + 104)
    if _read_ptr(pm, hero) != layout.unit_class:
        raise RuntimeError("GameScene.HeroUnit 未通过 Unit 类校验")
    position = _read_vec3(pm, hero + 160)
    if position is None:
        raise RuntimeError("HeroUnit.position 不是有效 Vector3")
    try:
        angle_y = float(pm.read_float(hero + 100))
    except Exception as exc:
        raise RuntimeError("无法读取 HeroUnit.AngleY") from exc
    if not math.isfinite(angle_y) or abs(angle_y) > 1_000_000:
        raise RuntimeError("HeroUnit.AngleY 超出有效范围")
    return PlayerBinding(scene, hero, position, angle_y, layout.unit_class)


def read_rendered_player_binding(
    pm: Any, bridge: Any, reflection_raw: Any, *, scene_address: int = 0
) -> PlayerBinding:
    """返回以渲染 Transform 坐标为准的角色绑定。

    服务器驱动寻路（NavToTargetPosition）只更新渲染 Transform，
    ``Unit.position`` 会滞后；算距离/寻路起点时必须用渲染坐标。
    """
    player = read_player_binding(pm, reflection_raw, scene_address=scene_address)
    try:
        rendered = resolve_hero_move_binding(pm, bridge)
    except Exception:  # noqa: BLE001
        return player
    return replace(player, position=rendered.position)


def _read_float(pm: Any, address: int) -> float | None:
    try:
        value = float(pm.read_float(address))
    except Exception:
        return None
    return value if math.isfinite(value) else None


def _move_control_class(reflection_raw: str, name: str) -> int:
    data = json.loads(reflection_raw)
    rows = data.get("classes") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return 0
    for row in rows:
        if isinstance(row, dict) and row.get("class") == name and row.get("class_address"):
            return int(str(row["class_address"]), 0)
    return 0


def resolve_hero_move_binding(pm: Any, bridge: Any) -> HeroMoveBinding:
    """Find the one live movement manager backed by the player's controller."""
    process_id = int(getattr(pm, "process_id", 0) or 0)
    manager_class = _HERO_MOVE_CLASS_CACHE.get(process_id, 0)
    offsets = _HERO_MOVE_OFFSET_CACHE.get(process_id)
    if not manager_class or not offsets:
        reflection = bridge.move_control_reflect()
        manager_class = _move_control_class(reflection, "HeroMoveControlManager")
        offsets = _move_control_offsets(reflection)
        if manager_class:
            _HERO_MOVE_CLASS_CACHE[process_id] = manager_class
            _HERO_MOVE_OFFSET_CACHE[process_id] = offsets
    if not manager_class:
        raise RuntimeError("移动控制反射未返回 HeroMoveControlManager")
    cache_key = (process_id, manager_class)

    def validate(manager: int) -> HeroMoveBinding | None:
        if _read_ptr(pm, manager) != manager_class:
            return None
        transform = _read_ptr(pm, manager + offsets["Transform"])
        controller = _read_ptr(pm, manager + offsets["CharacterController"])
        if (
            il2cpp_class_name(pm, _read_ptr(pm, transform)) != "UnityEngine.Transform"
            or il2cpp_class_name(pm, _read_ptr(pm, controller)) != "UnityEngine.CharacterController"
        ):
            return None
        gravity = _read_float(pm, manager + offsets["Gravity"])
        speed = _read_float(pm, manager + offsets["MoveSpeed"])
        speed_modify = _read_float(pm, manager + offsets["MoveSpeedModify"])
        can_move_raw = _read(pm, manager + offsets["IsCanMove"], 1)
        if not can_move_raw:
            return None
        can_move = bool(can_move_raw[0])
        if (
            not can_move
            or gravity is None or not 0 < gravity <= 100
            or speed is None or not 0 < speed <= 1_000
            or speed_modify is None or not 0 < speed_modify <= 100
        ):
            return None
        try:
            response = json.loads(bridge.transform_position(transform_address=transform))
            position = tuple(float(value) for value in response["position"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError, RuntimeError, OSError):
            return None
        if len(position) != 3 or not all(math.isfinite(value) for value in position):
            return None
        return HeroMoveBinding(manager, transform, controller, position, speed, gravity)

    cached = _HERO_MOVE_CACHE.get(cache_key, 0)
    if not cached:
        seeded = _persisted_manager(pm, bridge, offsets)
        if seeded:
            cached = seeded
            _HERO_MOVE_CACHE[cache_key] = seeded
    if cached:
        binding = validate(cached)
        if binding is not None:
            remember_object(pm, cached)
            return binding
        _HERO_MOVE_CACHE.pop(cache_key, None)

    candidates: list[HeroMoveBinding] = []
    # 先扫已验证对象所在的热区，落空后再走分片兜底；两次结果用同样的校验。
    for hot_only in (True, False):
        manager_addresses = _class_instances(pm, manager_class, hot_only=hot_only)
        if not manager_addresses:
            continue
        for retry_delay in (0.0, 0.2, 0.4):
            if retry_delay:
                time.sleep(retry_delay)
            candidates = [
                binding
                for manager in manager_addresses
                if (binding := validate(manager)) is not None
            ]
            if len(candidates) == 1:
                break
            if len(candidates) > 1:
                raise RuntimeError(f"有效 HeroMoveControlManager 数量异常: {len(candidates)}")
        if len(candidates) == 1:
            break
    if not candidates:
        raise RuntimeError("角色移动控制器尚未就绪；请等待进图完成后重试")
    _HERO_MOVE_CACHE[cache_key] = candidates[0].manager
    remember_object(pm, candidates[0].manager)
    return candidates[0]


def _horizontal_distance(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.hypot(b[0] - a[0], b[2] - a[2])


def _move_to(
    pm: Any,
    bridge: Any,
    target: tuple[float, float, float],
    operation: str,
) -> dict[str, Any]:
    if not all(math.isfinite(value) and abs(value) <= 100_000 for value in target):
        raise ValueError("目标坐标必须是有限且合理的数值")
    binding = resolve_hero_move_binding(pm, bridge)
    before = binding.position
    distance = _horizontal_distance(before, target)
    if distance <= 0.5:
        return {
            "operation": operation,
            "manager": f"0x{binding.manager:X}",
            "before": before,
            "after": before,
            "target": target,
            "distance": distance,
            "status": "already_near",
        }
    response = bridge.hero_start_move_by_point(manager_address=binding.manager, target=target)
    time.sleep(0.35)
    try:
        after_raw = json.loads(bridge.transform_position(transform_address=binding.transform))
        after = tuple(float(value) for value in after_raw["position"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{operation} 后无法读取角色真实 Transform") from exc
    progress = distance - _horizontal_distance(after, target)
    if progress <= 0.02:
        raise RuntimeError(
            f"{operation} 未形成角色位移: before={before}, after={after}, target={target}"
        )
    return {
        "operation": operation,
        "manager": f"0x{binding.manager:X}",
        "transform": f"0x{binding.transform:X}",
        "before": before,
        "after": after,
        "target": target,
        "progress": progress,
        "speed": binding.speed,
        "method": "Sining.HeroMoveControlManager.StartMoveByPoint",
        "bridge_response": json.loads(response) if response else {},
    }


def fly_to_coordinates(pm: Any, bridge: Any, reflection_raw: str, target: tuple[float, float, float]) -> dict[str, Any]:
    """Instant teleport via Sining.Unit.SetPosition — no walls, no delay, no pathfinding.

    @author by zb
    """
    return teleport_to_coordinates(pm, bridge, reflection_raw, target)


def drift_forward(
    pm: Any,
    bridge: Any,
    reflection_raw: Any,
    distance: float,
    *,
    scene_address: int = 0,
    move_binding: HeroMoveBinding | None = None,
) -> dict[str, Any]:
    """Instant forward teleport via Sining.Unit.SetPosition — no walls, no delay.

    The target is the character's current *rendered* position plus the model's
    world-facing vector times the distance; the hero is then teleported there
    through the game's own SetPosition method.  The facing comes from the
    rendered ``UnityEngine.Transform.get_rotation`` (a quaternion) exposed by
    the bridge, so it always points where the character model currently looks.
    Unlike StartMoveByPoint, this bypasses navmesh, collision, and animation.

    ``scene_address`` is the already-cached GameScene address; passing it avoids
    a process-wide class scan when the caller resolved the scene earlier.
    ``move_binding`` is the already-resolved movement manager binding; passing it
    skips the first-time full-process scan in ``resolve_hero_move_binding``.

    @author by zb
    """
    value = float(distance)
    if not math.isfinite(value) or not 0 < value <= 1_000:
        raise ValueError("向前移动距离必须在 0 到 1000 之间")
    binding = move_binding if move_binding is not None else resolve_hero_move_binding(pm, bridge)
    try:
        position_raw = json.loads(bridge.transform_position(transform_address=binding.transform))
        current = tuple(float(item) for item in position_raw["position"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError, RuntimeError) as exc:
        raise RuntimeError("无法读取角色当前渲染坐标") from exc
    try:
        rotation_raw = json.loads(bridge.transform_rotation(transform_address=binding.transform))
        qx, qy, qz, qw = (float(item) for item in rotation_raw["rotation"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError, RuntimeError) as exc:
        raise RuntimeError("无法读取角色朝向四元数（需重建 bridge build 2026080136 后重启游戏）") from exc
    if not all(math.isfinite(item) and abs(item) <= 2.0 for item in (qx, qy, qz, qw)):
        raise RuntimeError("角色朝向四元数超出有效范围")
    # forward = rotation * (0, 0, 1), planar part only, normalized.
    fx = 2.0 * (qx * qz + qw * qy)
    fz = 1.0 - 2.0 * (qx * qx + qy * qy)
    norm = math.hypot(fx, fz)
    if norm < 1e-4:
        raise RuntimeError("角色朝向推导不出有效水平方向")
    target = (
        current[0] + fx / norm * value,
        current[1],
        current[2] + fz / norm * value,
    )
    return teleport_to_coordinates(
        pm, bridge, reflection_raw, target, scene_address=scene_address, move_binding=binding
    )


def set_move_speed(pm: Any, reflection_raw: str, speed: float) -> dict[str, Any]:
    """Set a materialized MoveComponent.Speed field with read-back validation."""
    value = float(speed)
    if not math.isfinite(value) or not 0 < value <= 1_000:
        raise ValueError("速度必须在 0 到 1000 之间")
    if not getattr(pm, "allow_writes", False):
        raise PermissionError("当前实验会话未开启内存写入")
    binding = read_player_binding(pm, reflection_raw)
    data = json.loads(reflection_raw)
    rows = data.get("classes") if isinstance(data, dict) else []
    move_class = next(
        (int(str(row.get("class_address")), 0) for row in rows
         if isinstance(row, dict) and row.get("class") == "MoveComponent" and row.get("class_address")),
        0,
    )
    if not move_class:
        raise RuntimeError("运行时反射未返回 MoveComponent")
    component = 0
    for address in _class_instances(pm, move_class):
        if _read_ptr(pm, address) != move_class:
            continue
        parent = _read_ptr(pm, address + 40)
        scene = _read_ptr(pm, address + 56)
        if parent in (binding.hero, binding.scene) and scene == binding.scene:
            try:
                current = float(pm.read_float(address + 180))
            except Exception:
                continue
            if math.isfinite(current) and 0 <= current <= 1_000:
                component = address
                break
    if not component:
        raise RuntimeError("当前角色未实例化可验证的 MoveComponent.Speed；请先在游戏内移动一次后重试")
    speed_address = component + 180
    before = float(pm.read_float(speed_address))
    pm.write_float(speed_address, value, reason="live movement: MoveComponent.Speed")
    after = float(pm.read_float(speed_address))
    if not math.isclose(after, value, rel_tol=0.0, abs_tol=0.0001):
        raise RuntimeError(f"速度写入后回读不一致: expected={value}, actual={after}")
    return {
        "operation": "set_move_speed",
        "move_component": f"0x{component:X}",
        "speed_address": f"0x{speed_address:X}",
        "before": before,
        "after": after,
    }


def _hero_move_speed_probe(pm: Any, bridge: Any, *, move_binding: HeroMoveBinding | None = None) -> dict[str, Any]:
    """解析当前角色的 manager 与 MoveSpeed 字段位置（反射偏移，不写内存）。

    ``move_binding`` 传入已解析的移动绑定时跳过重复的全进程定位，供加速
    保持/初始化复用。
    """
    process_id = int(getattr(pm, "process_id", 0) or 0)
    binding = move_binding if move_binding is not None else resolve_hero_move_binding(pm, bridge)
    offsets = _HERO_MOVE_OFFSET_CACHE.get(process_id, dict(_MOVE_CONTROL_FALLBACK_OFFSETS))
    address = binding.manager + offsets["MoveSpeed"]
    current = _read_float(pm, address)
    if current is None or not 0 < current <= 1_000:
        raise RuntimeError(
            f"HeroMoveControlManager.MoveSpeed 读取失败: addr=0x{address:X}, value={current}"
        )
    return {
        "manager": binding.manager,
        "position": binding.position,
        "address": address,
        "offset": offsets["MoveSpeed"],
        "value": current,
        "gravity": binding.gravity,
        "move_speed_modify": _read_float(pm, binding.manager + offsets["MoveSpeedModify"]),
    }


def read_hero_move_speed(
    pm: Any,
    bridge: Any,
    *,
    move_binding: HeroMoveBinding | None = None,
) -> dict[str, Any]:
    """只读当前移速：反射定位 HeroMoveControlManager，取 MoveSpeed 字段。"""
    probe = _hero_move_speed_probe(pm, bridge, move_binding=move_binding)
    return {
        "operation": "read_hero_move_speed",
        "manager": f"0x{probe['manager']:X}",
        "move_speed_offset": probe["offset"],
        "move_speed_address": f"0x{probe['address']:X}",
        "move_speed": probe["value"],
        "move_speed_modify": probe["move_speed_modify"],
        "position": probe["position"],
        "verified": True,
    }


def set_hero_move_speed(
    pm: Any,
    bridge: Any,
    speed: float,
    *,
    move_binding: HeroMoveBinding | None = None,
) -> dict[str, Any]:
    """写 ``HeroMoveControlManager.MoveSpeed`` 并回读校验。

    与 ``set_wsp_move_speed`` 的区别：这里不依赖 GameAssembly 里的静态指针链
    （3350628+B8+10+30 这类偏移会随客户端换包失效），而是用运行时反射定位
    manager 实例、再按反射给出的字段偏移写入。
    """
    value = float(speed)
    if not math.isfinite(value) or not 0 < value <= 1_000:
        raise ValueError("速度必须在 0 到 1000 之间")
    if not getattr(pm, "allow_writes", False):
        raise PermissionError("当前实验会话未开启内存写入")
    probe = _hero_move_speed_probe(pm, bridge, move_binding=move_binding)
    address = int(probe["address"])
    before = float(probe["value"])
    pm.write_float(address, value, reason="live movement: HeroMoveControlManager.MoveSpeed")
    after = _read_float(pm, address)
    if after is None or not math.isclose(after, value, rel_tol=0.0, abs_tol=0.0001):
        raise RuntimeError(f"MoveSpeed 写入回读失败: expected={value}, actual={after}")
    return {
        "operation": "set_hero_move_speed",
        "manager": f"0x{probe['manager']:X}",
        "move_speed_offset": probe["offset"],
        "move_speed_address": f"0x{address:X}",
        "before": before,
        "after": after,
        "move_speed_modify": probe["move_speed_modify"],
    }
def teleport_to_coordinates(
    pm: Any,
    bridge: Any,
    reflection_raw: Any,
    target: tuple[float, float, float],
    *,
    scene_address: int = 0,
    move_binding: HeroMoveBinding | None = None,
) -> dict[str, Any]:
    """Instant teleport that also updates the movement-system authority fields.

    The on-screen character is rendered from the transform reached through the
    WSP ``PlayerCoord`` chain (``GameAssembly+3350628+B8+10+18+10+38+90``) and
    from ``HeroMoveControlManager``'s transform.  Writing only that transform
    teleports the view, but the moment the player inputs movement the game's
    movement simulation re-derives the transform from ``HeroMoveControlManager``
    current-position fields (+0x44 x, +0x4C z) and snaps the character back.

    This implementation therefore writes all three layers:
      1. ``HeroMoveControlManager`` transform via ``UnityEngine.Transform.set_position``
      2. ``HeroMoveControlManager`` current-position authority fields (+0x44, +0x4C)
      3. logical ``Sining.Unit.position`` (via ``Unit.SetPosition``) so task/server
         systems see the new location.

    Live probe (_probe_bounce_sources.py) confirmed the dual write stays stable
    for >2s with no input; only these authority fields were missing before.

    ``scene_address`` is the already-cached GameScene address; passing it avoids
    a process-wide class scan when the caller resolved the scene earlier.
    ``move_binding`` is the already-resolved movement manager binding; passing it
    skips the first-time full-process scan in ``resolve_hero_move_binding``, so
    the first teleport is as fast as subsequent ones.

    @author by zb
    """
    if not all(math.isfinite(value) and abs(value) <= 100_000 for value in target):
        raise ValueError("目标坐标必须是有限且合理的数值")
    player = read_player_binding(pm, reflection_raw, scene_address=scene_address)
    before = player.position
    response_unit: dict[str, Any] = {}
    response_chain: dict[str, Any] = {}
    response_manager: dict[str, Any] = {}
    response_transform: dict[str, Any] = {}
    resolved_transform: int = 0

    # ── 1. rendered transform via the movement control manager ─────────
    # The transform the camera follows; PlayerCoord chain resolves to the same
    # object, so writing it here (or via transform_set_position) is the render.
    try:
        if move_binding is not None:
            binding = move_binding
        else:
            binding = resolve_hero_move_binding(pm, bridge)
        manager = binding.manager
        resolved_transform = binding.transform
        # Use the rendered transform position as the authoritative start point.
        # The logical Unit field (hero+160) can lag or hold a server-side
        # coordinate in some scenes, which would make the "before"/复原 target
        # point at the wrong spot.
        before = binding.position
        response_transform = {
            "manager": f"0x{manager:X}",
            "transform": f"0x{binding.transform:X}",
            "before": list(binding.position),
        }
        bridge.transform_set_position(
            transform_address=binding.transform,
            position=target,
            timeout=5.0,
        )
        # Movement authority: current-position fields the simulation re-reads
        # when the player moves.  +0x44 and +0x4C are x/z of the current spot.
        pm.write_float(manager + 0x44, target[0], reason="teleport: move-manager current x")
        pm.write_float(manager + 0x4C, target[2], reason="teleport: move-manager current z")
        response_manager = {
            "manager": f"0x{manager:X}",
            "authority_x_off": 0x44,
            "authority_z_off": 0x4C,
            "target": list(target),
        }
    except Exception as exc:
        response_manager = {"error": str(exc)}
        # Fall back to the raw chain write if the manager is not resolvable yet.
        base = int(getattr(bridge, "game_assembly_base", 0) or 0)
        if not base:
            try:
                base = int(getattr(getattr(bridge, "_shared", None), "game_assembly_base", 0) or 0)
            except Exception:
                base = 0
        if base:
            response_chain = set_wsp_player_coord(pm, base, target)

    # ── 2. logical Unit position (best effort) ─────────────────────────
    # Keep the managed field in sync so the server / task systems agree.
    try:
        response_unit_raw = bridge.unit_set_position(
            hero_address=player.hero,
            position=target,
            timeout=4.0,
        )
        response_unit = json.loads(response_unit_raw) if isinstance(response_unit_raw, str) else (response_unit_raw or {})
    except Exception as exc:
        response_unit = {"error": str(exc)}

    # Re-read the rendered transform for validation.  Prefer the transform
    # resolved above so a warm manager cache is not re-scanned just to verify.
    position_verified = False
    try:
        if resolved_transform:
            after_raw = json.loads(bridge.transform_position(transform_address=resolved_transform))
            after = tuple(float(value) for value in after_raw["position"])
        else:
            after = resolve_hero_move_binding(pm, bridge).position
        position_verified = all(math.isfinite(value) for value in after)
    except Exception:
        after = before

    horiz_moved = _horizontal_distance(before, after)
    horiz_to_target = _horizontal_distance(after, target)

    return {
        "operation": "teleport_to_coordinates",
        "hero": f"0x{player.hero:X}",
        "before": before,
        "after": after,
        "target": target,
        "distance_moved": round(horiz_moved, 4),
        "error_to_target": round(horiz_to_target, 4),
        "position_verified": position_verified,
        "speed": "instant",
        "method": "HeroMoveControlManager transform + authority fields + Sining.Unit.SetPosition",
        "manager_response": response_manager,
        "transform_response": response_transform,
        "chain_response": response_chain,
        "bridge_unit_response": response_unit,
        "status": "success" if position_verified and horiz_to_target < 2.0 else "check_position",
        "note": "已写渲染 Transform + 移动权威字段 + 逻辑 Unit 位置；移动时应不再回弹",
    }
