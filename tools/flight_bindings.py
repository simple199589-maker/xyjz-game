# -*- coding: utf-8 -*-
"""Turn a read-only flight candidate into a PID-scoped verified binding.

This module does not search memory and does not write the game process.  It
only re-reads addresses already produced by ``flight_research`` twice, checks
the object header and value shape, then atomically records the evidence in the
local binding file.
"""

from __future__ import annotations

import json
import math
import os
import struct
import time
from pathlib import Path
from typing import Any

from common.paths import local_root


ROOT = Path(__file__).resolve().parents[1]
BINDINGS_PATH = local_root(ROOT) / "config" / "flight_bindings.json"
MAX_POINTER = 0x0000800000000000


def _read(pm: Any, address: int, size: int) -> bytes | None:
    if not 0x10000 <= int(address) < MAX_POINTER or size <= 0:
        return None
    try:
        raw = bytes(pm.read_bytes(int(address), int(size)))
    except Exception:
        return None
    return raw if len(raw) == size else None


def _read_value(pm: Any, entry: dict[str, Any], name: str) -> Any:
    address = int(entry.get("address", 0) or 0)
    raw = _read(pm, address, 12 if name == "position" else 4)
    if raw is None:
        return None
    if name == "position":
        value = struct.unpack("<3f", raw)
        if not all(math.isfinite(item) and abs(item) <= 1_000_000 for item in value):
            return None
        return tuple(round(item, 5) for item in value)
    value = struct.unpack("<f", raw)[0]
    if not math.isfinite(value) or abs(value) > 1_000_000:
        return None
    return round(value, 5)


def _stable_entry(pm: Any, entry: Any, name: str, *, interval: float) -> tuple[bool, Any]:
    if not isinstance(entry, dict):
        return False, None
    try:
        object_address = int(entry["object_address"])
        address = int(entry["address"])
        offset = int(entry["offset"])
        class_address = int(entry["class_address"])
    except (KeyError, TypeError, ValueError):
        return False, None
    if not (0x10000 <= object_address < MAX_POINTER and 0x10000 <= class_address < MAX_POINTER):
        return False, None
    if offset < 0 or offset > 0x1000 or address != object_address + offset:
        return False, None
    first_header = _read(pm, object_address, 8)
    if first_header is None or struct.unpack("<Q", first_header)[0] != class_address:
        return False, None
    first_value = _read_value(pm, entry, name)
    if first_value is None:
        return False, None
    time.sleep(max(0.01, min(float(interval), 0.25)))
    second_header = _read(pm, object_address, 8)
    second_value = _read_value(pm, entry, name)
    if second_header is None or struct.unpack("<Q", second_header)[0] != class_address:
        return False, None
    if second_value is None:
        return False, None
    return True, second_value


def _bridge_field(bridge_info: Any, name: str, default: Any = None) -> Any:
    if bridge_info is None:
        return default
    if isinstance(bridge_info, dict):
        return bridge_info.get(name, default)
    return getattr(bridge_info, name, default)


def verify_and_write_bindings(
    pm: Any,
    candidate: dict[str, Any] | None,
    *,
    pid: int,
    bridge_info: Any = None,
    path: Path | None = None,
    interval: float = 0.08,
) -> dict[str, Any]:
    """Verify candidate addresses twice and persist only this PID's binding."""
    if not isinstance(candidate, dict):
        return {"verified": False, "reason": "没有可核验的飞行对象候选"}
    verified: dict[str, Any] = {}
    evidence: dict[str, Any] = {}
    for name in ("position", "speed", "camera_height"):
        entry = candidate.get(name)
        if entry is None:
            continue
        ok, value = _stable_entry(pm, entry, name, interval=interval)
        if not ok:
            continue
        verified[name] = int(entry["address"])
        evidence[name] = {
            "address": int(entry["address"]),
            "object_address": int(entry["object_address"]),
            "object_class": entry.get("object_class"),
            "class_address": int(entry["class_address"]),
            "offset": int(entry["offset"]),
            "value_after_check": value,
            "source": entry.get("source", ""),
        }
    if "position" not in verified:
        return {
            "verified": False,
            "reason": "position 对象头或字段值未通过两次只读核验",
            "verified_fields": sorted(verified),
        }

    target = Path(path or Path(os.environ.get("XYJZ_FLIGHT_BINDINGS", str(BINDINGS_PATH))))
    payload: dict[str, Any] = {
        "verified": True,
        "game": "侠义九州 S5",
        "pid": int(pid),
        "module_base": _bridge_field(bridge_info, "module_base"),
        "game_assembly_base": _bridge_field(bridge_info, "game_assembly_base"),
        "bridge_build_id": _bridge_field(bridge_info, "build_id"),
        "position": verified.get("position"),
        "velocity": None,
        "acceleration": None,
        "speed": verified.get("speed"),
        "camera_height": verified.get("camera_height"),
        "camera_fov": None,
        "view_distance": None,
        "map_transition": None,
        "evidence": evidence,
        "note": "由玩家组件引用链和两次只读对象头核验生成；仅对当前 PID 有效。",
        "verified_at": time.time(),
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{int(pid)}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(target)
    return {
        "verified": True,
        "path": str(target),
        "pid": int(pid),
        "verified_fields": sorted(verified),
        "binding": payload,
    }


__all__ = ["verify_and_write_bindings"]
