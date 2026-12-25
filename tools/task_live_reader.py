# -*- coding: utf-8 -*-
"""Read verified task-related runtime objects from the current IL2CPP scene.

This module deliberately does not infer task rows from UI text or raw string
hits.  A live object must pass its reflected class pointer, owning GameScene,
and container-layout checks before it is returned.
"""

from __future__ import annotations

import json
import math
import struct
import time
from dataclasses import dataclass
from typing import Any

from tools.mail_object_reader import (
    _array_length,
    _class_instances,
    _read,
    _read_i32,
    _read_i64,
    _read_managed_string,
    _read_ptr,
    read_utf16_string,
    remember_object,
)


@dataclass(frozen=True)
class RuntimeLayout:
    scene_class: int
    unit_class: int
    unit_component_class: int
    task_component_class: int
    unit_config_name: str = "Sining.UnitConfig"


@dataclass(frozen=True)
class LiveTaskRead:
    tasks: list[dict[str, Any]]
    entities: list[dict[str, Any]]
    scene_address: int
    unit_component_address: int
    task_component_address: int
    note: str
    observation_complete: bool = False
    observed_at: float = 0.0
    observer_address: int = 0


@dataclass(frozen=True)
class _TypedUnitIndex:
    """Best-effort snapshot of ``UnitComponent.UnitsTypesDict``.

    The map's ``Units`` dictionary is the source of object addresses, while
    this index stores the same live IDs grouped by ``UnitType``.  It is kept
    separately so a missing master-dictionary entry cannot silently turn into
    a complete, empty scene snapshot.
    """

    dictionary: int
    entries: tuple[tuple[int, int], ...]
    lists: tuple[tuple[int, int, int], ...]
    ids: frozenset[int]
    error: str = ""


def _as_address(value: object) -> int:
    try:
        return int(str(value), 0)
    except (TypeError, ValueError):
        return 0


def layout_from_reflection(raw: str) -> RuntimeLayout:
    """Extract only the class pointers required for the validated object chain."""
    data = json.loads(raw)
    rows = data.get("classes") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError("任务反射缺少 classes 数组")
    values: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("class") or "")
        address = _as_address(row.get("class_address"))
        if name and address >= 0x10000 and name not in values:
            values[name] = address
    required = ("Scene", "Unit", "UnitComponent", "TaskComponent")
    missing = [name for name in required if name not in values]
    if missing:
        raise ValueError(f"任务反射缺少运行时类：{', '.join(missing)}")
    return RuntimeLayout(
        scene_class=values["Scene"],
        unit_class=values["Unit"],
        unit_component_class=values["UnitComponent"],
        task_component_class=values["TaskComponent"],
    )


def _class_string(pm: Any, class_address: int, offset: int) -> str:
    pointer = _read_ptr(pm, class_address + offset)
    raw = _read(pm, pointer, 192)
    if not raw:
        return ""
    return raw.split(b"\0", 1)[0].decode("utf-8", errors="replace")


def il2cpp_class_name(pm: Any, class_address: int) -> str:
    """Read stable name/namespace members from an IL2CPP class descriptor."""
    if class_address < 0x10000:
        return ""
    namespace = _class_string(pm, class_address, 0x18)
    name = _class_string(pm, class_address, 0x10)
    return f"{namespace}.{name}" if namespace and name else name


def _valid_game_scene(pm: Any, address: int, layout: RuntimeLayout) -> bool:
    if _read_ptr(pm, address) != layout.scene_class:
        return False
    if _read_managed_string(pm, _read_ptr(pm, address + 80)) != "GameScene":
        return False
    hero = _read_ptr(pm, address + 104)
    return _read_ptr(pm, hero) == layout.unit_class


# The GameScene address only changes on a map switch.  Resolving it is a
# process-wide class scan (seconds), so cache the last validated scene per
# process and cheaply re-validate it on every call instead.
_GAME_SCENE_CACHE: dict[int, int] = {}


def _find_game_scene(pm: Any, layout: RuntimeLayout) -> int:
    process_id = int(getattr(pm, "process_id", 0) or 0)
    cached = _GAME_SCENE_CACHE.get(process_id, 0)
    if cached and _valid_game_scene(pm, cached, layout):
        return cached
    found = 0
    # 先扫已验证对象所在的热区（几十 MiB），落空后再走分片兜底，
    # 避免每次切图都触发一次全进程扫描。
    for hot_only in (True, False):
        for address in _class_instances(pm, layout.scene_class, hot_only=hot_only):
            if _valid_game_scene(pm, address, layout):
                found = address
                break
        if found:
            break
    if found:
        _GAME_SCENE_CACHE[process_id] = found
        remember_object(pm, found)
    return found


def _find_scene_component(pm: Any, scene: int, class_address: int) -> int:
    """Find an exact component instance owned by this GameScene.

    ``Entity.Children`` is not comprehensive in the live client: several
    core components are registered after the collection is populated.  A
    class-pointer lookup is therefore required, followed by owner checks.
    """
    for hot_only in (True, False):
        for address in _class_instances(pm, class_address, hot_only=hot_only):
            if (
                _read_ptr(pm, address) == class_address
                and _read_ptr(pm, address + 40) == scene
                and _read_ptr(pm, address + 56) == scene
            ):
                remember_object(pm, address)
                return address
    return 0


def _valid_scene_component(pm: Any, scene: int, address: int, class_address: int) -> bool:
    return bool(
        address
        and _read_ptr(pm, address) == class_address
        and _read_ptr(pm, address + 40) == scene
        and _read_ptr(pm, address + 56) == scene
    )


def _read_vec3(pm: Any, address: int) -> tuple[float, float, float] | None:
    raw = _read(pm, address, 12)
    if raw is None:
        return None
    value = struct.unpack("<3f", raw)
    if not all(math.isfinite(item) and abs(item) <= 1_000_000 for item in value):
        return None
    return tuple(round(item, 3) for item in value)


def _dictionary_entries(pm: Any, dictionary: int) -> list[tuple[int, int]]:
    """Read the verified IL2CPP Dictionary<Int64, object> entries layout."""
    entries = _read_ptr(pm, dictionary + 0x18)
    count = _read_i32(pm, dictionary + 0x20)
    length = _array_length(pm, entries)
    if not entries or count is None or not 0 <= count <= length <= 4096:
        return []
    if not count:
        return []
    raw = _read(pm, entries + 0x20, count * 24)
    if raw is None or len(raw) != count * 24:
        return []
    result: list[tuple[int, int]] = []
    for index in range(count):
        entry = index * 24
        # Deleted Dictionary entries retain old key/value bytes but mark their
        # hash code negative.  Reading those slots produces duplicate units.
        hash_code = struct.unpack_from("<i", raw, entry)[0]
        if hash_code < 0:
            continue
        key, value = struct.unpack_from("<qQ", raw, entry + 8)
        if not value:
            continue
        result.append((key, value))
    return result


def _read_typed_unit_index(pm: Any, component: int) -> _TypedUnitIndex:
    """Read and validate the current ``UnitsTypesDict`` lists.

    ``UnitComponent.UnitsTypesDict`` is a ``OneToManyList<UnitType, Int64>``.
    Its list values are IDs, not object pointers; treating them as Unit
    references was the source of the previous missing NPC/monster rows.
    """
    typed = _read_ptr(pm, component + 88)
    if not typed:
        return _TypedUnitIndex(0, (), (), frozenset(), "单位类型索引不可读取")
    entries = tuple(_dictionary_entries(pm, typed))
    if not entries:
        return _TypedUnitIndex(typed, entries, (), frozenset(), "单位类型索引为空")
    lists: list[tuple[int, int, int]] = []
    ids: set[int] = set()
    error = ""
    for _unit_type, listing in entries:
        items = _read_ptr(pm, listing + 0x10)
        count = _read_i32(pm, listing + 0x18)
        length = _array_length(pm, items)
        if not items or count is None or not 0 <= count <= length <= 4096:
            error = "单位类型列表读取不完整"
            continue
        lists.append((listing, items, count))
        if not count:
            continue
        raw = _read(pm, items + 0x20, count * 8)
        if raw is None or len(raw) != count * 8:
            error = "单位类型列表内容读取不完整"
            continue
        for offset in range(0, len(raw), 8):
            unit_id = struct.unpack_from("<q", raw, offset)[0]
            if unit_id <= 0:
                error = "单位类型列表包含无效编号"
                continue
            ids.add(unit_id)
    # A list can be rebuilt while these small remote reads are in progress.
    # Do not publish a mixed type index as negative search evidence.
    if _read_ptr(pm, component + 88) != typed or tuple(_dictionary_entries(pm, typed)) != entries:
        error = "单位类型索引读取时变化"
    return _TypedUnitIndex(typed, entries, tuple(lists), frozenset(ids), error)


def _typed_unit_ids(pm: Any, component: int) -> list[int]:
    """Return current typed-index unit IDs for diagnostic callers."""
    index = _read_typed_unit_index(pm, component)
    if index.error:
        return []
    return sorted(index.ids)


def _read_live_units(pm: Any, component: int, layout: RuntimeLayout, *,
                     excluded: set[int] | None = None) -> list[dict[str, Any]]:
    units = _read_ptr(pm, component + 80)
    rows: dict[int, dict[str, Any]] = {}
    unit_entries = _dictionary_entries(pm, units)
    unit_by_id = dict(unit_entries)
    # Typed IDs previously only appended entries already present in this
    # dictionary. Deduplicate object addresses before doing any remote reads.
    visited: set[int] = set()
    configs: dict[int, tuple[str, int, int, int | None]] = {}
    classes: dict[int, str] = {}
    names: dict[int, str] = {}

    def name_at(pointer: int) -> str:
        if pointer not in names:
            names[pointer] = read_utf16_string(pm, pointer)
        return names[pointer]

    for _dictionary_id, address in unit_entries:
        if address in visited:
            continue
        visited.add(address)
        # One bounded read replaces separate syscalls for class, flags,
        # coordinates, name, ID and config. Nothing is cached between scans.
        unit = _read(pm, address, 200)
        if unit is None or len(unit) != 200 or struct.unpack_from("<Q", unit)[0] != layout.unit_class:
            continue
        # A pooled Unit can remain under old dictionary keys after reuse.  Its
        # Entity.Id is the current server identity; only publish it when that
        # key still resolves to this object in the same snapshot.
        unit_id = struct.unpack_from("<q", unit, 16)[0]
        if unit[32] == 1 or (unit_id > 0 and unit_by_id.get(unit_id) != address):
            # UnitComponent can retain disposed instances and obsolete pooled
            # identities. They were read successfully and cannot be live targets;
            # do not confuse their deliberate exclusion with a partial read.
            if excluded is not None:
                excluded.add(address)
            continue
        if unit_id <= 0:
            continue
        position = struct.unpack_from("<3f", unit, 160)
        if not all(math.isfinite(v) and abs(v) <= 1_000_000 for v in position):
            continue
        position = tuple(round(v, 3) for v in position)
        config = struct.unpack_from("<Q", unit, 192)[0]
        if config not in configs:
            data = _read(pm, config, 160)
            if data is None or len(data) != 160:
                continue
            cls = struct.unpack_from("<Q", data)[0]
            if cls not in classes:
                classes[cls] = il2cpp_class_name(pm, cls)
            if classes[cls] != layout.unit_config_name:
                continue
            from tools.live_combat import read_config_monster_type
            config_type = struct.unpack_from("<i", data, 20)[0]
            configs[config] = (name_at(struct.unpack_from("<Q", data, 136)[0]),
                               config_type,
                               struct.unpack_from("<i", data, 152)[0],
                               read_config_monster_type(pm, config) if config_type == 3 else None)
        config_name, config_type, action_id, monster_type = configs[config]
        name = name_at(struct.unpack_from("<Q", unit, 112)[0])
        unit_type = struct.unpack_from("<i", unit, 80)[0]
        config_id = struct.unpack_from("<i", unit, 188)[0]
        is_dead, is_active, is_disposed = unit[127] == 1, unit[104] == 1, unit[32] == 1
        if unit_type == 1000:
            kind = "角色"
        elif config_type == 1:
            kind = "玩家"
        elif config_type == 2:
            kind = "NPC"
        elif config_type == 3:
            kind = "怪物"
        elif config_type == 6:
            kind = "采集物"
        else:
            kind = f"单位类型 {config_type}"
        # Multiple keys can reference this object; publish its current ID once.
        rows.setdefault(
            address,
            {
                "id": str(unit_id),
                "name": name or config_name or "(未命名单位)",
                "state": f"{kind} | Unit={unit_type}, Config={config_type}, Action={action_id}",
                "address": f"0x{address:X}",
                "fields": json.dumps(
                    {
                        "unit_id": unit_id,
                        "config_id": config_id,
                        "unit_type": unit_type,
                        "config_type": config_type,
                        "monster_type": monster_type,
                        "kind": kind,
                        "unit_action_id": action_id,
                        "position": position,
                        "unit_name": name,
                        "config_name": config_name,
                        "is_dead": is_dead,
                        "is_active": is_active,
                        "is_disposed": is_disposed,
                        "unit_address": f"0x{address:X}",
                        "config_address": f"0x{config:X}",
                    },
                    ensure_ascii=False,
                ),
            },
        )
    return sorted(rows.values(), key=lambda item: (item["name"], int(item["id"])))


def find_scene_component(pm: Any, scene: int, class_name: str) -> int:
    """从 ``Scene.SceneEntitiesDict`` 直接取场景组件（快于全堆类扫描）。

    ``Scene+96`` 是 ``OneToManyList<SceneType, Entity>``，地图主场景的
    UnitComponent/TaskComponent/SelectTargetComponent 都注册在这里。

    @author by zb
    """
    registry = _read_ptr(pm, scene + 96)
    if not registry:
        return 0
    for _key, listing in _dictionary_entries(pm, registry):
        items = _read_ptr(pm, listing + 0x10)
        count = _read_i32(pm, listing + 0x18)
        length = _array_length(pm, items)
        if not items or count is None or not 0 <= count <= length <= 4096:
            continue
        for index in range(count):
            raw = _read(pm, items + 0x20 + index * 8, 8)
            if not raw or len(raw) != 8:
                continue
            address = struct.unpack("<q", raw)[0]
            if address < 0x10000:
                continue
            if il2cpp_class_name(pm, _read_ptr(pm, address)) == class_name:
                return address
    return 0


def read_live_task_state(pm: Any, reflection_raw: str | RuntimeLayout) -> LiveTaskRead:
    """Read real map units and task-component evidence from the active scene.

    The present ``TaskComponent`` has no direct state fields.  Returning an
    empty task list is intentional until a server-backed task container is
    verified; the result still records its validated address for follow-up
    protocol correlation.
    """
    layout = reflection_raw if isinstance(reflection_raw, RuntimeLayout) else layout_from_reflection(reflection_raw)
    scene = _find_game_scene(pm, layout)
    if not scene:
        return LiveTaskRead([], [], 0, 0, 0, "未发现已初始化的 GameScene")
    unit_component = find_scene_component(pm, scene, "Sining.UnitComponent")
    if not unit_component:
        unit_component = _find_scene_component(pm, scene, layout.unit_component_class)
    task_component = find_scene_component(pm, scene, "Sining.TaskComponent")
    if not task_component:
        task_component = _find_scene_component(pm, scene, layout.task_component_class)
    entities = _read_live_units(pm, unit_component, layout) if unit_component else []
    if not task_component:
        note = "未发现由当前 GameScene 持有的 TaskComponent"
    else:
        note = "TaskComponent 已验证，但其运行时声明没有直接任务字段；未伪造任务列表"
    return LiveTaskRead([], entities, scene, unit_component, task_component, note)


def read_bound_task_state(
    pm: Any,
    layout: RuntimeLayout,
    *,
    scene: int,
    unit_component: int,
    task_component: int,
) -> LiveTaskRead | None:
    """Read all currently loaded map units without a process-wide class search."""
    if not _valid_game_scene(pm, scene, layout):
        return None
    if not _valid_scene_component(pm, scene, unit_component, layout.unit_component_class):
        return None
    if task_component and not _valid_scene_component(pm, scene, task_component, layout.task_component_class):
        return None
    hero = _read_ptr(pm, scene + 104)
    dictionary = _read_ptr(pm, unit_component + 80)
    before = _dictionary_entries(pm, dictionary)
    typed_before = _read_typed_unit_index(pm, unit_component)
    excluded: set[int] = set()
    entities = _read_live_units(pm, unit_component, layout, excluded=excluded)
    after = _dictionary_entries(pm, dictionary)
    typed_after = _read_typed_unit_index(pm, unit_component)
    # A map switch can rebuild the player/components during a scan. Never
    # publish that mixed snapshot as the next map's nearby units.
    if (_read_ptr(pm, scene + 104) != hero
            or not _valid_game_scene(pm, scene, layout)
            or not _valid_scene_component(pm, scene, unit_component, layout.unit_component_class)):
        return None
    addresses = {_as_address(row.get("address")) for row in entities}
    # 单位列表的沉默读取失败不能成为“附近没有目标”的证据。
    stable = bool(before == after and before
                  and _read_ptr(pm, unit_component + 80) == dictionary)
    missing = {address for _, address in before} - addresses - excluded
    # ``Units`` supplies object addresses, but only the type index can expose
    # that an ID was expected while its master-dictionary row was missed.
    # Rejecting that mismatch prevents a partial DTO from becoming evidence
    # that a visible mine is absent.
    unit_ids = {unit_id for unit_id, _address in before}
    # Units can retain several keys pointing to the same pooled object. DTOs
    # publish only its current Entity.Id, while the type index may still hold
    # an older key. Account for every key resolving to a successfully read or
    # deliberately excluded object; do not require a duplicate DTO for it.
    accounted_addresses = addresses | excluded
    accounted_ids = {unit_id for unit_id, address in before if address in accounted_addresses}
    typed_missing = set(typed_before.ids) - unit_ids
    typed_unpublished = set(typed_before.ids) - accounted_ids
    typed_stable = bool(
        not typed_before.error
        and typed_before == typed_after
        and typed_before.dictionary
        and _read_ptr(pm, unit_component + 88) == typed_before.dictionary
    )
    complete = bool(hero in addresses and stable and not missing
                    and typed_stable and not typed_missing and not typed_unpublished)
    note = "使用已验证的当前地图 UnitComponent 缓存快速读取"
    if not complete:
        if hero not in addresses:
            reason = "角色单位未读全"
        elif not stable:
            reason = "单位列表读取时变化"
        elif missing:
            reason = f"{len(missing)} 个单位读取未完成"
        elif typed_before.error or typed_after.error:
            reason = typed_before.error or typed_after.error
        elif not typed_stable:
            reason = "单位类型索引读取时变化"
        elif typed_missing:
            reason = f"{len(typed_missing)} 个类型索引单位未出现在 Units"
        else:
            reason = f"{len(typed_unpublished)} 个类型索引单位未读全"
        note += f"；{reason}"
    return LiveTaskRead(
        [],
        entities,
        scene,
        unit_component,
        task_component,
        note,
        complete,
        time.monotonic(),
        hero,
    )


def read_scene_task_state(pm: Any, layout: RuntimeLayout, *, scene: int) -> LiveTaskRead | None:
    """Rebind rebuilt components through the scene registry, without a heap scan."""
    if not _valid_game_scene(pm, scene, layout):
        return None
    unit = find_scene_component(pm, scene, "Sining.UnitComponent")
    task = find_scene_component(pm, scene, "Sining.TaskComponent")
    if not _valid_scene_component(pm, scene, task, layout.task_component_class):
        task = 0  # Nearby monsters do not require a TaskComponent.
    return read_bound_task_state(pm, layout, scene=scene, unit_component=unit, task_component=task)


# ── 玩家当前任务（Scene.TaskDataComponent）────────────────────────────────

TASK_DATA_COMPONENT = "Sining.TaskDataComponent"
TASK_BASE_INFO = "Sining.TaskBaseInfo"
TASK_TARGET_PROGRESS = "Sining.TaskTargetProgress"

# 2026-11-15 反射 + 实机核对（造化之门·四，进行中）：
#   TaskTargetProgress: +80 TaskConfigId, +84 TargetId, +88 ProgressValue,
#                       +92 TaskHandlerConfigId, +96 TaskTargetDes(label 文本)
#   TaskBaseInfo.TaskFinishState(+104) 实测 进行中=0、已完成=1，可作主判定。
TARGET_PROGRESS_FIELDS = {
    "task_config_id": 80,
    "target_id": 84,
    "progress": 88,
    "handler_config_id": 92,
    "description": 96,
}


def _object_entity_lists(pm: Any, dictionary: int) -> list[int]:
    """读取 ``Dictionary<EntityType, List<Entity>>`` 的 value 列表地址。"""
    entries = _read_ptr(pm, dictionary + 0x18)
    count = _read_i32(pm, dictionary + 0x20)
    length = _array_length(pm, entries)
    if not entries or count is None or not 0 <= count <= length <= 4096:
        return []
    listings: list[int] = []
    for index in range(count):
        entry = entries + 0x20 + index * 16  # hash(4) + key(4) + value(8)
        hash_code = _read_i32(pm, entry)
        if hash_code is None or hash_code < 0:
            continue
        value = _read_ptr(pm, entry + 8)
        if value:
            listings.append(value)
    return listings


def _find_scene_component_by_class_name(pm: Any, scene: int, class_name: str) -> int:
    """在 ``Scene.SceneEntitiesDict`` 的实体列表里按类型名找组件。"""
    dictionary = _read_ptr(pm, scene + 96)
    for listing in _object_entity_lists(pm, dictionary):
        items = _read_ptr(pm, listing + 0x10)
        count = _read_i32(pm, listing + 0x18)
        length = _array_length(pm, items)
        if not items or count is None or not 0 <= count <= length <= 4096:
            continue
        for index in range(count):
            address = _read_ptr(pm, items + 0x20 + index * 8)
            if not address:
                continue
            if il2cpp_class_name(pm, _read_ptr(pm, address)) == class_name:
                return address
    return 0


def dump_object_ints(pm: Any, address: int, size: int = 64) -> list[list[int]]:
    """转储对象前 ``size`` 字节的 int32 视图（按 4 字节分组，诊断用）。"""
    from tools.mail_object_reader import _read

    if address < 0x10000:
        return []
    raw = _read(pm, address, size) or b""
    return [
        [offset, int.from_bytes(raw[offset:offset + 4], "little", signed=True)]
        for offset in range(0, len(raw) - 3, 4)
    ]


def dump_guide_target(pm: Any, info: int) -> dict[str, Any]:
    """转储 ``TaskBaseInfo.GuideTarget``（当前步骤引导目标）。"""
    from tools.mail_object_reader import _read

    raw = _read(pm, info + 120, 8) or b""
    address = int.from_bytes(raw, "little") if len(raw) == 8 else 0
    if address < 0x10000:
        return {"address": address, "int32": []}
    return {"address": address, "int32": dump_object_ints(pm, address)}


def _read_target_progress(pm: Any, address: int) -> dict[str, Any]:
    """读取一个 ``Sining.TaskTargetProgress`` 的进度字段（只读）。"""
    description = _read_ptr(pm, address + TARGET_PROGRESS_FIELDS["description"])
    return {
        "task_config_id": int(_read_i32(pm, address + TARGET_PROGRESS_FIELDS["task_config_id"]) or 0),
        "target_id": int(_read_i32(pm, address + TARGET_PROGRESS_FIELDS["target_id"]) or 0),
        "progress": int(_read_i32(pm, address + TARGET_PROGRESS_FIELDS["progress"]) or 0),
        "handler_config_id": int(
            _read_i32(pm, address + TARGET_PROGRESS_FIELDS["handler_config_id"]) or 0
        ),
        "description": read_utf16_string(pm, description) if description else "",
    }


def dump_task_targets(pm: Any, info: int) -> dict[str, Any]:
    """转储 ``TaskBaseInfo.TaskTargetDic``（Dictionary<int, TaskTargetProgress>）。

    Entry 布局是 IL2CPP 的 24 字节：hash(4) + next(4) + key(4) + 填充(4) +
    value 指针(8)。进度字段由 ``_read_target_progress`` 读取。
    """
    dictionary = _read_ptr(pm, info + 136)
    result: dict[str, Any] = {
        "dictionary": dictionary,
        "entries": 0,
        "count": 0,
        "progress": [],
        "pointers": [],
        "objects": [],
    }
    if not dictionary:
        return result
    entries = _read_ptr(pm, dictionary + 0x18)
    count = _read_i32(pm, dictionary + 0x20)
    result["entries"] = int(entries)
    result["count"] = int(count or 0)
    if not entries or not count or not 0 < count <= 64:
        return result
    for index in range(count):
        base = entries + 0x20 + index * 24
        hash_code = _read_i32(pm, base)
        if hash_code is None or hash_code < 0:
            continue
        key = int(_read_i32(pm, base + 8) or 0)
        value = _read_ptr(pm, base + 16)
        if not key or not value:
            continue
        result["progress"].append({"key": key, **_read_target_progress(pm, value)})
        result["pointers"].append({"key": key, "address": value})
        result["objects"].append(
            {"address": value, "int32": dump_object_ints(pm, value, 112)}
        )
    return result


def read_task_targets(pm: Any, info: int) -> dict[int, dict[str, Any]]:
    """解析 ``TaskTargetDic``：任务配置 ID -> 当前目标进度。

    返回项含 ``task_config_id``/``target_id``/``progress``/
    ``handler_config_id``/``description``；``progress`` 是游戏自己的进度值，
    与任务配置里的步骤数量比较即可判断是否打满。
    """
    rows: dict[int, dict[str, Any]] = {}
    for item in dump_task_targets(pm, info).get("progress") or []:
        key = int(item.pop("key"))
        rows[key] = item
    return rows


def read_player_tasks(
    pm: Any,
    scene_address: int,
    catalog: dict[int, dict[str, Any]] | None = None,
    *,
    diagnose: bool = False,
) -> list[dict[str, Any]]:
    """读取 ``Scene.TaskDataComponent`` 里已接的任务（只读）。

    ``catalog`` 是配置 ID -> 任务名/描述的离线映射，用于补全显示文本。
    """
    component = _find_scene_component_by_class_name(pm, int(scene_address), TASK_DATA_COMPONENT)
    if not component:
        return []
    dictionary = _read_ptr(pm, component + 96)  # m_taskDataTypeDic (OneToManyList)
    rows: list[dict[str, Any]] = []
    for group_key, listing in _dictionary_entries(pm, dictionary):
        items = _read_ptr(pm, listing + 0x10)
        count = _read_i32(pm, listing + 0x18)
        length = _array_length(pm, items)
        if not items or count is None or not 0 <= count <= length <= 4096:
            continue
        for index in range(count):
            info = _read_ptr(pm, items + 0x20 + index * 8)
            if not info or not _read_ptr(pm, info):
                continue
            if il2cpp_class_name(pm, _read_ptr(pm, info)) != TASK_BASE_INFO:
                continue
            config_id = int(_read_i32(pm, info + 88) or 0)
            server_task_id = int(_read_i64(pm, info + 80) or 0)
            task_type = int(_read_i32(pm, info + 92) or 0)
            finish_raw = _read(pm, info + 104, 1)
            meta = (catalog or {}).get(config_id, {})
            targets = read_task_targets(pm, info)
            guide_address = _read_ptr(pm, info + 120)
            guide_map_id = int(_read_i32(pm, guide_address + 20) or 0) if guide_address else 0
            guide_npc_id = int(_read_i32(pm, guide_address + 44) or 0) if guide_address else 0
            rows.append(
                {
                    "server_task_id": server_task_id,
                    "config_id": config_id,
                    "task_type": task_type,
                    "group_key": int(group_key),
                    "address": int(info),
                    "finished": bool(finish_raw[0]) if finish_raw else False,
                    "guide_map_id": guide_map_id,
                    "guide_npc_id": guide_npc_id,
                    # 状态字段原始值（诊断用：进行中/已完成对比即可定位真实字段）。
                    "probe96": int(_read_i32(pm, info + 96) or 0),
                    "probe100": int(_read_i32(pm, info + 100) or 0),
                    "probe104": int(_read_i32(pm, info + 104) or 0),
                    "probe108": int(_read_i32(pm, info + 108) or 0),
                    "targets": targets,
                    # 游戏自己的进度值（0/1、3/5）；用于打满判定与状态展示。
                    "progress": max(
                        (int(item.get("progress") or 0) for item in targets.values()),
                        default=0,
                    ),
                    **(
                        {
                            "guide": dump_guide_target(pm, info),
                            "target_dic": dump_task_targets(pm, info),
                        }
                        if diagnose
                        else {}
                    ),
                    "name": str(meta.get("name") or ""),
                    "describe": str(meta.get("describe") or ""),
                }
            )
    rows.sort(key=lambda item: (item["task_type"], item["config_id"]))
    return rows


def read_task_can_get(pm: Any, scene_address: int) -> list[int]:
    """读取服务端下发的“可接任务”配置 ID 列表（只读）。

    ``TaskDataComponent.TaskCanGet`` 可能是 ``List<TaskBaseInfo>``，也可能
    直接是 ``List<long/int>``；两种布局都做兼容。
    """
    component = _find_scene_component_by_class_name(pm, int(scene_address), TASK_DATA_COMPONENT)
    if not component:
        return []
    listing = _read_ptr(pm, component + 88)  # TaskCanGet
    items = _read_ptr(pm, listing + 0x10) if listing else 0
    count = _read_i32(pm, listing + 0x18) if listing else None
    length = _array_length(pm, items)
    if not items or count is None or not 0 <= count <= length <= 4096:
        return []
    config_ids: list[int] = []
    for index in range(count):
        value = _read_ptr(pm, items + 0x20 + index * 8)
        if not value:
            continue
        if value < 0x1_0000_0000:
            config_ids.append(int(value))
            continue
        if il2cpp_class_name(pm, _read_ptr(pm, value)) != TASK_BASE_INFO:
            continue
        config_id = int(_read_i32(pm, value + 88) or 0)
        if config_id:
            config_ids.append(config_id)
    return config_ids
