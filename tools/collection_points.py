# -*- coding: utf-8 -*-
"""离线采集物刷新点，以及挂机/找门途中实际见到的矿点。

数据源：``runtime/reports/version_*/`` 下的配置表（protobuf 明文）：

- ``CollectionPointConfigData``：点位 ID、本地坐标、采集物 ``UnitConfig`` ID
- ``UnitConfigData``：把采集物 ID 翻译成名称（铜矿、金矿、宝箱……）
- ``MapConfigData``：点位 ID 前缀反查地图 ID / 名称

点位坐标与 ``Unit.position`` 同为客户端本地坐标，可直接用于瞬移。
实见矿点另存 ``runtime/reports/learned_mineral_points.json``，不改离线刷新点表。
"""
from __future__ import annotations

import json
import math
import struct
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

from common.paths import COLLECTION_CATALOG_FILES, local_root, resolve_report_config

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPORT_DIR = local_root(ROOT) / "runtime" / "reports"

_CACHE: dict[str, dict[str, Any]] = {}
LEARNED_MINERAL_POINTS_PATH = local_root(ROOT) / "runtime" / "reports" / "learned_mineral_points.json"
_MINERAL_POINTS: dict[str, list[dict[str, Any]]] = {}
_MINERAL_POINTS_LOCK = threading.Lock()


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


def _decode_msg(buf: bytes, pos: int, end: int) -> list[tuple[int, int, Any]]:
    out: list[tuple[int, int, Any]] = []
    while pos < end:
        tag, pos = _read_varint(buf, pos)
        field = tag >> 3
        wire = tag & 7
        if wire == 0:
            value, pos = _read_varint(buf, pos)
        elif wire == 1:
            value = buf[pos : pos + 8]
            pos += 8
        elif wire == 2:
            length, pos = _read_varint(buf, pos)
            value = buf[pos : pos + length]
            pos += length
        elif wire == 5:
            value = buf[pos : pos + 4]
            pos += 4
        else:
            raise ValueError(f"bad wire type {wire}")
        out.append((field, wire, value))
    return out


def _entries(blob: bytes) -> list[bytes]:
    """配置表顶层是 repeated field 1（每条记录一个长度前缀子消息）。"""
    out: list[bytes] = []
    pos = 0
    while pos < len(blob):
        tag, pos = _read_varint(blob, pos)
        if tag >> 3 != 1 or (tag & 7) != 2:
            break
        length, pos = _read_varint(blob, pos)
        out.append(blob[pos : pos + length])
        pos += length
    return out


def _f32(raw: bytes) -> float:
    return struct.unpack("<f", raw)[0] if len(raw) == 4 else 0.0


def _text(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except (UnicodeDecodeError, AttributeError):
        return ""


def _load_maps(path: Path) -> dict[int, dict[str, str]]:
    maps: dict[int, dict[str, str]] = {}
    for entry in _entries(path.read_bytes()):
        record: dict[str, Any] = {}
        for field, wire, value in _decode_msg(entry, 0, len(entry)):
            if field == 1 and wire == 0:
                record["id"] = value
            elif field == 2 and wire == 2:
                record.setdefault("name", _text(value))
            elif field == 4 and wire == 2:
                record.setdefault("resource", _text(value))
        if isinstance(record.get("id"), int):
            maps[record["id"]] = {
                "name": str(record.get("name") or ""),
                "resource": str(record.get("resource") or ""),
            }
    return maps


def _load_unit_configs(path: Path) -> dict[int, dict[str, Any]]:
    configs: dict[int, dict[str, Any]] = {}
    for entry in _entries(path.read_bytes()):
        record: dict[str, Any] = {"id": None}
        for field, wire, value in _decode_msg(entry, 0, len(entry)):
            if field == 1 and wire == 0 and record["id"] is None:
                record["id"] = value
            elif field == 2 and wire == 0:
                record.setdefault("type", value)
            elif field == 16 and wire == 2:
                record.setdefault("editor", _text(value))
            elif field == 18 and wire == 2:
                record.setdefault("name", _text(value))
        if isinstance(record["id"], int):
            configs[record["id"]] = record
    return configs


def _resolve_map(point_id: int, maps: dict[int, dict[str, str]]) -> int | None:
    for digits in (4, 3, 5):
        candidate = point_id // (10 ** digits)
        if candidate in maps:
            return candidate
    return None


def _area_label(map_id: int | None, map_name: str, editor: str) -> str:
    if map_id is not None and map_name:
        return f"{map_id} {map_name}"
    parts = [part for part in editor.split("-") if part]
    if not parts:
        return "未分类"
    if parts[0] == "黄图" and len(parts) > 1 and not parts[1].startswith("("):
        return parts[1].split("(")[0]
    return parts[0].split("(")[0]


def _point_name(config: dict[str, Any], cfg_id: int) -> str:
    name = str(config.get("name") or "").strip()
    if name:
        return name
    editor = str(config.get("editor") or "").strip()
    for keyword in ("宝箱", "战鼓"):
        if keyword in editor:
            return keyword
    return editor or f"采集物 {cfg_id}"


def _point_kind(name: str, editor: str) -> str:
    if "矿" in name or "矿" in editor:
        return "矿点"
    if "宝箱" in name or "宝箱" in editor:
        return "宝箱"
    return "采集物"


@lru_cache(maxsize=1)
def _mineral_config_names() -> dict[int, str]:
    """离线配置补充矿种名称；现场名称仍可识别新增矿种。"""
    try:
        root = resolve_report_config(DEFAULT_REPORT_DIR, ("UnitConfigData.bytes",))
        configs = _load_unit_configs(root / "UnitConfigData.bytes")
    except (OSError, ValueError, IndexError):
        return {}
    return {cfg_id: _point_name(config, cfg_id)
            for cfg_id, config in configs.items()
            if config.get("type") == 6
            and _point_kind(_point_name(config, cfg_id), str(config.get("editor") or "")) == "矿点"}


def _mineral_point(map_id: Any, config_id: Any, name: Any,
                   position: Any) -> dict[str, Any] | None:
    try:
        map_id, config_id = int(map_id), int(config_id)
        if (map_id <= 0 or config_id <= 0 or not isinstance(position, (list, tuple))
                or len(position) != 3):
            return None
        point = [float(value) for value in position]
        if not all(math.isfinite(value) and abs(value) <= 1_000_000 for value in point):
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    return {"map_id": map_id, "config_id": config_id, "name": str(name or ""),
            "kind": "矿点", "position": point}


def _read_mineral_points() -> list[dict[str, Any]]:
    key = str(LEARNED_MINERAL_POINTS_PATH.resolve())
    if key not in _MINERAL_POINTS:
        try:
            data = json.loads(LEARNED_MINERAL_POINTS_PATH.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {"rows": []}
        # 损坏/不可读的文件交给调用方处理，不用空数据覆盖已采点位。
        rows = data["rows"]
        if not isinstance(rows, list):
            raise ValueError("矿点记录 rows 必须为列表")
        valid = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            point = _mineral_point(row.get("map_id"), row.get("config_id"),
                                   row.get("name"), row.get("position"))
            if point is not None:
                valid.append({**row, **point})
        _MINERAL_POINTS[key] = valid
    return _MINERAL_POINTS[key]


def load_learned_mineral_points(map_id: int | None = None) -> list[dict[str, Any]]:
    """读取实际见过的矿点，供后续挖矿规划使用；与离线刷新点表分开保存。"""
    with _MINERAL_POINTS_LOCK:
        return [{**row, "position": list(row["position"])} for row in _read_mineral_points()
                if map_id is None or row["map_id"] == map_id]


def remember_mineral_positions(map_id: int, entities: Iterable[dict[str, Any]]) -> int:
    """记录场景中未死亡、未销毁的矿点，同图同矿种 1m 内去重。

    复用现场快照，不读取游戏、不触发交互；重复见到同一点不写盘、不移动点位。
    IsActive 不能作为刷新点的过滤条件：已加载矿物也可能为 False；
    此处保存位置供后续规划使用，不表示该矿当前可采集。
    """
    candidates = []
    for fields in entities:
        if (fields.get("config_type") != 6 or fields.get("is_dead")
                or fields.get("is_disposed")):
            continue
        try:
            config_id = int(fields.get("config_id") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        name = next((str(fields.get(key) or "").strip()
                     for key in ("name", "unit_name", "config_name")
                     if "矿" in str(fields.get(key) or "")), "")
        if not name:
            name = _mineral_config_names().get(config_id, "")
        if not name:
            continue
        point = _mineral_point(map_id, config_id, name, fields.get("position"))
        if point is not None:
            candidates.append(point)
    if not candidates:
        return 0
    with _MINERAL_POINTS_LOCK:
        rows = list(_read_mineral_points())
        by_kind: dict[tuple[int, int], list[dict[str, Any]]] = {}
        for row in rows:
            by_kind.setdefault((row["map_id"], row["config_id"]), []).append(row)
        added = 0
        for point in candidates:
            same_kind = by_kind.setdefault((point["map_id"], point["config_id"]), [])
            if any(math.dist(row["position"], point["position"]) <= 1.0 for row in same_kind):
                continue
            row = {**point, "discovered_at": int(time.time()), "source": "scene_observation"}
            rows.append(row)
            same_kind.append(row)
            added += 1
        if not added:
            return 0
        path = LEARNED_MINERAL_POINTS_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps({"version": 1, "rows": rows}, ensure_ascii=False,
                                      indent=2), encoding="utf-8")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
        # 写入成功后才提交缓存，磁盘失败时下次还能重试。
        _MINERAL_POINTS[str(path.resolve())] = rows
        return added


def load_collection_points(config_dir: Path | None = None) -> dict[str, Any]:
    """读取并缓存全部采集物/资源点。

    @author by zb
    """
    data_dir = (Path(config_dir) if config_dir is not None
                else resolve_report_config(DEFAULT_REPORT_DIR, COLLECTION_CATALOG_FILES))
    key = str(data_dir.resolve())
    cached = _CACHE.get(key)
    if cached is not None:
        return cached

    point_path = data_dir / "CollectionPointConfigData.bytes"
    unit_path = data_dir / "UnitConfigData.bytes"
    map_path = data_dir / "MapConfigData.bytes"
    missing = [path.name for path in (point_path, unit_path, map_path) if not path.is_file()]
    if missing:
        raise FileNotFoundError(f"缺少配置表：{', '.join(missing)}（目录 {data_dir}）")

    maps = _load_maps(map_path)
    configs = _load_unit_configs(unit_path)

    points: list[dict[str, Any]] = []
    for entry in _entries(point_path.read_bytes()):
        point: dict[str, Any] = {"id": 0, "cfg": 0, "position": []}
        for field, wire, value in _decode_msg(entry, 0, len(entry)):
            if field == 1 and wire == 0:
                point["id"] = value
            elif field == 2 and wire == 5:
                point["position"].append(round(_f32(value), 2))
            elif field == 3 and wire == 0:
                point["cfg"] = value
        if len(point["position"]) != 3 or not point["id"]:
            continue
        config = configs.get(int(point["cfg"]), {})
        name = _point_name(config, int(point["cfg"]))
        editor = str(config.get("editor") or "")
        map_id = _resolve_map(int(point["id"]), maps)
        map_name = maps.get(map_id, {}).get("name", "") if map_id is not None else ""
        points.append(
            {
                "id": int(point["id"]),
                "cfg": int(point["cfg"]),
                "name": name,
                "editor": editor,
                "kind": _point_kind(name, editor),
                "map_id": map_id,
                "map_name": map_name,
                "area": _area_label(map_id, map_name, editor),
                "position": point["position"],
            }
        )

    points.sort(key=lambda item: (str(item["area"]), str(item["kind"]), str(item["name"]), item["id"]))
    areas = sorted({str(point["area"]) for point in points})
    counts: dict[str, int] = {}
    for point in points:
        counts[str(point["kind"])] = counts.get(str(point["kind"]), 0) + 1
    result = {
        "source": str(data_dir),
        "count": len(points),
        "counts": counts,
        "areas": areas,
        "points": points,
    }
    _CACHE[key] = result
    return result
