# -*- coding: utf-8 -*-
"""Live, reflection-backed controls for the active follow camera."""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from typing import Any

from tools.mail_object_reader import _class_instances, _read_ptr, remember_object


@dataclass(frozen=True)
class CameraBinding:
    address: int
    class_address: int
    target: int
    distance_offset: int
    height_offset: int
    distance: float
    height: float


def _camera_layout(reflection_raw: str) -> tuple[int, int, int]:
    data = json.loads(reflection_raw)
    rows = data.get("classes") if isinstance(data, dict) else None
    row = next((item for item in rows or [] if isinstance(item, dict) and item.get("class") == "CameraSmoothFollow"), None)
    if not isinstance(row, dict):
        raise RuntimeError("运行时反射未返回 CameraSmoothFollow")
    try:
        class_address = int(str(row["class_address"]), 0)
        fields = {str(item["name"]): int(item["offset"]) for item in row.get("fields", []) if isinstance(item, dict)}
        return class_address, fields["distance"], fields["height"]
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("CameraSmoothFollow 缺少 distance/height 运行时字段") from exc


def read_camera_binding(pm: Any, reflection_raw: str) -> CameraBinding:
    """Locate exactly one active camera using its real IL2CPP class metadata."""
    class_address, distance_offset, height_offset = _camera_layout(reflection_raw)
    last_count = 0
    for attempt in range(2):
        # 先扫热区（已验证对象所在堆段），落空后再走分片兜底。
        for hot_only in (True, False):
            candidates: list[CameraBinding] = []
            for address in _class_instances(pm, class_address, hot_only=hot_only):
                if _read_ptr(pm, address) != class_address:
                    continue
                target = _read_ptr(pm, address + 24)
                if target < 0x10000:
                    continue
                try:
                    distance = float(pm.read_float(address + distance_offset))
                    height = float(pm.read_float(address + height_offset))
                except Exception:
                    continue
                if not all(math.isfinite(value) and 0.1 <= value <= 1_000 for value in (distance, height)):
                    continue
                candidates.append(
                    CameraBinding(address, class_address, target, distance_offset, height_offset, distance, height)
                )
            if len(candidates) == 1:
                remember_object(pm, candidates[0].address)
                return candidates[0]
            last_count = len(candidates)
            if last_count > 1:
                raise RuntimeError(f"活动 CameraSmoothFollow 定位不唯一: {last_count} 个候选")
        if attempt == 0:
            time.sleep(0.1)
    raise RuntimeError(f"活动 CameraSmoothFollow 定位不唯一: {last_count} 个候选")


def read_camera_view(pm: Any, reflection_raw: str) -> dict[str, Any]:
    binding = read_camera_binding(pm, reflection_raw)
    return {
        "operation": "read_camera_view",
        "camera": f"0x{binding.address:X}",
        "target_transform": f"0x{binding.target:X}",
        "distance": binding.distance,
        "height": binding.height,
    }


def set_camera_view(
    pm: Any,
    reflection_raw: str,
    distance: float,
    height: float,
    *,
    camera_address: int = 0,
) -> dict[str, Any]:
    """Set the active follow camera fields and verify them after a frame.

    ``camera_address`` accepts the session-cached object so the happy path
    skips the expensive process-wide class scan; pass 0 to re-locate the
    camera (initialization and recovery paths only).
    """
    target_distance, target_height = float(distance), float(height)
    if not all(math.isfinite(value) and 0.1 <= value <= 1_000 for value in (target_distance, target_height)):
        raise ValueError("视距和高度必须在 0.1 到 1000 之间")
    if not getattr(pm, "allow_writes", False):
        raise PermissionError("当前实验会话未开启内存写入")
    if camera_address:
        binding = validate_camera_binding(pm, int(camera_address), reflection_raw)
        if binding is None:
            raise RuntimeError("缓存镜头对象已失效，请重新初始化")
    else:
        binding = read_camera_binding(pm, reflection_raw)
    pm.write_float(binding.address + binding.distance_offset, target_distance, reason="live camera: distance")
    pm.write_float(binding.address + binding.height_offset, target_height, reason="live camera: height")
    time.sleep(0.1)
    after = read_camera_view_at(pm, binding)
    if after is None:
        raise RuntimeError("镜头写入后无法回读缓存对象")
    if after.address != binding.address or not math.isclose(after.distance, target_distance, abs_tol=0.0001) or not math.isclose(after.height, target_height, abs_tol=0.0001):
        raise RuntimeError(
            f"镜头写入后回读不一致: expected=({target_distance}, {target_height}), "
            f"actual=({after.distance}, {after.height})"
        )
    return {
        "operation": "set_camera_view",
        "camera": f"0x{binding.address:X}",
        "target_transform": f"0x{binding.target:X}",
        "before": {"distance": binding.distance, "height": binding.height},
        "after": {"distance": after.distance, "height": after.height},
    }

def read_camera_view_at(pm: Any, binding: CameraBinding) -> CameraBinding | None:
    """Cheaply re-read a cached camera binding (no process-wide scan).

    ``binding`` must come from a previous validated locate; this only verifies
    the class pointer, target and value ranges at the same addresses.
    """
    if binding is None or _read_ptr(pm, binding.address) != binding.class_address:
        return None
    target = _read_ptr(pm, binding.address + 24)
    if target != binding.target:
        return None
    try:
        distance = float(pm.read_float(binding.address + binding.distance_offset))
        height = float(pm.read_float(binding.address + binding.height_offset))
    except Exception:
        return None
    if not all(math.isfinite(value) and 0.1 <= value <= 1_000 for value in (distance, height)):
        return None
    return CameraBinding(
        binding.address,
        binding.class_address,
        target,
        binding.distance_offset,
        binding.height_offset,
        distance,
        height,
    )


def validate_camera_binding(pm: Any, address: int, reflection_raw: str) -> CameraBinding | None:
    """Validate a previously cached camera address with the reflected layout.

    Returns a fresh ``CameraBinding`` with current values, or ``None`` when the
    cached object is stale (e.g. after a scene switch).
    """
    try:
        class_address, distance_offset, height_offset = _camera_layout(reflection_raw)
    except RuntimeError:
        return None
    address = int(address)
    if address < 0x10000 or _read_ptr(pm, address) != class_address:
        return None
    target = _read_ptr(pm, address + 24)
    if target < 0x10000:
        return None
    try:
        distance = float(pm.read_float(address + distance_offset))
        height = float(pm.read_float(address + height_offset))
    except Exception:
        return None
    if not all(math.isfinite(value) and 0.1 <= value <= 1_000 for value in (distance, height)):
        return None
    return CameraBinding(address, class_address, target, distance_offset, height_offset, distance, height)


def set_camera_height_only(
    pm: Any,
    reflection_raw: str,
    height: float,
    *,
    camera_address: int = 0,
) -> dict[str, Any]:
    """Adjust only ``CameraSmoothFollow.height`` and verify read-back.

    The ``distance`` field is deliberately never written.  ``camera_address``
    accepts the session-cached object so the happy path skips the expensive
    process-wide class scan; pass 0 to re-locate the camera (initialization and
    recovery paths only).

    @author by zb
    """
    target = float(height)
    if not math.isfinite(target) or not 0.1 <= target <= 1_000:
        raise ValueError("镜头高度必须在 0.1 到 1000 之间")
    if not getattr(pm, "allow_writes", False):
        raise PermissionError("当前实验会话未开启内存写入")
    if camera_address:
        binding = validate_camera_binding(pm, int(camera_address), reflection_raw)
        if binding is None:
            raise RuntimeError("缓存镜头对象已失效，请重新初始化")
    else:
        binding = read_camera_binding(pm, reflection_raw)
    distance_before = binding.distance
    height_before = binding.height
    pm.write_float(binding.address + binding.height_offset, target, reason="live camera: height only")
    time.sleep(0.1)
    after = read_camera_view_at(pm, binding)
    if after is None:
        raise RuntimeError("镜头高度写入后无法回读缓存对象")
    if not math.isclose(after.height, target, rel_tol=0.0, abs_tol=0.0001):
        raise RuntimeError(f"镜头高度写入后回读不一致: expected={target}, actual={after.height}")
    return {
        "operation": "set_camera_height_only",
        "camera": f"0x{binding.address:X}",
        "distance_address": f"0x{binding.address + binding.distance_offset:X}",
        "height_address": f"0x{binding.address + binding.height_offset:X}",
        "before": {"distance": distance_before, "height": height_before},
        "after": {"distance": after.distance, "height": after.height},
        "distance_unchanged": math.isclose(after.distance, distance_before, rel_tol=0.0, abs_tol=0.0001),
        "note": "仅写入 height；distance 未写入",
    }
