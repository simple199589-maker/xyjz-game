# -*- coding: utf-8 -*-
"""One-shot exporter: reverse the in-game full-map NPC point table to JSON.

The game keeps its complete map-NPC catalog in an ``NpcPointConfigData``
singleton (AProto config) whose ``List`` holds every ``NpcPointConfig`` on every
map (id, configId, position, mapId).  ``UnitConfig`` maps configId to the NPC
display name.  This script reads both once and writes:

    runtime/reports/all_map_npcs.json

The dev panel only ever reads that file afterwards, so this scan (two single
class-pointer sweeps) runs exactly once per export.

Usage:
  python tools/export_map_npcs.py [--pid N] [--out PATH]
"""
from __future__ import annotations

import argparse
import json
import re
import struct
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.paths import local_root

from memory.session import ProcessSession
from tools.mail_object_reader import _read, _read_i32, _read_managed_string, _read_ptr


# MapId -> Chinese map name. 101/108 are confirmed by cross-matching the NPC
# names against the WSP map tables (清河村 / 无双城).  The rest are inferred from
# the NPC roles present on that map and can be refined as more maps are visited.
MAP_NAMES: dict[int, str] = {
    101: "清河村",
    108: "无双城",
    124: "地图124",
    127: "地图127",
    131: "清河湾",
    151: "落霞山",
    152: "地图152",
    161: "地图161",
    191: "地图191",
    1711: "帮会驻地",
    1901: "地图1901",
    1911: "军需驻地",
    1921: "军需驻地",
    1922: "军需驻地",
    1923: "军需驻地",
    1924: "军需驻地",
    5101: "地图5101",
}


def _read_npc_point_position(pm: object, pt: int) -> tuple[tuple[float, float, float], str]:
    """Read ``NpcPointConfig.Position`` and report its coordinate frame.

    Current runtime layout (verified 2026-08-02, build 2026080136): the field
    at +0x18 is a u64 *pointer* to a ``System.Single[]`` wrapper whose header is
    [klass@0][monitor@8][0x10=0][0x18=length(3)][0x20=elements].  The elements
    are LOCAL coordinates (same frame as the live Unit.position): a live
    拦路贼 monster matched its config point exactly (distance 0.00), and the
    清河村 NPC positions match the WSP local table.

    Legacy fallback (older hotfix that exported "world" 3200-3300 coordinates):
    inline floats at +0x18 / +0x28 / +0x38.

    Returns ``(position, frame)`` where frame is ``"local"`` or ``"world"``.
    """
    import math as _math

    pos_ptr = _read_ptr(pm, pt + 0x18)
    if 0x10000 <= pos_ptr < 0x0000800000000000:
        length = _read_i32(pm, pos_ptr + 0x18)
        if length == 3:
            raw = _read(pm, pos_ptr + 0x20, 12)
            if raw is not None and len(raw) == 12:
                values = struct.unpack("<3f", raw)
                if all(_math.isfinite(v) and abs(v) <= 100_000 for v in values):
                    return values, "local"
    # Legacy layout fallback (world frame).
    def _legacy(offset: int) -> float:
        raw = _read(pm, pt + offset, 4)
        return struct.unpack("<f", raw)[0] if raw and len(raw) == 4 else 0.0

    return (_legacy(0x18), _legacy(0x28), _legacy(0x38)), "world"


def _read_utf16_name(pm: object, pointer: int) -> str:
    """Read an IL2CPP managed string as plain UTF-16LE.

    ``_read_managed_string`` is NOT used here: it tries a UTF-8->GB18030 repair
    that corrupts already-correct Chinese names (e.g. 仓吉 becomes 浠撳悏).  The
    in-game NPC names are stored as normal UTF-16LE, so a direct decode is the
    correct and stable reader.
    """
    if pointer < 0x10000:
        return ""
    length = _read_i32(pm, pointer + 0x10)
    if length is None or not 0 <= length <= 256:
        return ""
    raw = _read(pm, pointer + 0x14, length * 2)
    if raw is None or len(raw) != length * 2:
        return ""
    value = raw.decode("utf-16le", errors="replace").strip()
    if any(ord(char) < 0x20 and char not in "\t\n\r" for char in value):
        return ""
    return value


def _scan_class(pm: object, class_address: int) -> list[int]:
    """Single class-pointer sweep. Heavy (~seconds); call sparingly."""
    import pymem.pattern

    needle = re.escape(struct.pack("<Q", int(class_address)))
    hits = pymem.pattern.pattern_scan_all(pm.process_handle, needle, return_multiple=True) or []
    return [int(address) for address in hits]


def _find_singleton(pm: object, class_address: int, *, validate: bool) -> int:
    """Locate the config singleton whose List field is populated."""
    for candidate in _scan_class(pm, class_address):
        lst = _read_ptr(pm, candidate + 0x10)
        if not 0x10000 <= lst < 0x0000800000000000:
            continue
        size = _read_i32(pm, lst + 0x18)
        if validate and not (0 < size <= 5000):
            continue
        items = _read_ptr(pm, lst + 0x10)
        if not 0x10000 <= items < 0x0000800000000000:
            continue
        return candidate
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Export in-game full-map NPC point table to JSON")
    parser.add_argument("--pid", type=int, default=None)
    parser.add_argument("--out", type=str, default=None)
    args = parser.parse_args()

    from memory.xyjz_bridge import ensure_bridge
    from tools.xyjz_memory_reader import find_game_process

    pid = args.pid or find_game_process()
    if pid is None:
        print("未找到侠义九州模拟器进程")
        return 1
    bridge, _info = ensure_bridge(pid)
    pm = ProcessSession(pid, allow_writes=True).open()
    reflection = bridge.task_reflect()
    data = json.loads(reflection)
    rows = data.get("classes", []) if isinstance(data, dict) else []

    def cls_addr(name: str) -> int:
        for row in rows:
            if isinstance(row, dict) and row.get("class") == name and row.get("class_address"):
                return int(str(row["class_address"]), 0)
        return 0

    npc_point_data_cls = cls_addr("NpcPointConfigData")
    unit_config_cls = cls_addr("UnitConfig")
    print(f"NpcPointConfigData class=0x{npc_point_data_cls:X}  UnitConfig class=0x{unit_config_cls:X}")

    # 1. Locate the NpcPointConfigData singleton (single sweep).
    singleton = _find_singleton(pm, npc_point_data_cls, validate=True)
    if not singleton:
        print("未定位到 NpcPointConfigData 单例")
        return 1
    print(f"NpcPointConfigData 单例: 0x{singleton:X}")

    lst = _read_ptr(pm, singleton + 0x10)
    size = _read_i32(pm, lst + 0x18)
    items = _read_ptr(pm, lst + 0x10)
    print(f"List=0x{lst:X} size={size}")

    # 2. ConfigId -> UnitConfig name map (single sweep).
    name_map: dict[int, str] = {}
    if unit_config_cls:
        for candidate in _scan_class(pm, unit_config_cls):
            if _read_ptr(pm, candidate) != unit_config_cls:
                continue
            cfg_id = _read_i32(pm, candidate + 0x10)  # <Id>
            name = _read_utf16_name(pm, _read_ptr(pm, candidate + 0x88))  # <Name>
            if cfg_id and name:
                name_map.setdefault(cfg_id, name)
    print(f"UnitConfig 名字映射: {len(name_map)} 条")

    # 3. Read every NpcPointConfig.
    points: list[dict[str, object]] = []
    maps: dict[int, int] = {}
    for index in range(size):
        pt = _read_ptr(pm, items + 0x20 + index * 8)
        if not pt or pt < 0x10000:
            continue
        point_id = _read_i32(pm, pt + 0x10)
        config_id = _read_i32(pm, pt + 0x14)
        position, frame = _read_npc_point_position(pm, pt)
        x, y, z = (round(float(v), 3) for v in position)
        map_id = _read_i32(pm, pt + 0x48)
        maps[map_id] = maps.get(map_id, 0) + 1
        points.append(
            {
                "point_id": point_id,
                "config_id": config_id,
                "name": name_map.get(config_id, ""),
                "map_id": map_id,
                "map_name": MAP_NAMES.get(map_id, f"地图{map_id}"),
                "position": [round(x, 3), round(y, 3), round(z, 3)],
                "coordinate_frame": frame,
            }
        )

    # 4. Persist.
    out = Path(args.out or local_root(ROOT) / "runtime" / "reports" / "all_map_npcs.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    frames = {point.get("coordinate_frame") for point in points}
    payload = {
        "source": "in-game NpcPointConfigData singleton + UnitConfig",
        "pid": int(pid),
        "game_assembly_base": f"0x{_info.game_assembly_base:X}",
        "singleton_address": f"0x{singleton:X}",
        "point_count": len(points),
        "map_count": len(maps),
        "maps": maps,
        "coordinate_frame": "local" if frames == {"local"} else ("world" if frames == {"world"} else "mixed"),
        "points": points,
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n导出完成: {out}")
    print(f"总点位: {len(points)}  地图数: {len(maps)}")
    print(f"各地图点位: {maps}")
    bridge.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
