# -*- coding: utf-8 -*-
"""只读：从关系组件里取出「仇人」名字，供 PK 名单刷新使用。"""
from __future__ import annotations

import struct
from typing import Any, Iterator

from tools.mail_object_reader import _class_instances, _read, _read_ptr, read_utf16_string
from tools.task_live_reader import _dictionary_entries, find_scene_component

# Sining.RelationType 是带位标记的枚举。实测：
#   4  = 好友/普通联系人
#   8  = 游戏「仇人」分类
# 用按位判断，遇到组合值也能命中仇人。
RELATION_ENEMY = 8
_RELATION_COMPONENT_CACHE: dict[tuple[int, int], int] = {}


def _relation_component(pm: Any, scene: int, class_address: int = 0) -> int:
    """当前场景的关系组件；缓存后每次只校验类指针。"""
    key = (id(pm), int(scene))
    cached = _RELATION_COMPONENT_CACHE.get(key, 0)
    if cached and _read_ptr(pm, cached) == class_address:
        return cached
    component = find_scene_component(pm, scene, "Sining.RelationItemComponent")
    if not component and class_address:
        for hot_only in (True, False):
            for address in _class_instances(pm, class_address, hot_only=hot_only):
                if _read_ptr(pm, address) == class_address:
                    component = address
                    break
            if component:
                break
    if component:
        _RELATION_COMPONENT_CACHE[key] = component
    return component


def _relation_items(pm: Any, component: int) -> Iterator[int]:
    """Children(+72) 与 RelationItems(+80) 都可能持有条目，合并去重。"""
    seen: set[int] = set()
    for base in (component + 72, component + 80):
        for _key, address in _dictionary_entries(pm, _read_ptr(pm, base)):
            if address in seen:
                continue
            seen.add(address)
            yield address


def read_enemy_names(pm: Any, scene: int, class_address: int = 0) -> list[str]:
    """返回关系列表里 RelationType 含仇人位的联系人名字（去重保序）。"""
    component = _relation_component(pm, scene, class_address)
    if not component:
        return []
    names: list[str] = []
    for address in _relation_items(pm, component):
        raw = _read(pm, address, 128)
        if raw is None or len(raw) < 128 or raw[32] == 1:
            continue
        if not struct.unpack_from("<i", raw, 88)[0] & RELATION_ENEMY:
            continue
        name_pointer = struct.unpack_from("<Q", raw, 96)[0]
        name = read_utf16_string(pm, name_pointer) if name_pointer else ""
        if name and name not in names:
            names.append(name)
    return names
