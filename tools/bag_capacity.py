# -*- coding: utf-8 -*-
"""Read the current bag's occupied and unlocked slots without changing it."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.paths import local_root

from tools.bag_preview import BagReader, _layout, _list_pointers, resolve_scene
from tools.mail_object_reader import _read, _read_i32, _read_ptr
from tools.task_live_reader import _dictionary_entries, _valid_game_scene, find_scene_component


def read_bag_capacity(reader: BagReader, scene: int) -> dict[str, int]:
    pm = reader.pm
    container_class = _layout(reader.bridge, 'Sining.ItemContainer', {
        '<IsDisposed>k__BackingField': 32, 'scene': 56,
        '<ContainerType>k__BackingField': 80, '<Capacity>k__BackingField': 84,
        '<CellCount>k__BackingField': 88, 'Items': 96,
    })

    def snapshot() -> tuple[int, int, int, tuple[int, ...]]:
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
        capacity, cells = _read_i32(pm, bag + 84), _read_i32(pm, bag + 88)
        items = tuple(_list_pointers(pm, _read_ptr(pm, bag + 96), 600))
        if (capacity is None or cells is None or not 0 < cells <= capacity <= 600
                or len(items) > cells or any(not item for item in items)
                or len(set(items)) != len(items)):
            raise RuntimeError('背包格数或物品列表无效')
        return bag, capacity, cells, items

    first = snapshot()
    if snapshot() != first:
        raise RuntimeError('读取期间背包发生变化')
    _, capacity, cells, items = first
    return {'occupied': len(items), 'unlocked': cells, 'maximum': capacity, 'free': cells - len(items)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pid', type=int, required=True)
    args = parser.parse_args()
    import pymem
    from tools._bridge_compat import ensure_bridge_compat
    pm, bridge = pymem.Pymem(), None
    try:
        pm.open_process_from_id(args.pid)
        bridge, _ = ensure_bridge_compat(args.pid)
        reader = BagReader(pm, bridge)
        scene = resolve_scene(pm, reader.layout, local_root(ROOT) / 'runtime' / 'cache' / f'bag_scene_{args.pid}.json')
        print(json.dumps(read_bag_capacity(reader, scene), ensure_ascii=False))
    finally:
        if bridge:
            bridge.close()
        pm.close_process()


if __name__ == '__main__':
    main()
