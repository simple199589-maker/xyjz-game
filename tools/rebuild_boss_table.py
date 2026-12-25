# -*- coding: utf-8 -*-
"""One-time offline build: decode MonsterPointConfigData + MapConfigData, and
attribute every boss point to its map.

Outputs:
  runtime/reports/monster_points_all_offline.json   all 7154 monster points
  runtime/reports/boss_by_map.json                  boss points with map ids
  runtime/reports/map_names.json                    map id -> name/resource

The MPC point id encodes the map: ``id // 10^k`` matches a MapConfig id for the
right ``k``; the geometry (collision grid containment) is kept as a fallback
reference.
"""
from __future__ import annotations

import json
import struct
import sys
from pathlib import Path
from typing import Any

from common.paths import local_root

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
REPORT_DIR = local_root(ROOT) / "runtime" / "reports"
MPC_RAW = REPORT_DIR / "raw_MonsterPointConfigData.bytes"
MAP_RAW = REPORT_DIR / "raw_MapConfigData.bytes"


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


def _decode_msg(buf: bytes, pos: int, end: int, depth: int = 0) -> list[tuple[int, int, Any]]:
    out: list[tuple[int, int, Any]] = []
    while pos < end:
        tag, pos = _read_varint(buf, pos)
        field = tag >> 3
        wt = tag & 7
        if wt == 0:
            v, pos = _read_varint(buf, pos)
            out.append((field, wt, v))
        elif wt == 1:
            out.append((field, wt, buf[pos : pos + 8]))
            pos += 8
        elif wt == 2:
            ln, pos = _read_varint(buf, pos)
            sub = buf[pos : pos + ln]
            pos += ln
            if depth < 8 and ln >= 2:
                try:
                    subf = _decode_msg(sub, 0, len(sub), depth + 1)
                    if len(subf) >= 2:
                        out.append((field, wt, ("MSG", subf)))
                        continue
                except Exception:  # noqa: BLE001
                    pass
            out.append((field, wt, sub))
        elif wt == 5:
            out.append((field, wt, buf[pos : pos + 4]))
            pos += 4
        else:
            raise ValueError(f"bad wire type {wt}")
    return out


def _f32(b: bytes) -> float:
    return struct.unpack("<f", b)[0] if len(b) == 4 else 0.0


def _try_utf8(v: bytes) -> str | None:
    if isinstance(v, tuple):
        return None
    try:
        s = v.decode("utf-8")
    except (UnicodeDecodeError, AttributeError):
        return None
    if s and all(c == "\n" or c == "\t" or c == "\r" or 0x20 <= ord(c) < 0x7F or 0x4E00 <= ord(c) <= 0x9FFF for c in s):
        return s
    return None


def _extract_entries(blob: bytes) -> list[bytes]:
    out: list[bytes] = []
    pos = 0
    while pos < len(blob):
        tag, pos = _read_varint(blob, pos)
        if tag >> 3 != 1 or (tag & 7) != 2:
            break
        ln, pos = _read_varint(blob, pos)
        out.append(blob[pos : pos + ln])
        pos += ln
    return out


def _parse_mpc_entry(payload: bytes) -> dict[str, Any]:
    fields = _decode_msg(payload, 0, len(payload))
    rec: dict[str, Any] = {"id": None, "config_id": None, "pos": None, "path_type": None,
                           "path_pos": None, "go_back": None, "angle_y": None, "scale": None, "is_boss": None}
    pos3: list[float] = []
    for f, wt, v in fields:
        if f == 3 and wt == 5:
            pos3.append(_f32(v))
        elif f == 5:
            if isinstance(v, tuple) and v[0] == "MSG":
                rec["path_pos"] = [_f32(x) for _sf, _swt, x in v[1] if _swt == 5]
            elif wt == 5:
                rec["path_pos"] = [_f32(v)]
        elif f == 1 and wt == 0:
            rec["id"] = v
        elif f == 2 and wt == 0:
            rec["config_id"] = v
        elif f == 4 and wt == 0:
            rec["path_type"] = v
        elif f == 6 and wt == 0:
            rec["go_back"] = v
        elif f == 7 and wt == 5:
            rec["angle_y"] = _f32(v)
        elif f == 8 and wt == 5:
            rec["scale"] = _f32(v)
        elif f == 9 and wt == 0:
            rec["is_boss"] = v
    if len(pos3) >= 3:
        rec["pos"] = [round(pos3[0], 4), round(pos3[1], 4), round(pos3[2], 4)]
    return rec


def _parse_map_entry(payload: bytes) -> dict[str, Any]:
    fields = _decode_msg(payload, 0, len(payload))
    rec: dict[str, Any] = {}
    for f, wt, v in fields:
        if wt == 0:
            rec[f] = v
        elif wt == 2:
            s = _try_utf8(v)
            rec[f] = s if s is not None else None
        elif wt == 5:
            rec[f] = round(_f32(v), 3)
    return rec


def main() -> None:
    if not MPC_RAW.is_file() or not MAP_RAW.is_file():
        raise FileNotFoundError("缺少 raw_MonsterPointConfigData.bytes / raw_MapConfigData.bytes")

    rows = [_parse_mpc_entry(p) for p in _extract_entries(MPC_RAW.read_bytes())]
    map_info: dict[int, dict[str, Any]] = {}
    for e in _extract_entries(MAP_RAW.read_bytes()):
        rec = _parse_map_entry(e)
        mid = rec.get(1)
        if isinstance(mid, int):
            map_info[mid] = {
                "name": rec.get(2),
                "scene": rec.get(3),
                "resource": rec.get(4) or rec.get(25),
            }

    def resolve_map_id(point_id: int) -> int | None:
        candidates = []
        for k in (4, 5, 6):
            m = point_id // (10 ** k)
            if m in map_info:
                candidates.append((k, m))
        if not candidates:
            return None
        candidates.sort()
        return candidates[0][1]

    bosses = [r for r in rows if r.get("is_boss") == 1]
    boss_rows = []
    for b in bosses:
        mid = resolve_map_id(b["id"])
        info = map_info.get(mid, {}) if mid else {}
        boss_rows.append({
            "config_id": b["config_id"],
            "id": b["id"],
            "pos": b["pos"],
            "path_type": b.get("path_type"),
            "scale": b.get("scale"),
            "angle_y": b.get("angle_y"),
            "map_id": mid,
            "map_name": info.get("name"),
            "map_resource": info.get("resource"),
        })

    (REPORT_DIR / "monster_points_all_offline.json").write_text(
        json.dumps({"source": "raw_MonsterPointConfigData.bytes (offline)", "count": len(rows),
                    "boss_count": len(bosses), "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    (REPORT_DIR / "boss_by_map.json").write_text(
        json.dumps(boss_rows, ensure_ascii=False, indent=1), encoding="utf-8")
    (REPORT_DIR / "map_names.json").write_text(
        json.dumps(map_info, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"points={len(rows)} bosses={len(bosses)} unresolved={sum(1 for r in boss_rows if not r.get('map_id'))}")
    print("saved monster_points_all_offline.json / boss_by_map.json / map_names.json")


if __name__ == "__main__":
    main()
