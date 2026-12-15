# -*- coding: utf-8 -*-
"""Capture the current map's id/name and the player's live local position, and
persist them into the full-map NPC report (``runtime/reports/all_map_npcs.json``).

Workflow: stand in a map and run this once per map ("初始化地图").  The script
reads the business map state from the live ``MapSceneDataComponent`` owned by
the current ``GameScene`` and the player's local position from the hero Unit,
then records a ``map_init`` row.  The map display name is taken from:

  1. manual input (``--name``, or the panel's "地图名" entry);
  2. the live ``MapConfig.Name`` referenced by ``MapSceneDataComponent``;
  3. a real (non-placeholder) name already recorded for that id in the report.

``UnitNpcMono.MapId`` is deliberately not used here.  Runtime verification on
2026-08-02 showed that it can contain an internal scene/node id (for example
184 while the business map is 清河湾/131), so treating it as the current map id
corrupts the persisted map registry.

Persistence is an upsert: re-initializing the same map replaces its previous
``map_init`` row, and every existing ``points`` row of that map whose
``map_name`` is a placeholder ("地图N") is rewritten to the real name.  The NPC
``points`` list and the ``maps`` counts are otherwise untouched.

Usage:
  python tools/map_init_capture.py [--pid N] [--map-id N] [--name 名称] [--out PATH]
"""
from __future__ import annotations

import argparse
import json
import re
import struct
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

if sys.stdout is not None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.paths import local_root

from tools.mail_object_reader import (
    _class_instances,
    _private_writable_regions,
    _read,
    _read_i32,
    _read_i64,
    _read_managed_string,
    _read_ptr,
    read_utf16_string,
    remember_object,
)

REPORT_PATH = local_root(ROOT) / "runtime" / "reports" / "all_map_npcs.json"

# Placeholder names produced by export_map_npcs.py for unknown maps, e.g. 地图124.
_PLACEHOLDER_RE = re.compile(r"地图\d+")


def _class_address(reflection_raw: str, class_name: str) -> int:
    """Return the reflected class address for ``class_name`` or 0."""
    try:
        data = json.loads(reflection_raw)
    except (ValueError, TypeError):
        return 0
    rows = data.get("classes") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return 0
    for row in rows:
        if isinstance(row, dict) and row.get("class") == class_name and row.get("class_address"):
            try:
                return int(str(row["class_address"]), 0)
            except (TypeError, ValueError):
                continue
    return 0


def _cstring(pm: object, pointer: int, limit: int = 160) -> str:
    if not 0x10000 <= pointer < 0x0000800000000000:
        return ""
    raw = _read(pm, pointer, limit)
    if not raw:
        return ""
    try:
        value = raw.split(b"\0", 1)[0].decode("ascii", errors="strict")
    except UnicodeDecodeError:
        return ""
    return value if value and all(0x20 <= ord(char) < 0x7F for char in value) else ""


def _read_float_array(
    pm: object,
    pointer: int,
    *,
    max_length: int = 16,
) -> list[float]:
    """Read a small managed ``System.Single[]`` used by MapConfig."""
    if pointer < 0x10000:
        return []
    length = _read_i64(pm, pointer + 0x18)
    if length is None or not 0 <= length <= max_length:
        return []
    raw = _read(pm, pointer + 0x20, int(length) * 4)
    if raw is None or len(raw) != int(length) * 4:
        return []
    values = struct.unpack(f"<{int(length)}f", raw)
    return [round(float(value), 4) for value in values]


def _read_string_array(
    pm: object,
    pointer: int,
    *,
    max_length: int = 32,
) -> list[str]:
    """Read a small managed ``System.String[]`` used by MapConfig."""
    if pointer < 0x10000:
        return []
    length = _read_i64(pm, pointer + 0x18)
    if length is None or not 0 <= length <= max_length:
        return []
    result: list[str] = []
    for index in range(int(length)):
        value = _read_managed_string(
            pm, _read_ptr(pm, pointer + 0x20 + index * 8)
        )
        if value:
            result.append(value)
    return result


def _metadata_string_hits(pm: object, reflection_raw: str, value: str) -> list[int]:
    """Find an exact IL2CPP metadata name near the reflected ``Scene`` name.

    Generated class names live in a compact metadata mapping.  Anchoring the
    bounded scan to the already-reflected ``Scene`` class avoids hard-coded
    process addresses and avoids scanning unrelated user memory.
    """
    scene_class = _class_address(reflection_raw, "Scene")
    anchor = _read_ptr(pm, scene_class + 0x10) if scene_class else 0
    if anchor < 0x10000:
        return []
    try:
        import pymem.memory
    except ImportError:
        return []
    needle = value.encode("ascii") + b"\0"
    start = max(0x10000, anchor - 32 * 1024 * 1024)
    end = min(0x0000800000000000, anchor + 32 * 1024 * 1024)
    cursor = start
    found: list[int] = []
    while cursor < end:
        try:
            mbi = pymem.memory.virtual_query(pm.process_handle, cursor)
        except Exception:
            break
        base, size = int(mbi.BaseAddress), int(mbi.RegionSize)
        if size <= 0:
            break
        cursor = max(cursor + 0x1000, base + size)
        protection = int(mbi.Protect) & 0xFF
        if int(mbi.State) != 0x1000 or protection in (0, 1):
            continue
        visible_start, visible_end = max(base, start), min(base + size, end)
        offset = 0
        overlap = b""
        visible_size = max(0, visible_end - visible_start)
        while offset < visible_size:
            amount = min(1024 * 1024, visible_size - offset)
            raw = _read(pm, visible_start + offset, amount)
            if raw is None:
                offset += amount
                overlap = b""
                continue
            blob = overlap + raw
            blob_base = visible_start + offset - len(overlap)
            position = 0
            while True:
                hit = blob.find(needle, position)
                if hit < 0:
                    break
                address = blob_base + hit
                if address not in found:
                    found.append(address)
                position = hit + 1
            overlap = blob[-max(1, len(needle) - 1):]
            offset += amount
    return found


def _discover_class_address(
    pm: object,
    reflection_raw: str,
    class_name: str,
    namespace: str,
) -> int:
    """Resolve a generated IL2CPP class descriptor without fixed addresses."""
    reflected = _class_address(reflection_raw, class_name)
    if reflected and _cstring(pm, _read_ptr(pm, reflected + 0x18)) == namespace:
        return reflected
    string_hits = _metadata_string_hits(pm, reflection_raw, class_name)
    if not string_hits:
        return 0
    needles = {address: struct.pack("<Q", address) for address in string_hits}
    deadline = time.monotonic() + 12.0
    scene_class = _class_address(reflection_raw, "Scene")
    start_address = max(0, scene_class - 64 * 1024 * 1024) if scene_class else 0
    for base, size in _private_writable_regions(
        pm, deadline=deadline, start_address=start_address
    ):
        if time.monotonic() >= deadline:
            break
        # Generated class descriptors are allocated close to the reflected
        # Scene descriptor.  Stop after that bounded metadata/object region.
        if scene_class and base > scene_class + 64 * 1024 * 1024:
            break
        offset = 0
        overlap = b""
        while offset < size and time.monotonic() < deadline:
            amount = min(1024 * 1024, size - offset)
            raw = _read(pm, base + offset, amount)
            if raw is None:
                offset += amount
                overlap = b""
                continue
            blob = overlap + raw
            blob_base = base + offset - len(overlap)
            for name_pointer, needle in needles.items():
                position = 0
                while True:
                    hit = blob.find(needle, position)
                    if hit < 0:
                        break
                    klass = blob_base + hit - 0x10
                    if (
                        _read_ptr(pm, klass + 0x10) == name_pointer
                        and _cstring(pm, _read_ptr(pm, klass + 0x10)) == class_name
                        and _cstring(pm, _read_ptr(pm, klass + 0x18)) == namespace
                    ):
                        return klass
                    position = hit + 1
            overlap = blob[-7:]
            offset += amount
    return 0


def read_current_map_context(
    pm: object,
    reflection_raw: str,
    *,
    scene_address: int = 0,
    component_class: int = 0,
) -> dict[str, Any] | None:
    """Read the authoritative business map state owned by ``GameScene``.

    Returns ``map_id``, ``map_name``, ``scene_name`` and ``line``.  The
    component and config ids must agree before the result is accepted.
    """
    from tools.task_live_reader import _find_game_scene, layout_from_reflection

    layout = layout_from_reflection(reflection_raw)
    requested_scene = int(scene_address or 0)
    scene = (
        requested_scene
        if requested_scene and _read_ptr(pm, requested_scene) == layout.scene_class
        else _find_game_scene(pm, layout)
    )
    if not scene:
        return None
    component_class = int(component_class or 0)
    if not component_class:
        component_class = discover_class_address(
            pm, reflection_raw, "MapSceneDataComponent", "Sining"
        )
    if not component_class:
        return None
    for hot_only in (True, False):
        for address in _class_instances(pm, component_class, hot_only=hot_only):
            if _read_ptr(pm, address) != component_class:
                continue
            if _read_ptr(pm, address + 0x28) != scene and _read_ptr(pm, address + 0x38) != scene:
                continue
            map_id = _read_i32(pm, address + 0x50)
            config = _read_ptr(pm, address + 0x58)
            config_id = _read_i32(pm, config + 0x10)
            if map_id is None or not 0 < map_id <= 99_999 or config_id != map_id:
                continue
            remember_object(pm, address)
            return {
                "map_id": int(map_id),
                "map_name": read_utf16_string(pm, _read_ptr(pm, config + 0x18)),
                "scene_name": (
                    read_utf16_string(pm, _read_ptr(pm, address + 0x60))
                    or read_utf16_string(pm, _read_ptr(pm, config + 0x20))
                ),
                "resource_name": read_utf16_string(pm, _read_ptr(pm, config + 0x28)),
                "line": int(_read_i32(pm, address + 0x6C) or 0),
                "ui_map_position_start": _read_float_array(pm, _read_ptr(pm, config + 0xC0)),
                "ui_map_position_end": _read_float_array(pm, _read_ptr(pm, config + 0xC8)),
                "scene_position_start": _read_float_array(pm, _read_ptr(pm, config + 0xD0)),
                "scene_position_end": _read_float_array(pm, _read_ptr(pm, config + 0xD8)),
                "small_map_show": _read_string_array(pm, _read_ptr(pm, config + 0xE0)),
                "component_address": f"0x{address:X}",
                "config_address": f"0x{config:X}",
            }
    return None


def read_map_component_cheap(
    pm: Any,
    *,
    scene: int,
    component_address: int,
    component_class: int,
    include_mapping: bool = False,
) -> dict[str, Any] | None:
    """用已缓存的组件地址廉价读取地图上下文。

    类指针、场景归属（+0x28/+0x38）和 map_id/config 一致性全部通过才返回；
    切图后对象被复用、字段原地更新时，这条路径是毫秒级。
    """
    address = int(component_address or 0)
    cls = int(component_class or 0)
    if not address or not cls:
        return None
    if _read_ptr(pm, address) != cls:
        return None
    if _read_ptr(pm, address + 0x28) != scene and _read_ptr(pm, address + 0x38) != scene:
        return None
    map_id = _read_i32(pm, address + 0x50)
    config = _read_ptr(pm, address + 0x58)
    config_id = _read_i32(pm, config + 0x10)
    if map_id is None or not 0 < map_id <= 99_999 or config_id != map_id:
        return None
    result = {
        "map_id": int(map_id),
        "map_name": read_utf16_string(pm, _read_ptr(pm, config + 0x18)),
        "scene_name": (
            read_utf16_string(pm, _read_ptr(pm, address + 0x60))
            or read_utf16_string(pm, _read_ptr(pm, config + 0x20))
        ),
        "resource_name": read_utf16_string(pm, _read_ptr(pm, config + 0x28)),
        "line": int(_read_i32(pm, address + 0x6C) or 0),
    }
    if include_mapping:
        for name, offset in (("ui_map_position_start", 0xC0), ("ui_map_position_end", 0xC8),
                             ("scene_position_start", 0xD0), ("scene_position_end", 0xD8)):
            result[name] = _read_float_array(pm, _read_ptr(pm, config + offset))
    return result


def find_registered_map_component(pm: Any, scene: int) -> int:
    """只查场景注册表，可在内存扫描冷却期间廉价重试。"""
    if scene < 0x10000:
        return 0
    from tools.task_live_reader import find_scene_component
    component = find_scene_component(pm, scene, "Sining.MapSceneDataComponent")
    if component and read_map_component_cheap(pm, scene=scene, component_address=component,
                                             component_class=_read_ptr(pm, component)):
        remember_object(pm, component)
        return component
    return 0


def find_map_component_by_scene(pm: Any, scene: int) -> int:
    """在热区/分片里反查引用 GameScene 的 MapSceneDataComponent 实例。

    命中位置减 0x28/0x38 即为候选组件；校验类名、命名空间和 map_id/config
    后返回实例地址（同时可用于推导类地址）。热区命中时只需几十 MiB 读取。
    """
    if scene < 0x10000:
        return 0
    component = find_registered_map_component(pm, scene)
    if component:
        return component
    try:
        for hot_only in (True, False):
            for hit in _class_instances(pm, scene, hot_only=hot_only):
                for delta in (0x28, 0x38):
                    component = int(hit) - delta
                    if component < 0x10000:
                        continue
                    if (
                        _read_ptr(pm, component + 0x28) != scene
                        and _read_ptr(pm, component + 0x38) != scene
                    ):
                        continue
                    cls = _read_ptr(pm, component)
                    if cls < 0x10000:
                        continue
                    try:
                        if _cstring(pm, _read_ptr(pm, cls + 0x10)) != "MapSceneDataComponent":
                            continue
                        if _cstring(pm, _read_ptr(pm, cls + 0x18)) != "Sining":
                            continue
                    except Exception:
                        continue
                    map_id = _read_i32(pm, component + 0x50)
                    config = _read_ptr(pm, component + 0x58)
                    if config < 0x10000:
                        continue
                    config_id = _read_i32(pm, config + 0x10)
                    if map_id is None or not 0 < map_id <= 99_999 or config_id != map_id:
                        continue
                    remember_object(pm, component)
                    return component
    except Exception:
        return 0
    return 0


def read_current_map_id(
    pm: object,
    reflection_raw: str,
    *,
    scene_address: int = 0,
) -> int:
    """Return the current business ``MapConfig.Id``; never use UnitNpcMono."""
    context = read_current_map_context(
        pm, reflection_raw, scene_address=scene_address
    )
    return int(context.get("map_id") or 0) if context else 0


def _is_placeholder_name(name: Any, map_id: int) -> bool:
    """True when ``name`` is the export placeholder "地图N" (or blank)."""
    text = str(name or "").strip()
    if not text:
        return True
    if text == f"地图{map_id}":
        return True
    return bool(_PLACEHOLDER_RE.fullmatch(text))


def resolve_known_map_name(report: dict[str, Any], map_id: int) -> str:
    """Return a previously captured real name for ``map_id``, else ""."""
    if not isinstance(report, dict) or not map_id:
        return ""
    entries = report.get("map_init")
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, dict) and entry.get("map_id") == map_id:
                name = str(entry.get("map_name") or "")
                if not _is_placeholder_name(name, map_id):
                    return name
    points = report.get("points")
    if isinstance(points, list):
        for point in points:
            if isinstance(point, dict) and point.get("map_id") == map_id:
                name = str(point.get("map_name") or "")
                if not _is_placeholder_name(name, map_id):
                    return name
    return ""


def load_report(path: Path) -> dict[str, Any]:
    """Load the full-map NPC report, or a fresh skeleton when it is missing.

    Raises ValueError on a corrupt existing file so it is never clobbered.

    @author by zb
    """
    target = Path(path)
    if not target.is_file():
        return {"source": "map_init captures appended", "map_init": []}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法解析 {target}: {exc}") from exc
    return data if isinstance(data, dict) else {"source": "map_init captures appended", "map_init": []}


def save_report(path: Path, data: dict[str, Any]) -> None:
    """Atomically persist the report (tmp file + replace)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(target)


def capture_current_map(
    pm: object,
    bridge: object,
    *,
    map_id: int | None = None,
    name: str | None = None,
    scene_address: int = 0,
    reflection_raw: str | None = None,
    report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Capture the current map id and the player's local position into a
    ``map_init`` record (not yet persisted).

    ``map_id`` and ``name`` override the automatic reads.  The map name comes
    from explicit input or a previously recorded real name; when neither is
    available it is left empty (the player fills it in on a later run).
    ``scene_address`` is the panel's cached GameScene address and skips a
    process-wide class scan.

    @author by zb
    """
    from tools.live_movement import read_player_binding
    from tools.task_live_reader import layout_from_reflection

    raw = reflection_raw if reflection_raw is not None else bridge.task_reflect()
    layout = layout_from_reflection(raw)
    player = read_player_binding(pm, layout, scene_address=scene_address)
    position = tuple(round(float(value), 3) for value in player.position)

    runtime_map = read_current_map_context(
        pm, raw, scene_address=scene_address or player.scene
    )
    resolved_map_id = int(map_id or 0)
    if not resolved_map_id:
        resolved_map_id = int(runtime_map.get("map_id") or 0) if runtime_map else 0
    if not resolved_map_id:
        raise RuntimeError("未能从 MapSceneDataComponent 自动读取当前地图ID；请用 --map-id 指定")

    explicit_name = str(name or "").strip()
    if explicit_name:
        resolved_name, name_source = explicit_name, "user"
    elif runtime_map and int(runtime_map.get("map_id") or 0) == resolved_map_id and runtime_map.get("map_name"):
        resolved_name, name_source = str(runtime_map["map_name"]), "runtime-map-config"
    else:
        known = resolve_known_map_name(report if isinstance(report, dict) else {}, resolved_map_id)
        resolved_name, name_source = (known, "registry") if known else ("", "unknown")

    return {
        "map_id": resolved_map_id,
        "map_name": resolved_name,
        "name_source": name_source,
        "position": list(position),
        "coordinate_frame": "local",
        "scene_name": str(runtime_map.get("scene_name") or "") if runtime_map else "",
        "resource_name": str(runtime_map.get("resource_name") or "") if runtime_map else "",
        "line": int(runtime_map.get("line") or 0) if runtime_map else 0,
        "ui_map_position_start": list(runtime_map.get("ui_map_position_start") or []) if runtime_map else [],
        "ui_map_position_end": list(runtime_map.get("ui_map_position_end") or []) if runtime_map else [],
        "scene_position_start": list(runtime_map.get("scene_position_start") or []) if runtime_map else [],
        "scene_position_end": list(runtime_map.get("scene_position_end") or []) if runtime_map else [],
        "small_map_show": list(runtime_map.get("small_map_show") or []) if runtime_map else [],
        "captured_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def persist_map_init(data: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    """Merge one captured map into the report (upsert ``map_init`` + name fix).

    The NPC ``points`` list and ``maps`` counts are left untouched; only
    placeholder ``map_name`` values for this map are rewritten.

    @author by zb
    """
    map_id = int(record.get("map_id") or 0)
    name = str(record.get("map_name") or "")
    if not map_id:
        raise ValueError("缺少有效的地图ID")
    entries = data.get("map_init")
    if not isinstance(entries, list):
        entries = []
        data["map_init"] = entries
    existed = False
    for entry in entries:
        if isinstance(entry, dict) and entry.get("map_id") == map_id:
            existed = True
            for key in (
                "map_name", "name_source", "position", "coordinate_frame",
                "scene_name", "resource_name", "line",
                "ui_map_position_start", "ui_map_position_end",
                "scene_position_start", "scene_position_end", "small_map_show",
                "captured_at",
            ):
                entry[key] = record.get(key)
            break
    if not existed:
        entries.append(dict(record))

    updated_points = 0
    if name:
        points = data.get("points")
        if isinstance(points, list):
            for point in points:
                if (
                    isinstance(point, dict)
                    and point.get("map_id") == map_id
                    and _is_placeholder_name(point.get("map_name"), map_id)
                ):
                    point["map_name"] = name
                    updated_points += 1

    return {
        "operation": "map_init",
        "action": "updated" if existed else "added",
        "map_id": map_id,
        "map_name": name,
        "name_source": record.get("name_source", "unknown"),
        "scene_name": str(record.get("scene_name") or ""),
        "resource_name": str(record.get("resource_name") or ""),
        "line": int(record.get("line") or 0),
        "ui_map_position_start": list(record.get("ui_map_position_start") or []),
        "ui_map_position_end": list(record.get("ui_map_position_end") or []),
        "scene_position_start": list(record.get("scene_position_start") or []),
        "scene_position_end": list(record.get("scene_position_end") or []),
        "small_map_show": list(record.get("small_map_show") or []),
        "position": list(record.get("position") or []),
        "captured_at": record.get("captured_at"),
        "updated_point_names": updated_points,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="初始化地图：捕获当前地图ID/名称与玩家本地坐标并持久化到 all_map_npcs.json")
    parser.add_argument("--pid", type=int, default=None)
    parser.add_argument("--map-id", type=int, default=None, help="当前地图ID（自动读取失败时指定）")
    parser.add_argument("--name", type=str, default=None, help="当前地图名称（留空则记录为未知）")
    parser.add_argument("--out", type=str, default=None)
    args = parser.parse_args()

    from memory.session import ProcessSession
    from memory.xyjz_bridge import ensure_bridge
    from tools.xyjz_memory_reader import find_game_process

    pid = args.pid or find_game_process()
    if pid is None:
        print("未找到侠义九州模拟器进程")
        return 1
    bridge, _info = ensure_bridge(pid)
    pm = ProcessSession(pid).open()
    try:
        report_path = Path(args.out) if args.out else REPORT_PATH
        report = load_report(report_path)
        record = capture_current_map(
            pm, bridge, map_id=args.map_id, name=args.name, report=report
        )
        if not record.get("map_name") or record.get("name_source") == "unknown":
            if sys.stdin.isatty():
                prompt = input(f"请输入当前地图名称 (MapId={record['map_id']}, 直接回车记录为未知): ").strip()
                if prompt:
                    record["map_name"] = prompt
                    record["name_source"] = "user"
            else:
                print(f"警告: 未提供地图名称，MapId={record['map_id']} 将记录为未知")
        summary = persist_map_init(report, record)
        save_report(report_path, report)
        print(f"已捕获: MapId={summary['map_id']} 名称={summary['map_name'] or '(未知)'} 来源={summary['name_source']}")
        print(f"  玩家本地坐标={summary['position']}  时间={summary['captured_at']}")
        print(f"持久化: {summary['action']}，已更新占位名点位 {summary['updated_point_names']} 个")
        print(f"写出: {report_path}")
        return 0
    finally:
        bridge.close()


if __name__ == "__main__":
    raise SystemExit(main())
def _discover_class_global(
    pm: object,
    class_name: str,
    namespace: str,
) -> int:
    """全进程类发现：搜类名 UTF-8 字符串 -> 反查指向它的 8 字节指针 -> 校验类描述符。

    ``_discover_class_address`` 只在 Scene 类名指针 ±32MB 内搜索，而
    MapSceneDataComponent 等类的描述符可能落在低地址区（如 0x7DBB7720），
    会被误判为不存在。这里放开到全进程，用 pattern_scan_all 完成。

    @author by zb
    """
    import struct as _struct
    try:
        import pymem.pattern
    except ImportError:
        return 0
    needle = class_name.encode("ascii") + b"\x00"
    try:
        string_hits = pymem.pattern.pattern_scan_all(
            pm.process_handle, needle, return_multiple=True
        ) or []
    except Exception:
        return 0

    def _key(address: int) -> int:
        # 堆区（0x200000000-0x300000000）里的 il2cpp metadata 字符串优先，
        # 其余（如 DLL 内嵌副本）靠后，减少无效指针扫描轮数。
        return 0 if 0x200000000 <= address < 0x300000000 else 1

    for string_address in sorted(string_hits, key=_key):
        if string_address < 0x10000:
            continue
        try:
            refs = pymem.pattern.pattern_scan_all(
                pm.process_handle,
                _struct.pack("<Q", int(string_address)),
                return_multiple=True,
            ) or []
        except Exception:
            continue
        for ref in refs:
            klass = int(ref) - 0x10
            if klass < 0x10000:
                continue
            try:
                if _read_ptr(pm, klass + 0x10) != int(string_address):
                    continue
                name = _cstring(pm, _read_ptr(pm, klass + 0x10))
                ns = _cstring(pm, _read_ptr(pm, klass + 0x18))
            except Exception:
                continue
            if name == class_name and ns == namespace:
                return klass
    return 0


def discover_class_address(
    pm: object,
    reflection_raw: str,
    class_name: str,
    namespace: str,
) -> int:
    """反射优先 + 局部字符串搜索 + 全进程兜底；结果不缓存（由调用方缓存）。"""
    address = _discover_class_address(pm, reflection_raw, class_name, namespace)
    if address:
        return address
    return _discover_class_global(pm, class_name, namespace)
