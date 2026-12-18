# -*- coding: utf-8 -*-
"""技能/施法运行时读取（只读）。

已在本机客户端（bridge 2026111411，IL2CPP x64）反射验证：

- ``Sining.USkillComponent`` ``<CacheSkillStartMessage>k__BackingField`` @ +88
- ``Sining.H_M2C_SkillStart``：
  ``RpcId``+16、``AttackerId``+24、``X``+32、``Z``+36、
  ``SkillConfigId``+40、``SkillActionTime``+44、``SkillHitTime``+46、
  ``SkillResource``+52、``DirX``+56、``DirZ``+58、``TargetId``+64
- ``Sining.MartialItem``：``ConfigId``+88、``SkillConfig``+96
- ``Sining.SkillConfig``：``Id``+16、``Name``+24、``SkillCd``+64、``Distance``+92
- ``Sining.UBuffDataComponent``：``m_buffDataDic``+88
- ``Sining.UBuffData``：``m_buffId``+80、``m_configId``+88、
  ``m_unitId``+112、``ExpireTime``+136

这些都是客户端内存布局，游戏更新后需要用 ``reflect_class`` 重新核对。
读取失败一律返回 ``None``/空列表，不抛异常给采集循环。

@author by zb
"""
from __future__ import annotations

import json
import struct
from typing import Any

from tools import live_combat
from tools.mail_object_reader import _read, _read_i32, _read_i64, _read_ptr
from tools.task_live_reader import _dictionary_entries, il2cpp_class_name

USKILL_COMPONENT = "Sining.USkillComponent"
UBUFF_DATA_COMPONENT = "Sining.UBuffDataComponent"
MARTIAL_COMPONENT = "Sining.MartialComponent"
ANIMATION_COMPONENT = "Sining.UAnimationComponent"

SKILL_START_OFFSET = 88
BUFF_DICT_OFFSET = 88
CURRENT_SKILL_OFFSET = 112
# UAnimationComponent（2026-11-16 在本机客户端反射确认）
ANIM_CURR_STATE_OFFSET = 192
ANIM_WAIT_INFO_OFFSET = 200
ANIM_TYPE_STATE_OFFSET = 208
ANIM_STATE_NAME_OFFSET = 80
ANIM_WAIT_NAME_OFFSET = 80
ANIM_WAIT_SPEED_OFFSET = 88
ANIM_WAIT_START_OFFSET = 96


def _read_f32(pm: Any, address: int) -> float | None:
    raw = _read(pm, address, 4)
    return struct.unpack("<f", raw)[0] if raw and len(raw) == 4 else None


def _read_u16(pm: Any, address: int) -> int | None:
    raw = _read(pm, address, 2)
    return struct.unpack("<H", raw)[0] if raw and len(raw) == 2 else None


def _read_i16(pm: Any, address: int) -> int | None:
    raw = _read(pm, address, 2)
    return struct.unpack("<h", raw)[0] if raw and len(raw) == 2 else None


def _read_bool(pm: Any, address: int) -> bool:
    raw = _read(pm, address, 1)
    return bool(raw and raw[0])


def _class_matches(pm: Any, address: int, class_name: str) -> bool:
    if address < 0x10000:
        return False
    try:
        return il2cpp_class_name(pm, _read_ptr(pm, address)) == class_name
    except Exception:  # noqa: BLE001
        return False


def _find_child(pm: Any, unit_address: int, class_name: str) -> int:
    try:
        return live_combat._find_child_component(pm, unit_address, class_name)
    except Exception:  # noqa: BLE001
        return 0


class SkillStartReader:
    """读取 ``USkillComponent.CacheSkillStartMessage``，按 ``RpcId`` 去重。

    这是服务端下发的「技能开始」消息，带精确技能 ID、施法坐标和动作/命中时间，
    比通过特效路径猜技能可靠。
    """

    def __init__(self, pm: Any) -> None:
        self._pm = pm
        self._components: dict[int, int] = {}
        self._last_rpc: dict[int, int] = {}

    def reset(self) -> None:
        self._last_rpc.clear()

    def component(self, unit_address: int) -> int:
        cached = self._components.get(unit_address, 0)
        if cached and _class_matches(self._pm, cached, USKILL_COMPONENT):
            return cached
        component = _find_child(self._pm, unit_address, USKILL_COMPONENT)
        if component:
            self._components[unit_address] = component
        return component

    def read(self, unit_address: int) -> dict[str, Any] | None:
        """返回新的技能开始事件；没有新 ``RpcId`` 时返回 ``None``。"""
        component = self.component(unit_address)
        if not component:
            return None
        message = _read_ptr(self._pm, component + SKILL_START_OFFSET)
        if message < 0x10000:
            return None
        rpc_id = _read_i64(self._pm, message + 16)
        if rpc_id is None:
            return None
        if self._last_rpc.get(unit_address) == rpc_id:
            return None
        self._last_rpc[unit_address] = rpc_id
        return {
            "rpc_id": int(rpc_id),
            "attacker_id": _read_i64(self._pm, message + 24) or 0,
            "x": _read_f32(self._pm, message + 32),
            "z": _read_f32(self._pm, message + 36),
            "skill_id": _read_i32(self._pm, message + 40) or 0,
            "action_time": _read_u16(self._pm, message + 44),
            "hit_time": _read_u16(self._pm, message + 46),
            "skill_resource": _read_i32(self._pm, message + 52),
            "dir_x": _read_i16(self._pm, message + 56),
            "dir_z": _read_i16(self._pm, message + 58),
            "is_first": _read_bool(self._pm, message + 60),
            "target_id": _read_i64(self._pm, message + 64) or 0,
        }


# This is the config ID checked by UIGameFunctionMain_PC.RefreshStiSkill.
MEDITATION_BUFF_CONFIG_ID = 2172011


def read_meditation_state(pm: Any, unit_address: int) -> bool | None:
    """Read the same active buff that drives the game's sit button."""
    component = _find_child(pm, unit_address, UBUFF_DATA_COMPONENT)
    dictionary = _read_ptr(pm, component + BUFF_DICT_OFFSET) if component else 0
    if dictionary < 0x10000:
        return None
    count = _read_i32(pm, dictionary + 0x20)
    if count == 0:
        return False
    if count is None or not 0 < count <= 4096:
        return None
    try:
        entries = _dictionary_entries(pm, dictionary)
    except Exception:  # noqa: BLE001
        return None
    if not entries:
        # A table with only removed entries is empty; a failed read is unknown.
        return False if _read_i32(pm, dictionary + 0x2C) == count else None
    unreadable = False
    for _, address in entries:
        config_id = _read_i32(pm, address + 88)
        if config_id == MEDITATION_BUFF_CONFIG_ID:
            return True
        unreadable |= config_id is None
    return None if unreadable else False


class BuffReader:
    """读取 ``UBuffDataComponent.m_buffDataDic``，只返回新增 Buff。"""

    def __init__(self, pm: Any) -> None:
        self._pm = pm
        self._components: dict[int, int] = {}
        self._seen: dict[int, set[int]] = {}

    def reset(self) -> None:
        self._seen.clear()

    def component(self, unit_address: int) -> int:
        cached = self._components.get(unit_address, 0)
        if cached and _class_matches(self._pm, cached, UBUFF_DATA_COMPONENT):
            return cached
        component = _find_child(self._pm, unit_address, UBUFF_DATA_COMPONENT)
        if component:
            self._components[unit_address] = component
        return component

    def read(self, unit_address: int) -> list[dict[str, Any]]:
        component = self.component(unit_address)
        if not component:
            return []
        dictionary = _read_ptr(self._pm, component + BUFF_DICT_OFFSET)
        if dictionary < 0x10000:
            return []
        try:
            entries = _dictionary_entries(self._pm, dictionary)
        except Exception:  # noqa: BLE001
            return []
        seen = self._seen.setdefault(unit_address, set())
        current: set[int] = set()
        output: list[dict[str, Any]] = []
        for key, address in entries:
            current.add(int(key))
            if int(key) in seen:
                continue
            seen.add(int(key))
            output.append(
                {
                    "key": int(key),
                    "buff_id": _read_i64(self._pm, address + 80) or 0,
                    "config_id": _read_i32(self._pm, address + 88) or 0,
                    "source_unit_id": _read_i64(self._pm, address + 112) or 0,
                    "expire_time": _read_i64(self._pm, address + 136) or 0,
                }
            )
        # 已消失的 Buff 从 seen 里移除，避免长期运行后集合无限增长。
        self._seen[unit_address] = seen & current
        return output


class AnimationReader:
    """读取 ``UAnimationComponent`` 的当前动作与前摇计时。

    ``AnimTypeState`` 枚举：0=None 1=Idle 2=Run 3=Hit 4=Dead 5=Skill …
    技能/普攻动作名形如 ``221112@attack03``，可直接复用特效的 ``_attackNN``
    映射得到技能 ID。
    """

    def __init__(self, pm: Any) -> None:
        self._pm = pm
        self._components: dict[int, int] = {}
        self._identities: dict[int, tuple[int, int]] = {}

    def reset(self) -> None:
        self._components.clear()
        self._identities.clear()

    def component(self, unit_address: int) -> int:
        # Unit 地址和组件都会被对象池复用；旧组件即使仍是同一个 class，
        # 也未必属于这一轮刷新的怪。用已验证的 Entity.Id 和子组件字典
        # 区分实例，不能让长期运行的读条扫描一直读旧怪的动作。
        identity = (_read_i64(self._pm, unit_address + 16) or 0,
                    _read_ptr(self._pm, unit_address + 64))
        cached = self._components.get(unit_address, 0)
        if (cached and all(identity) and self._identities.get(unit_address) == identity
                and _class_matches(self._pm, cached, ANIMATION_COMPONENT)):
            return cached
        self._components.pop(unit_address, None)
        self._identities.pop(unit_address, None)
        component = _find_child(self._pm, unit_address, ANIMATION_COMPONENT)
        if component:
            self._components[unit_address] = component
            self._identities[unit_address] = identity
        return component

    def read(self, unit_address: int) -> dict[str, Any] | None:
        component = self.component(unit_address)
        if not component:
            return None
        from tools.mail_object_reader import read_utf16_string

        type_state = _read_i32(self._pm, component + ANIM_TYPE_STATE_OFFSET) or 0
        anim_state = _read_ptr(self._pm, component + ANIM_CURR_STATE_OFFSET)
        wait_info = _read_ptr(self._pm, component + ANIM_WAIT_INFO_OFFSET)
        anim_name = ""
        if anim_state:
            anim_name = read_utf16_string(
                self._pm, _read_ptr(self._pm, anim_state + ANIM_STATE_NAME_OFFSET)
            )
        wait_name = ""
        speed = None
        start_time = None
        if wait_info:
            wait_name = read_utf16_string(
                self._pm, _read_ptr(self._pm, wait_info + ANIM_WAIT_NAME_OFFSET)
            )
            speed = _read_f32(self._pm, wait_info + ANIM_WAIT_SPEED_OFFSET)
            start_time = _read_i64(self._pm, wait_info + ANIM_WAIT_START_OFFSET)
        return {
            "type_state": int(type_state),
            "anim_name": anim_name,
            "wait_name": wait_name,
            "speed": speed,
            "start_time": start_time,
            "unit_id": self._identities.get(unit_address, (0, 0))[0],
        }


class SkillStateReader:
    """尽力读取 ``MartialComponent.CurrentSkill.ConfigId``。

    只有 ID 能在技能表里校验通过才返回；Boss 还会要求命中该单位的模型技能组。
    """

    def __init__(self, pm: Any, bridge: Any, catalog: Any) -> None:
        self._pm = pm
        self._bridge = bridge
        self._catalog = catalog
        self._prepared = False
        self._current_offset = CURRENT_SKILL_OFFSET

    def _prepare(self) -> None:
        if self._prepared:
            return
        self._prepared = True
        try:
            data = json.loads(
                self._bridge.reflect_class(MARTIAL_COMPONENT, timeout=8.0)
            )
            for field in data.get("fields") or []:
                raw = str(field.get("name") or "").lower()
                if "current" in raw and "skill" in raw:
                    self._current_offset = int(field.get("offset") or 0)
                    break
        except Exception:  # noqa: BLE001
            pass

    def read(self, unit_address: int, config_id: int) -> Any:
        self._prepare()
        try:
            component = _find_child(self._pm, unit_address, MARTIAL_COMPONENT)
            if not component:
                return None
            current = _read_ptr(self._pm, component + self._current_offset)
            if current < 0x10000:
                return None
            skill_id = _read_i32(self._pm, current + 88)  # MartialItem.ConfigId
            if not skill_id or skill_id not in self._catalog.skills:
                return None
            family = {
                skill.skill_id
                for skill in self._catalog.unit_skill_family(config_id)
            }
            if family and skill_id not in family:
                return None
            return self._catalog.skills[skill_id]
        except Exception:  # noqa: BLE001
            return None
