# -*- coding: utf-8 -*-
"""共享战斗内核：名称过滤、当前技能范围、选中并攻击。

dev 面板与正式面板都从这里取战斗逻辑，避免各自维护一套目标筛选/选中实现。

@author by zb
"""
from __future__ import annotations

import json
import math
import time
from typing import Any


def parse_name_tiers(text: str) -> list[list[str]]:
    """解析「只打名称」：``~`` 分隔优先级，逗号/分号/空格分隔同级名称。

    例：``青龙帮众~鹰喙龟`` → ``[["青龙帮众"], ["鹰喙龟"]]``。
    """
    raw = str(text or "").replace("～", "~")
    tiers: list[list[str]] = []
    for group in raw.split("~"):
        for separator in ("，", ";", "；", "、", " "):
            group = group.replace(separator, ",")
        tokens = [token.strip().lower() for token in group.split(",") if token.strip()]
        if tokens:
            tiers.append(tokens)
    return tiers


def name_tier(name: str, tiers: list[list[str]]) -> int | None:
    """返回怪物命中的最低优先级分组；未命中返回 None。"""
    if not tiers:
        return 0
    text = str(name).lower()
    for index, tokens in enumerate(tiers):
        if any(token in text for token in tokens):
            return index
    return None


_MARTIAL_COMPONENT_CACHE: dict[tuple[Any, int, int], int] = {}


def _cached_component(pm: Any, cache: dict, key: tuple, class_name: str) -> int:
    """校验并返回缓存的组件地址；组件被回收/换类型时自动失效。"""
    from tools.mail_object_reader import _read_ptr
    from tools.task_live_reader import il2cpp_class_name

    address = int(cache.get(key, 0) or 0)
    if not address:
        return 0
    try:
        if il2cpp_class_name(pm, _read_ptr(pm, address)) == class_name:
            return address
    except Exception:  # noqa: BLE001
        pass
    cache.pop(key, None)
    return 0


def find_martial_component(pm: Any, scene: int, hero: int) -> int:
    """查找英雄当前使用的 MartialComponent（含 CurrentSkill）。"""
    from tools.mail_object_reader import _read_ptr
    from tools.task_live_reader import (
        _dictionary_entries,
        find_scene_component,
        il2cpp_class_name,
    )

    key = (pm, int(scene or 0), int(hero or 0))
    cached = _cached_component(pm, _MARTIAL_COMPONENT_CACHE, key, "Sining.MartialComponent")
    if cached:
        return cached
    try:
        for _key, address in _dictionary_entries(pm, _read_ptr(pm, hero + 64)):
            if il2cpp_class_name(pm, _read_ptr(pm, address)) == "Sining.MartialComponent":
                _MARTIAL_COMPONENT_CACHE[key] = address
                return address
    except Exception:  # noqa: BLE001
        pass
    component = find_scene_component(pm, scene, "Sining.MartialComponent")
    if component:
        _MARTIAL_COMPONENT_CACHE[key] = component
        if len(_MARTIAL_COMPONENT_CACHE) > 64:
            _MARTIAL_COMPONENT_CACHE.pop(next(iter(_MARTIAL_COMPONENT_CACHE)))
    return component


_ATTACK_RANGE_CACHE: dict[tuple[Any, int, int], tuple[float, float, str]] = {}
ATTACK_RANGE_TTL = 0.5


def current_attack_range(
    pm: Any, bridge: Any, scene: int, hero: int
) -> tuple[float, str]:
    """返回 (普攻范围米, 近战/远程)。优先读当前技能 Distance，其次问客户端。

    范围在武器/技能切换前不会频繁变化；缓存 3 秒，避免每个选怪 tick 都
    扫描组件或调用一次客户端 combat_mode。
    """
    from tools.mail_object_reader import _read, _read_i32, _read_ptr

    key = (pm, int(scene or 0), int(hero or 0))
    now = time.monotonic()
    cached = _ATTACK_RANGE_CACHE.get(key)
    if cached is not None and now - cached[0] <= ATTACK_RANGE_TTL:
        return cached[1], cached[2]

    try:
        component = find_martial_component(pm, scene, hero)
        if component:
            current = _read_ptr(pm, component + 112)
            if current:
                config = _read_ptr(pm, current + 96)
                if config:
                    distance = _read_i32(pm, config + 92) or 0
                    if distance > 0:
                        value = max(1.0, distance * 0.0001 - 1.0)
                        remote = _read(pm, config + 280, 1) == b"\x01"
                        label = "远程" if remote or value >= 5.0 else "近战"
                        _ATTACK_RANGE_CACHE[key] = (now, value, label)
                        return value, label
    except Exception:  # noqa: BLE001
        pass
    try:
        data = json.loads(bridge.combat_mode(scene_address=scene))
        melee = bool(data.get("melee"))
        value, label = (2.0 if melee else 7.0), ("近战" if melee else "远程")
        _ATTACK_RANGE_CACHE[key] = (now, value, label)
        return value, label
    except Exception:  # noqa: BLE001
        pass
    if cached is not None:
        # 读失败时沿用上一次成功值，避免瞬间退化到 2m 近战默认值。
        return cached[1], cached[2]
    return 2.0, "近战(默认)"


_SELECT_COMPONENT_CACHE: dict[tuple[Any, int], int] = {}


def find_select_component(pm: Any, scene: int) -> int:
    """缓存场景的 SelectTargetComponent；选怪每 0.2 秒调用一次，不能每次全扫。"""
    from tools.task_live_reader import find_scene_component

    key = (pm, int(scene or 0))
    cached = _cached_component(pm, _SELECT_COMPONENT_CACHE, key, "Sining.SelectTargetComponent")
    if cached:
        return cached
    component = find_scene_component(pm, scene, "Sining.SelectTargetComponent")
    if component:
        _SELECT_COMPONENT_CACHE[key] = component
        if len(_SELECT_COMPONENT_CACHE) > 64:
            _SELECT_COMPONENT_CACHE.pop(next(iter(_SELECT_COMPONENT_CACHE)))
    return component


_ENTITY_FIELDS_CACHE: dict[
    int, tuple[Any, tuple[tuple[int, int], ...], list[tuple[dict[str, Any], dict[str, Any]]]]
] = {}


def parsed_entities(
    entities: Any,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """同一份快照只解析一次 ``fields``，供挂机/副本/躲避共用。

    缓存按列表对象身份 + 每行 fields 对象身份校验，快照被原地修改
    （例如测试替换 ``row["fields"]``）时会重新解析；最多保留最近 4 份。
    """
    if not entities:
        return []
    if not isinstance(entities, (list, tuple)):
        entities = list(entities)
    signature = tuple(
        (id(row), id(row.get("fields")))
        for row in entities
        if isinstance(row, dict)
    )
    key = id(entities)
    cached = _ENTITY_FIELDS_CACHE.get(key)
    if cached is not None and cached[0] is entities and cached[1] == signature:
        return cached[2]
    parsed: list[tuple[dict[str, Any], dict[str, Any]]] = []
    cacheable = True
    for row in entities:
        if not isinstance(row, dict):
            continue
        raw = row.get("fields")
        if isinstance(raw, dict):
            # 少数调用方已经传入解析后的 dict；原地修改无法用 id 发现，不做缓存。
            cacheable = False
            fields = raw
        else:
            try:
                fields = json.loads(str(raw or "{}"))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
        if isinstance(fields, dict):
            parsed.append((row, fields))
    if cacheable:
        _ENTITY_FIELDS_CACHE[key] = (entities, signature, parsed)
        if len(_ENTITY_FIELDS_CACHE) > 4:
            _ENTITY_FIELDS_CACHE.pop(next(iter(_ENTITY_FIELDS_CACHE)))
    return parsed


def select_and_attack(
    pm: Any,
    bridge: Any,
    scene: int,
    hero: int,
    unit_address: int,
    *,
    distance: float,
    range_value: float | None = None,
    range_label: str | None = None,
    force_attack: bool = True,
    timeout: float = 1.5,
) -> dict[str, Any]:
    """先选中并锁定目标，再按范围决定是否攻击。

    ``force_attack=True`` 时无论距离都尝试攻击（站桩挂机）；
    否则仅在 ``distance <= range_value`` 时攻击。
    ``timeout`` 限制原生选中调用；超时后本轮放弃，下一 tick 重试，
    避免一次游戏主线程卡顿把挂机循环拖住数秒。
    """
    from tools.mail_object_reader import _read, _read_ptr

    if _read(pm, unit_address + 127, 1) == b"\x01":
        raise RuntimeError("目标已死亡")
    if range_value is None or range_label is None:
        range_value, range_label = current_attack_range(pm, bridge, scene, hero)
    component = find_select_component(pm, scene)
    if not component:
        raise RuntimeError("未找到当前场景的 SelectTargetComponent")
    # 原生命令在 attack=True 时本身会先选中并锁定，再触发攻击；
    # 一次调用即可完成，避免等待两次游戏主线程和重复发送锁定。
    attacked = force_attack or distance <= range_value
    command_started = time.monotonic()
    response = bridge.select_unit(
        component_address=component,
        unit_address=unit_address,
        attack=attacked,
        timeout=timeout,
    )
    command_cost = time.monotonic() - command_started
    read_back = _read_ptr(pm, component + 88)
    select_response = response
    attack_response = response if attacked else ""
    return {
        "component": component,
        "read_back": read_back,
        "target_ok": int(read_back or 0) == int(unit_address),
        "range": round(float(range_value), 2),
        "range_label": range_label,
        "attacked": attacked,
        "select_response": select_response,
        "attack_response": attack_response,
        "timing": {"command": round(command_cost, 3)},
    }


def unit_distance(
    player_pos: tuple[float, float, float] | list[float] | None,
    monster_pos: tuple[float, float, float] | list[float] | None,
) -> float | None:
    if not player_pos or not monster_pos or len(player_pos) < 3 or len(monster_pos) < 3:
        return None
    return math.hypot(
        float(monster_pos[0]) - float(player_pos[0]),
        float(monster_pos[2]) - float(player_pos[2]),
    )


# 真实玩家的单位配置只有职业/性别（1、2 这种小号）；怪物配置 ID 都是 6 位以上。
PLAYER_CONFIG_MAX = 100_000


def is_player_unit(fields: dict[str, Any]) -> bool:
    """是否是真实玩家（而不是「乌衣弟子」这类人形小怪）。

    只按 ``kind`` / ``config_type`` 判断不够可靠：人形怪外表和玩家一样，
    名称也像（弟子、小仙）。这里再看配置 ID —— 玩家的配置是个位数，
    怪物配置都是 6 位以上的怪物表 ID，据此可以把小怪排除掉。
    """
    kind = str(fields.get("kind") or "")
    if int(fields.get("config_type") or 0) != 1 and kind not in ("玩家", "角色"):
        return False
    config_id = int(fields.get("config_id") or 0)
    return 0 <= config_id < PLAYER_CONFIG_MAX


PROPERTY_CUR_HP = 11012
PROPERTY_MAX_HP = 11011
PROPERTY_MONSTER_TYPE = 12081
ELITE_MONSTER_TYPES = frozenset({2, 3})  # Sining.MonsterType.Elite / Boss


def _read_monster_type(pm: Any, dictionary: int, *, config: bool) -> int | None:
    """读取 int→int/long 属性；零值与读取失败严格区分。"""
    import struct
    from tools.mail_object_reader import _read, _read_i32, _read_ptr

    if not dictionary:
        return None
    entries = _read_ptr(pm, dictionary + 24)
    count = _read_i32(pm, dictionary + 32)
    length = _read_i32(pm, entries + 24) if entries else None
    if count is None or length is None or not 0 <= count <= length <= 4096:
        return None
    stride = 16 if config else 24
    raw = _read(pm, entries + 32, count * stride)
    if raw is None or len(raw) != count * stride:
        return None
    for offset in range(0, len(raw), stride):
        hash_code, _, key = struct.unpack_from('<iii', raw, offset)
        if hash_code >= 0 and key == PROPERTY_MONSTER_TYPE:
            value = struct.unpack_from('<i' if config else '<q', raw,
                                       offset + (12 if config else 16))[0]
            return value if 0 <= value <= 7 else None
    return None


def read_config_monster_type(pm: Any, config_address: int) -> int | None:
    """已校验 UnitConfig 的 Attr+40；不使用旧离线配置编号推断。"""
    from tools.mail_object_reader import _read_ptr

    try:
        return _read_monster_type(pm, _read_ptr(pm, config_address + 40), config=True)
    except Exception:
        return None


def read_unit_monster_type(pm: Any, unit_address: int) -> int | None:
    """当前单位真实分类；实时属性缺失时读取该单位的当前客户端配置。"""
    from tools.mail_object_reader import _read_ptr
    from tools.task_live_reader import il2cpp_class_name

    if not unit_address:
        return None
    try:
        if il2cpp_class_name(pm, _read_ptr(pm, unit_address)) != 'Sining.Unit':
            return None
        component = find_properties_component(pm, unit_address)
        if component:
            value = _read_monster_type(pm, _read_ptr(pm, component + 80), config=False)
            if value is not None:
                return value
        config = _read_ptr(pm, unit_address + 192)
        if config and il2cpp_class_name(pm, _read_ptr(pm, config)) == 'Sining.UnitConfig':
            return read_config_monster_type(pm, config)
    except Exception:
        pass
    return None


def is_live_elite(pm: Any, fields: dict[str, Any]) -> bool:
    """仅精英(2)和 Boss(3)取得精英候选资格；未知、经验怪均不补判。"""
    monster_type = fields.get('monster_type')
    if monster_type is None:
        try:
            address = int(str(fields.get('unit_address') or '0'), 0)
        except (TypeError, ValueError):
            return False
        monster_type = read_unit_monster_type(pm, address)
    return type(monster_type) is int and monster_type in ELITE_MONSTER_TYPES


# Unit 地址 → UPropertiesComponent 地址；按进程隔离，单位回收时校验父指针后失效。
_PROPERTIES_CACHE: dict[tuple[int, int], int] = {}


def find_properties_component(pm: Any, unit_address: int) -> int:
    """取 Unit 的 ``Sining.UPropertiesComponent``（属性字典宿主）。"""
    from tools.mail_object_reader import _read_ptr
    from tools.task_live_reader import _dictionary_entries, il2cpp_class_name

    pid = int(getattr(pm, "process_id", 0) or 0)
    if len(_PROPERTIES_CACHE) > 1024:
        _PROPERTIES_CACHE.clear()
    cached = _PROPERTIES_CACHE.get((pid, unit_address))
    if cached and _read_ptr(pm, cached + 40) == unit_address:
        return cached
    for _key, value in _dictionary_entries(pm, _read_ptr(pm, unit_address + 64)):
        if il2cpp_class_name(pm, _read_ptr(pm, value)) == "Sining.UPropertiesComponent":
            _PROPERTIES_CACHE[(pid, unit_address)] = value
            return value
    return 0


def read_unit_health(pm: Any, unit_address: int) -> tuple[int, int] | None:
    """返回单位 (当前生命, 最大生命)；属性字典不可读时返回 None。

    ``UPropertiesComponent+0x50`` 是 ``DictionaryPool<int, long>``，
    11012=当前生命、11011=最大生命（与 S2C 1000003 属性同步一致）。
    """
    from tools.mail_object_reader import _read_ptr
    from tools.task_live_reader import _dictionary_entries

    component = find_properties_component(pm, unit_address)
    if not component:
        return None
    try:
        values = dict(_dictionary_entries(pm, _read_ptr(pm, component + 80)))
    except Exception:  # noqa: BLE001
        return None
    current = values.get(PROPERTY_CUR_HP)
    if current is None:
        return None
    return int(current), int(values.get(PROPERTY_MAX_HP) or 0)


MONSTER_OWNER_COMPONENT_CLASS = "Sining.UMonsterComponent"


def resolve_monster_owner_component_class(bridge: Any) -> int:
    """Resolve the current client class once, without relying on raw class names."""
    spec = json.loads(bridge.reflect_class(MONSTER_OWNER_COMPONENT_CLASS, timeout=1.0))
    if f"{spec.get('namespace')}.{spec.get('class')}" != MONSTER_OWNER_COMPONENT_CLASS:
        return 0
    return int(str(spec.get("class_address") or "0"), 0)


def read_monster_first_hurt_owner(
    pm: Any, unit_address: int, unit_id: int, *, scene: int = 0, component_class: int = 0,
) -> str | None:
    """Read 1000083 (H_M2C_UpdateFirstHurtOwner) as applied by the client.

    This is the same OwnerName used by the game's target panel, also initialized
    from MonsterInfo when a unit enters view. An empty string means the local
    field is blank; it does not confirm that the server has no owner. None
    means the field could not be read. This field does not describe aggro.
    """
    import struct

    from tools.mail_object_reader import _read, _read_i32, _read_ptr
    from tools.task_live_reader import _dictionary_entries, il2cpp_class_name

    if unit_address < 0x10000 or unit_id <= 0:
        return None
    # Read the current Unit's ID, generation, scene and component table together.
    # A recycled component can still point at the old Unit address, so a cached
    # component address is not enough even with a valid Unit back-pointer.
    identity_address = unit_address + 16
    identity = _read(pm, identity_address, 56)
    if identity is None or len(identity) != 56:
        return None
    current_id, = struct.unpack_from("<q", identity)
    current_scene, tree = struct.unpack_from("<QQ", identity, 40)
    if current_id != unit_id or identity[16] or (scene and scene != current_scene) or not tree:
        return None

    def read_field(pointer: int) -> str | None:
        if not pointer:
            return ""
        length = _read_i32(pm, pointer + 16)
        if length == 0:
            return ""
        if length is None or not 0 < length <= 256:
            return None
        text = _read(pm, pointer + 20, length * 2)
        if text is None or len(text) != length * 2:
            return None
        try:
            owner = text.decode("utf-16le").strip()
        except UnicodeDecodeError:
            return None
        return owner if owner and "\ufffd" not in owner and not any(ord(c) < 32 for c in owner) else None

    for _, component in _dictionary_entries(pm, tree):
        klass = _read_ptr(pm, component)
        if component_class:
            if klass != component_class:
                continue
        elif il2cpp_class_name(pm, klass) != MONSTER_OWNER_COMPONENT_CLASS:
            continue
        raw = _read(pm, component, 104)
        if raw is None or len(raw) != 104 or raw[32]:
            return None
        if struct.unpack_from("<Q", raw)[0] != klass:
            return None
        parent, = struct.unpack_from("<Q", raw, 40)
        if parent != unit_address:
            return None
        # The handler can set OwnerName between reading the component and the
        # string. Retry once on a changed pointer, including the null-to-name case.
        owner_pointer = struct.unpack_from("<Q", raw, 96)[0]
        for _ in range(2):
            owner = read_field(owner_pointer)
            current = _read(pm, component + 96, 8)
            if current is None or len(current) != 8:
                return None
            pointer, = struct.unpack("<Q", current)
            if pointer == owner_pointer:
                return owner if _read(pm, identity_address, 56) == identity else None
            owner_pointer = pointer
        return None
    return None


# ── 客户端缓存的出手和移动信息 ────────────────────────────────────
# CacheSkillStartMessage 只描述一次施法；MoveTargetPoint 只是坐标。
# 两者都不代表怪物当前仇恨。UMonsterComponent.OwnerName 是首伤归属。
SKILL_COMPONENT_CLASS = "Sining.USkillComponent"
MOVE_DATA_COMPONENT_CLASS = "Sining.UMoveDataComponent"
_SKILL_MESSAGE_OFFSET = 88          # USkillComponent.CacheSkillStartMessage
_SKILL_MESSAGE_RPC_OFFSET = 16      # H_M2C_SkillStart.RpcId（每次出手自增）
_SKILL_MESSAGE_ATTACKER_OFFSET = 24  # H_M2C_SkillStart.AttackerId
_SKILL_MESSAGE_TARGET_OFFSET = 64    # H_M2C_SkillStart.TargetId
_MOVE_TARGET_OFFSET = 96             # UMoveDataComponent.MoveTargetPoint
_MOVE_STATE_OFFSET = 116             # UMoveDataComponent.IsMoveState


def read_monster_threat(pm: Any, unit_address: int) -> dict[str, Any]:
    """读单位最近一次技能的攻击者/目标及移动目标点，供识别直接出手。

    返回 ``{"skill_message": 消息地址, "rpc_id": 出手序号, "attacker_id": int,
    "target_id": int, "move_target": (x, z), "moving": bool}``；读不到的字段不出现。
    任何读取异常都当作“没有线索”，由调用方退回到保守判定。
    """
    import struct

    from tools.mail_object_reader import _read, _read_ptr
    from tools.task_live_reader import _dictionary_entries, il2cpp_class_name

    if not unit_address or int(unit_address) < 0x10000:
        return {}
    result: dict[str, Any] = {}
    try:
        entries = _dictionary_entries(pm, _read_ptr(pm, int(unit_address) + 64))
    except Exception:  # noqa: BLE001 — 读不了组件就当没线索
        return {}
    for _key, component in entries:
        try:
            class_name = il2cpp_class_name(pm, _read_ptr(pm, component))
        except Exception:  # noqa: BLE001
            continue
        if class_name == SKILL_COMPONENT_CLASS:
            try:
                message = _read_ptr(pm, component + _SKILL_MESSAGE_OFFSET)
                if message >= 0x10000:
                    raw = _read(pm, message, 96)
                    if raw and len(raw) >= 72:
                        result["skill_message"] = int(message)
                        result["rpc_id"] = int(
                            struct.unpack_from("<q", raw, _SKILL_MESSAGE_RPC_OFFSET)[0])
                        result["attacker_id"] = int(
                            struct.unpack_from("<q", raw, _SKILL_MESSAGE_ATTACKER_OFFSET)[0])
                        result["target_id"] = int(
                            struct.unpack_from("<q", raw, _SKILL_MESSAGE_TARGET_OFFSET)[0])
            except Exception:  # noqa: BLE001
                pass
        elif class_name == MOVE_DATA_COMPONENT_CLASS:
            try:
                raw = _read(pm, component + _MOVE_TARGET_OFFSET, 12)
                if raw and len(raw) == 12:
                    x, _y, z = struct.unpack("<3f", raw)
                    if math.isfinite(x) and math.isfinite(z) and (abs(x) > 0.01 or abs(z) > 0.01):
                        result["move_target"] = (float(x), float(z))
                state = _read(pm, component + _MOVE_STATE_OFFSET, 1)
                if state:
                    result["moving"] = state[0] == 1
            except Exception:  # noqa: BLE001
                pass
    return result


# ── 精英怪识别 ────────────────────────────────────────────────
ELITE_HP_THRESHOLD = 100_000
_ELITE_CONFIG_CACHE: dict[str, set[int]] = {}


def elite_config_ids() -> set[int]:
    """离线表里 EditorName 含「精英」的怪物配置 ID 集合，排除心镜召唤怪。

    数据源 ``runtime/reports/version_*/UnitConfigData.bytes``，只读一次并缓存。
    """
    from common.paths import REPORT_DIR

    raw_dir = REPORT_DIR
    key = str(raw_dir)
    cached = _ELITE_CONFIG_CACHE.get(key)
    if cached is not None:
        return cached
    import tools.collection_points as points

    ids: set[int] = set()
    candidates = sorted(path for path in raw_dir.glob("version_*") if path.is_dir())
    for directory in reversed(candidates):
        table = directory / "UnitConfigData.bytes"
        if not table.is_file():
            continue
        try:
            for entry in points._entries(table.read_bytes()):
                record_id = None
                editor = ""
                for field, wire, value in points._decode_msg(entry, 0, len(entry)):
                    if field == 1 and wire == 0 and record_id is None:
                        record_id = value
                    elif field == 16 and wire == 2:
                        editor = points._text(value)
                if record_id is None:
                    continue
                if "精英" in editor and "召唤挂机怪" not in editor:
                    ids.add(int(record_id))
        except Exception:  # noqa: BLE001
            continue
        break
    _ELITE_CONFIG_CACHE[key] = ids
    return ids


def is_elite_config(config_id: int) -> bool:
    return int(config_id or 0) in elite_config_ids()


# ── 地面红圈预警效果 ─────────────────────────────────────────
WARNING_PATH_TOKEN = "RangeBomb"
_EFFECT_COMPONENT_CACHE: dict[tuple[int, int], int] = {}


def _fast_dictionary_entries(pm: Any, dictionary: int) -> list[tuple[int, int]]:
    """一次性整块读取 Dictionary 条目，避免逐条 syscall（特效字典常上千条）。"""
    import struct

    from tools.mail_object_reader import _read, _read_i32, _read_ptr

    if dictionary < 0x10000:
        return []
    entries = _read_ptr(pm, dictionary + 0x18)
    count = _read_i32(pm, dictionary + 0x20)
    if not entries or count is None or not 0 <= count <= 8192:
        return []
    raw = _read(pm, entries + 0x20, count * 24)
    if not raw or len(raw) != count * 24:
        return []
    result: list[tuple[int, int]] = []
    for index in range(count):
        offset = index * 24
        hash_code = struct.unpack_from("<i", raw, offset)[0]
        if hash_code < 0:
            continue
        key = struct.unpack_from("<q", raw, offset + 8)[0]
        value = struct.unpack_from("<Q", raw, offset + 16)[0]
        if not value:
            continue
        result.append((key, value))
    return result


def find_effect_component(pm: Any, unit_address: int) -> int:
    """取 Unit 的 ``Sining.UEffectComponent``（地面特效宿主）。"""
    from tools.mail_object_reader import _read_ptr
    from tools.task_live_reader import _dictionary_entries, il2cpp_class_name

    pid = int(getattr(pm, "process_id", 0) or 0)
    if len(_EFFECT_COMPONENT_CACHE) > 1024:
        _EFFECT_COMPONENT_CACHE.clear()
    cached = _EFFECT_COMPONENT_CACHE.get((pid, unit_address))
    if cached and _read_ptr(pm, cached + 40) == unit_address:
        return cached
    for _key, value in _dictionary_entries(pm, _read_ptr(pm, unit_address + 64)):
        if il2cpp_class_name(pm, _read_ptr(pm, value)) == "Sining.UEffectComponent":
            _EFFECT_COMPONENT_CACHE[(pid, unit_address)] = value
            return value
    return 0


def _find_child_component(pm: Any, unit_address: int, class_name: str) -> int:
    from tools.mail_object_reader import _read_ptr
    from tools.task_live_reader import _dictionary_entries, il2cpp_class_name

    for _key, value in _dictionary_entries(pm, _read_ptr(pm, unit_address + 64)):
        if il2cpp_class_name(pm, _read_ptr(pm, value)) == class_name:
            return value
    return 0


def read_effect_snapshot(pm: Any, effect_unit: int) -> dict[str, Any] | None:
    """读取单个特效单位的路径、世界坐标、缩放与归属。

    预警圈创建当帧 ``WorldPosition`` 可能还是 0，需要隔一帧重新读取。
    """
    import struct

    from tools.mail_object_reader import _read, _read_ptr, read_utf16_string

    data_component = _find_child_component(pm, effect_unit, "Sining.EffectDataComponent")
    if not data_component:
        return None
    path = read_utf16_string(pm, _read_ptr(pm, data_component + 80))
    if not path:
        return None
    raw_position = _read(pm, data_component + 116, 12)
    center = (
        struct.unpack("<3f", raw_position) if raw_position and len(raw_position) == 12 else None
    )
    raw_scale = _read(pm, data_component + 112, 4)
    scale = struct.unpack("<f", raw_scale)[0] if raw_scale and len(raw_scale) == 4 else 0.0
    owner = _read_ptr(pm, data_component + 104)
    unit_position = None
    raw_unit = _read(pm, effect_unit + 160, 12)
    if raw_unit and len(raw_unit) == 12:
        unit_position = struct.unpack("<3f", raw_unit)
    return {
        "path": path,
        "center": center,
        "unit_position": unit_position,
        "scale": scale,
        "owner": owner,
        "effect": effect_unit,
        "is_warning": "RangeBomb" in path or "yujing" in path.lower(),
    }


def read_warning_effects(
    pm: Any,
    unit_address: int,
    since_key: int | None,
) -> tuple[int, list[dict[str, Any]]]:
    """读取该单位新增的地面特效，并标出是否为红圈预警。

    ``since_key`` 为 None 时按 0 处理（首次扫描也会报告当前预警）；
    返回 (新游标, 新增特效列表)，游标只推进到「读成功的最大 ID」，
    保证创建当帧读不到路径的特效下一轮还会重试。每个特效含
    path/center/scale/owner/is_warning。
    """
    from tools.mail_object_reader import _read_ptr

    component = find_effect_component(pm, unit_address)
    if not component:
        return int(since_key or 0), []
    entries = _fast_dictionary_entries(pm, _read_ptr(pm, component + 88))
    since = 0 if since_key is None else int(since_key)
    effects: list[dict[str, Any]] = []
    # 只有真正读到快照的条目才推进游标：特效刚创建的那一帧
    # ``EffectDataComponent`` 可能还没写好，读失败就永久跳过会漏技能。
    readable = since
    for key, effect_unit in entries:
        if int(key) <= since:
            continue
        snapshot = read_effect_snapshot(pm, effect_unit)
        if snapshot:
            effects.append(snapshot)
            readable = max(readable, int(key))
    return readable, effects
