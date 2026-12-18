# -*- coding: utf-8 -*-
"""Read-only bag identity snapshots for detecting newly acquired items."""
from __future__ import annotations

from typing import Any

from tools.bag_preview import BagReader, BagSnapshotChanged, _layout, _list_pointers
from tools.mail_object_reader import _read, _read_i32, _read_i64, _read_ptr
from tools.task_live_reader import _dictionary_entries, _valid_game_scene, find_scene_component


def read_bag_identities(reader: BagReader, scene: int) -> dict[int, tuple[int, int]]:
    """Return item ID -> (config ID, object address); fail closed on unstable reads."""
    pm = reader.pm
    container_class = _layout(reader.bridge, 'Sining.ItemContainer', {
        '<IsDisposed>k__BackingField': 32, 'scene': 56,
        '<ContainerType>k__BackingField': 80, 'Items': 96,
    })

    def snapshot() -> dict[int, tuple[int, int]]:
        if not _valid_game_scene(pm, scene, reader.layout):
            raise RuntimeError('场景不可用')
        component = find_scene_component(pm, scene, 'Sining.ContainerComponent')
        dictionary = _read_ptr(pm, component + 88) if component else 0
        bags = [value for key, value in _dictionary_entries(pm, dictionary) if key == 1]
        if len(bags) != 1:
            raise RuntimeError('背包容器不唯一')
        bag = bags[0]
        if (not bag or _read_ptr(pm, bag) != container_class or _read(pm, bag + 32, 1) != b'\x00'
                or _read_ptr(pm, bag + 56) != scene or _read_i32(pm, bag + 80) != 1):
            raise RuntimeError('背包容器无效')
        listing = _read_ptr(pm, bag + 96)
        objects = _list_pointers(pm, listing, 600)
        result: dict[int, tuple[int, int]] = {}
        for item in objects:
            if (not item or _read_ptr(pm, item) != reader.classes[0]
                    or _read(pm, item + 32, 1) != b'\x00'
                    or _read_ptr(pm, item + 56) != scene):
                raise RuntimeError('背包物品不可读取')
            identity, config = _read_i64(pm, item + 16), _read_i32(pm, item + 84)
            if not identity or identity <= 0 or not config or config <= 0 or identity in result:
                raise RuntimeError('背包物品 ID 或配置无效')
            result[identity] = (config, item)
        if _read_ptr(pm, bag + 96) != listing or _list_pointers(pm, listing, 600) != objects:
            raise BagSnapshotChanged('读取期间背包发生变化')
        return result

    first = snapshot()
    if snapshot() != first:
        raise BagSnapshotChanged('读取期间背包物品发生变化')
    return first


def added_item_ids(previous: dict[int, tuple[int, int]], current: dict[int, tuple[int, int]]) -> set[int]:
    """Never conflate a reused ID with the previously seen object or configuration."""
    return {item_id for item_id, value in current.items() if previous.get(item_id) != value}
