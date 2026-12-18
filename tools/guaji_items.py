# -*- coding: utf-8 -*-
"""挂机道具（心镜系列）共享内核：离线目录、背包读取、召唤怪识别。

数据来源与已核对字段（2026-10-30 配置表 + 2026-11-16 实机）：

- ``ItemConfigData``：f1=道具配置 ID，f5=名称，f6=描述，f12=类型，
  f13=使用类型（31=召唤挂机怪，32=反挂机侦测魔偶）。
  心镜描述里带有「持续X小时」，即该道具召唤怪的存活时长。
- ``UnitConfigData``：f16=EditorName（含「召唤挂机怪」），f20=单位名称。
  道具名去掉「心镜•」前缀就是召唤怪名称，两者按名称对应。
- 实机：``Scene`` → ``Sining.ContainerComponent``(+88 Containers)
  → ``Sining.ItemContainer``(+96 Items) → ``Sining.Item``
  的 ``ConfigId``(+84) / ``Count``(+88)。
- 实机：挂机怪单位带 Buff ``2172335``（挂机Buff「剩余{time}。」），
  ``UBuffData.ExpireTime``(+136) 就是剩余时间。

dev 面板与正式面板都从这里取实现，禁止各自维护一套扫描逻辑。

@author by zb
"""
from __future__ import annotations

import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from common.paths import local_root, resolve_report_config

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPORT_DIR = local_root(ROOT) / "runtime" / "reports"
ITEM_CONFIG_FILE = "ItemConfigData.bytes"
GUAJI_ITEM_PREFIX = "心镜"
GUAJI_ITEM_USE_TYPE = 31
GUAJI_UNIT_EDITOR_KEYWORD = "召唤挂机怪"
GUAJI_UNIT_EDITOR_EXCLUDE = "防外挂"
BAG_CONTAINER_TYPE = 1
# Sining.Item.<IsBind>k__BackingField（反射确认的偏移，字节 0/1）。
ITEM_BIND_OFFSET = 156
_DURATION_RE = re.compile(r"持续.{0,60}?(\d+(?:\.\d+)?)\s*小时")
_CATALOG_CACHE: dict[str, dict[str, Any]] = {}


@dataclass(frozen=True)
class GuajiItem:
    """一件可召唤挂机怪的道具。"""

    config_id: int
    name: str
    monster_name: str
    duration_minutes: float
    unit_config_ids: tuple[int, ...]

    @property
    def duration_note(self) -> str:
        hours = self.duration_minutes / 60.0
        return f"{hours:g}小时"


def _resolve_config_dir(
    config_dir: Path | str | None = None, *, required: tuple[str, ...] = (ITEM_CONFIG_FILE,)
) -> Path:
    if config_dir is not None:
        path = Path(config_dir)
        if not path.is_dir():
            raise FileNotFoundError(f"配置目录不存在：{path}")
        return path
    return resolve_report_config(DEFAULT_REPORT_DIR, required)


def resolve_item_config(config_dir: Path | str | None = None) -> Path:
    """Read the standalone item table, with a game-cache fallback in source runs."""
    try:
        return _resolve_config_dir(config_dir) / ITEM_CONFIG_FILE
    except FileNotFoundError as exc:
        if config_dir is not None or getattr(sys, "frozen", False):
            raise
        from tools.npc_dialog_config import cached_game_config

        cached = cached_game_config(ITEM_CONFIG_FILE)
        if cached is not None:
            return cached
        raise FileNotFoundError(
            f"{exc}；游戏本地缓存也未找到道具表，请先启动游戏，让客户端完成资源更新。"
        ) from exc


def _decode_records(path: Path) -> Iterable[dict[str, Any]]:
    from tools.collection_points import _decode_msg, _entries, _text

    for entry in _entries(path.read_bytes()):
        ints: dict[int, int] = {}
        strs: dict[int, str] = {}
        for field, wire, value in _decode_msg(entry, 0, len(entry)):
            if wire == 0:
                ints.setdefault(field, value)
            elif wire == 2:
                strs.setdefault(field, _text(value))
        yield {"ints": ints, "strs": strs}


def _parse_duration_minutes(description: str) -> float:
    match = _DURATION_RE.search(str(description or ""))
    if not match:
        return 0.0
    try:
        return max(0.0, float(match.group(1)) * 60.0)
    except ValueError:
        return 0.0


def guaji_unit_config_ids(config_dir: Path | str | None = None) -> set[int]:
    """EditorName 含「召唤挂机怪」的单位配置 ID（排除反外挂魔偶）。"""
    directory = _resolve_config_dir(config_dir, required=("UnitConfigData.bytes",))
    path = directory / "UnitConfigData.bytes"
    ids: set[int] = set()
    if not path.is_file():
        return ids
    for record in _decode_records(path):
        config_id = record["ints"].get(1)
        editor = record["strs"].get(16) or ""
        if not config_id or GUAJI_UNIT_EDITOR_KEYWORD not in editor:
            continue
        if GUAJI_UNIT_EDITOR_EXCLUDE in editor:
            continue
        ids.add(int(config_id))
    return ids


def build_catalog(config_dir: Path | str | None = None) -> dict[str, Any]:
    """读取并缓存心镜目录：道具 → 召唤怪单位配置。"""
    try:
        directory = _resolve_config_dir(config_dir, required=(ITEM_CONFIG_FILE, "UnitConfigData.bytes"))
    except FileNotFoundError:
        item_path = resolve_item_config(config_dir)
        directory = item_path.parent
    else:
        item_path = directory / ITEM_CONFIG_FILE
    key = str(item_path.resolve())
    cached = _CATALOG_CACHE.get(key)
    if cached is not None:
        return cached

    units_by_name: dict[str, list[int]] = {}
    unit_path = directory / "UnitConfigData.bytes"
    if unit_path.is_file():
        for record in _decode_records(unit_path):
            config_id = record["ints"].get(1)
            editor = record["strs"].get(16) or ""
            name = record["strs"].get(20) or ""
            if not config_id or not name:
                continue
            if GUAJI_UNIT_EDITOR_KEYWORD not in editor:
                continue
            if GUAJI_UNIT_EDITOR_EXCLUDE in editor:
                continue
            units_by_name.setdefault(name, []).append(int(config_id))

    items: dict[int, GuajiItem] = {}
    for record in _decode_records(item_path):
        config_id = record["ints"].get(1)
        name = record["strs"].get(5) or ""
        description = record["strs"].get(6) or ""
        if not config_id or not name.startswith(GUAJI_ITEM_PREFIX):
            continue
        if record["ints"].get(13) != GUAJI_ITEM_USE_TYPE:
            continue
        monster_name = name.split("•")[-1].split("·")[-1].strip()
        items[int(config_id)] = GuajiItem(
            config_id=int(config_id),
            name=name,
            monster_name=monster_name,
            duration_minutes=_parse_duration_minutes(description),
            unit_config_ids=tuple(sorted(units_by_name.get(monster_name, ()))),
        )

    catalog = {
        "items": items,
        "unit_ids": set(guaji_unit_config_ids(directory)),
    }
    _CATALOG_CACHE[key] = catalog
    return catalog


def guaji_items(config_dir: Path | str | None = None) -> list[GuajiItem]:
    """全部心镜道具，按时长降序（优先用最长的）。"""
    items = list(build_catalog(config_dir)["items"].values())
    items.sort(key=lambda item: (-item.duration_minutes, item.config_id))
    return items


def is_guaji_container(config_id: int) -> bool:
    """是否心镜类道具配置 ID。"""
    try:
        return int(config_id) in build_catalog()["items"]
    except FileNotFoundError:
        return False


def is_guaji_unit_config(config_id: int) -> bool:
    """是否挂机怪（召唤怪）的单位配置 ID。"""
    try:
        return int(config_id or 0) in build_catalog()["unit_ids"]
    except FileNotFoundError:
        return False


def pick_item(
    counts: dict[int, int],
    *,
    keep_count: int = 0,
    config_dir: Path | str | None = None,
) -> GuajiItem | None:
    """按「时长最长优先」挑一件可用的心镜，并保留 ``keep_count`` 张。"""
    keep = max(0, int(keep_count or 0))
    for item in guaji_items(config_dir):
        if int(counts.get(item.config_id, 0)) > keep:
            return item
    return None


# ── 实机读取 ────────────────────────────────────────────────────────────

def _read_int(pm: Any, address: int, size: int, signed: bool = True) -> int | None:
    from tools.mail_object_reader import _read

    raw = _read(pm, address, size)
    if raw is None or len(raw) != size:
        return None
    return int.from_bytes(raw, "little", signed=signed)


def bag_item_counts(pm: Any, scene: int) -> dict[int, int]:
    """读取背包（容器 type=1）里各道具配置的剩余数量。"""
    if not scene:
        return {}
    from tools.mail_object_reader import _read_i32, _read_ptr
    from tools.task_live_reader import (
        _array_length,
        _dictionary_entries,
        find_scene_component,
    )

    component = find_scene_component(pm, scene, "Sining.ContainerComponent")
    if not component:
        return {}
    counts: dict[int, int] = {}
    for container_type, container in _dictionary_entries(
        pm, _read_ptr(pm, component + 88)
    ):
        if container_type != BAG_CONTAINER_TYPE:
            continue
        items_pointer = _read_ptr(pm, container + 96)
        if not items_pointer:
            continue
        size = _read_i32(pm, items_pointer + 0x18)
        array = _read_ptr(pm, items_pointer + 0x10)
        length = _array_length(pm, array)
        if not array or size is None or not 0 <= size <= length <= 600:
            continue
        for index in range(size):
            item = _read_ptr(pm, array + 0x20 + index * 8)
            if item < 0x10000:
                continue
            config_id = _read_i32(pm, item + 84)
            count = _read_i32(pm, item + 88)
            if not config_id or not count:
                continue
            counts[int(config_id)] = counts.get(int(config_id), 0) + int(count)
    return counts


def bag_items_strict(pm: Any, scene: int) -> list[dict[str, Any]]:
    """读取完整背包的每一格：``item_id/config_id/count/is_bind``；失败时抛错。

    ``Sining.Item.<IsBind>k__BackingField`` 在偏移 156（反射确认过），
    绑定和非绑定会分成两条记录。放入交易需要格子自己的 ``item_id``。
    """
    import struct
    from tools.mail_object_reader import _read, _read_i32, _read_i64, _read_ptr
    from tools.task_live_reader import find_scene_component

    component = find_scene_component(pm, scene, "Sining.ContainerComponent") if scene else 0
    dictionary = _read_ptr(pm, component + 88) if component else 0
    entries = _read_ptr(pm, dictionary + 0x18) if dictionary else 0
    count = _read_i32(pm, dictionary + 0x20) if dictionary else None
    length = _read_i64(pm, entries + 0x18) if entries else None
    if length is None or count is None or not 0 <= count <= length <= 4096:
        raise RuntimeError("背包容器不可读取")
    raw = _read(pm, entries + 0x20, count * 24) if count else b""
    if raw is None or len(raw) != count * 24:
        raise RuntimeError("背包容器读取不完整")
    containers = []
    for index in range(count):
        offset = index * 24
        if struct.unpack_from("<i", raw, offset)[0] < 0:
            continue
        key, value = struct.unpack_from("<qQ", raw, offset + 8)
        if key == BAG_CONTAINER_TYPE:
            containers.append(value)
    if len(containers) != 1 or containers[0] < 0x10000:
        raise RuntimeError("背包容器未就绪")
    listing = _read_ptr(pm, containers[0] + 96)
    size = _read_i32(pm, listing + 0x18) if listing else None
    array = _read_ptr(pm, listing + 0x10) if listing else 0
    length = _read_i64(pm, array + 0x18) if array else None
    if size is None or length is None or not 0 <= size <= length <= 600:
        raise RuntimeError("背包列表不可读取")
    raw = _read(pm, array + 0x20, size * 8) if size else b""
    if raw is None or len(raw) != size * 8:
        raise RuntimeError("背包列表读取不完整")
    rows: list[dict[str, Any]] = []
    for index in range(size):
        item = struct.unpack_from("<Q", raw, index * 8)[0]
        if not item:
            continue
        if item < 0x10000:
            raise RuntimeError("背包物品地址无效")
        item_id = _read_i64(pm, item + 16)
        config_id, amount = _read_i32(pm, item + 84), _read_i32(pm, item + 88)
        if item_id is None or config_id is None or amount is None or config_id <= 0 or amount < 0:
            raise RuntimeError("背包物品读取不完整")
        bind_flag = _read(pm, item + ITEM_BIND_OFFSET, 1)
        if bind_flag is None or bind_flag not in (b"\x00", b"\x01"):
            raise RuntimeError("背包物品绑定状态不可读取")
        rows.append({"item_id": int(item_id), "config_id": int(config_id),
                     "count": int(amount), "is_bind": bind_flag == b"\x01"})
    return rows


def bag_item_entries_strict(pm: Any, scene: int) -> list[tuple[int, int, bool]]:
    """读取完整背包，返回 ``(配置 ID, 数量, 是否绑定)``；失败时抛错。"""
    return [(row["config_id"], row["count"], row["is_bind"])
            for row in bag_items_strict(pm, scene)]


def bag_item_counts_strict(pm: Any, scene: int) -> dict[int, int]:
    """读取完整背包；结构或内存读取失败时抛错，不把失败当空背包。"""
    counts: dict[int, int] = {}
    for config_id, amount, _is_bind in bag_item_entries_strict(pm, scene):
        counts[config_id] = counts.get(config_id, 0) + amount
    return counts


def bag_item_counts_by_bind(pm: Any, scene: int) -> dict[str, dict[int, int]]:
    """按绑定状态统计背包：``{"bound": {配置 ID: 数量}, "unbound": {...}}``。"""
    result: dict[str, dict[int, int]] = {"bound": {}, "unbound": {}}
    for config_id, amount, is_bind in bag_item_entries_strict(pm, scene):
        target = result["bound" if is_bind else "unbound"]
        target[config_id] = target.get(config_id, 0) + amount
    return result


def guaji_entities(entities: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """从场景单位快照里挑出存活的召唤挂机怪。"""
    from tools.live_combat import parsed_entities

    unit_ids = build_catalog()["unit_ids"]
    found: list[dict[str, Any]] = []
    parsed = (
        parsed_entities(entities)
        if isinstance(entities, (list, tuple))
        else [(row, _loads(row.get("fields"))) for row in entities or ()]
    )
    for _row, data in parsed:
        if not data:
            continue
        if int(data.get("config_id") or 0) not in unit_ids:
            continue
        if data.get("is_dead"):
            continue
        found.append(data)
    return found


def _loads(raw: Any) -> dict[str, Any]:
    import json

    if not raw:
        return {}
    value = json.loads(str(raw))
    return value if isinstance(value, dict) else {}


def filter_active(
    rows: Iterable[dict[str, Any]],
    *,
    own_ids: Iterable[int] = (),
    reuse_existing: bool = True,
) -> list[dict[str, Any]]:
    """对已解析的挂机怪行做"复用/只认自己"筛选。"""
    if reuse_existing:
        return list(rows)
    own = {int(value) for value in own_ids or ()}
    return [row for row in rows if int(row.get("unit_id") or 0) in own]


def select_active(
    entities: Iterable[dict[str, Any]],
    *,
    own_ids: Iterable[int] = (),
    reuse_existing: bool = True,
) -> list[dict[str, Any]]:
    """返回当前应视为"正在打的挂机怪"的列表。

    ``reuse_existing=True``：场上任意存活挂机怪都算（掉线回来还剩时间继续用）；
    否则只认 ``own_ids`` 里由本次自动放道具召唤出来的怪。
    """
    return filter_active(
        guaji_entities(entities), own_ids=own_ids, reuse_existing=reuse_existing
    )


def read_guaji_remain_seconds(pm: Any, unit_address: int) -> int | None:
    """读取挂机怪身上的挂机 Buff 剩余秒数（读不到返回 None）。

    不同召唤物的时长 Buff 配置 ID 不同（鹰喙龟=2172335、独角白犀=2172333），
    因此不写死配置 ID：取该怪身上剩余时间最长的那条 Buff，战斗标记类
    Buff 只有十几秒，不会被误判。
    """
    if not unit_address:
        return None
    from tools.mail_object_reader import _read_ptr
    from tools.task_live_reader import _dictionary_entries, il2cpp_class_name

    now_ms = int(time.time() * 1000)
    best: int | None = None
    for _key, component in _dictionary_entries(pm, _read_ptr(pm, unit_address + 64)):
        if il2cpp_class_name(pm, _read_ptr(pm, component)) != "Sining.UBuffDataComponent":
            continue
        for _buff_id, buff in _dictionary_entries(pm, _read_ptr(pm, component + 88)):
            expire = _read_int(pm, buff + 136, 8)
            if not expire:
                continue
            remain = max(0, int(expire / 1000 - now_ms / 1000))
            if best is None or remain > best:
                best = remain
    return best


def format_seconds(seconds: int | None) -> str:
    if seconds is None:
        return "未知"
    seconds = max(0, int(seconds))
    return f"{seconds // 3600}时{seconds % 3600 // 60}分{seconds % 60}秒"
