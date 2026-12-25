# -*- coding: utf-8 -*-
"""只读核对贩卖界面与背包装备；不发起出售或锁定。"""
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

from tools.bag_preview import BagReader, DEFAULT_KEEP, _layout, _list_pointers, resolve_scene
from tools.mail_object_reader import _read, _read_i32, _read_i64, _read_ptr
from tools.task_live_reader import _dictionary_entries, _valid_game_scene, find_scene_component


def _same_equipment(first: list[dict[str, Any]], second: list[dict[str, Any]]) -> bool:
    """Compare sale-relevant data, including attributes, across two reads."""
    def snapshot(rows: list[dict[str, Any]]) -> dict[int, tuple[Any, ...]]:
        result = {}
        for row in rows:
            item_id = row['item_id']
            if item_id in result or row['error']:
                raise RuntimeError('装备 ID 重复或词条读取不完整，停止')
            result[item_id] = (row['item_address'], row['config_id'], row['locked'],
                               tuple((attr['id'], attr['name']) for attr in row['attributes']),
                               tuple(row['matched']))
        return result
    return snapshot(first) == snapshot(second)


def build_plan(bag: list[dict[str, Any]], available_ids: list[int]) -> dict[str, Any]:
    """以唯一物品 ID 交叉核对：任何未知、重复或不完整记录禁止操作。"""
    rows = {row['item_id']: row for row in bag}
    if len(rows) != len(bag) or len(available_ids) != len(set(available_ids)):
        raise RuntimeError('物品 ID 重复，不能确定出售范围')
    if any(row['error'] for row in bag):
        raise RuntimeError('装备词条读取不完整，停止')
    if any(item_id not in rows for item_id in available_ids):
        raise RuntimeError('贩卖界面包含未知物品，停止')
    available = [rows[item_id] for item_id in available_ids]
    if any(row['locked'] for row in available):
        raise RuntimeError('贩卖界面包含已锁定装备，停止')
    return {
        'to_keep': [row for row in bag if row['locked'] or row['matched']],
        'to_lock': [row for row in bag if not row['locked'] and row['matched']],
        'sale_candidates': [row for row in available if not row['matched']],
        'available_protected': [row for row in available if row['matched']],
        'note': '只读预览；未锁定、未出售。必须在操作前重新核对。',
    }


def _current_sell_window(pm: Any, scene: int, ui_class: int, sell_class: int) -> tuple[int, int]:
    """Locate the unique live sale window in the current component registry."""
    ui = find_scene_component(pm, scene, 'Sining.UIComponent')
    if (not ui or _read_ptr(pm, ui) != ui_class or _read(pm, ui + 32, 1) != b'\x00'
            or _read_ptr(pm, ui + 56) != scene):
        raise RuntimeError('当前场景 UI 不可读取')
    dialogs = [value for _, value in _dictionary_entries(pm, _read_ptr(pm, ui + 120))
               if _read_ptr(pm, value) == sell_class and _read(pm, value + 32, 1) == b'\x00'
               and _read_ptr(pm, value + 56) == scene and _read_i32(pm, value + 140) == 2]
    if len(dialogs) != 1:
        raise RuntimeError('请打开唯一的背包贩卖窗口')
    return ui, dialogs[0]


def read_plan(pm: Any, bridge: Any, scene: int, reader: BagReader,
              keep: tuple[str, ...] = DEFAULT_KEEP) -> dict[str, Any]:
    ui_class = _layout(bridge, 'Sining.UIComponent', {'<IsDisposed>k__BackingField': 32,
                                                       'scene': 56, 'OpenUIScenesDict': 120})
    sell_class = _layout(bridge, 'Sining.UISellInBulkScene', {'<IsDisposed>k__BackingField': 32,
                         'scene': 56, '<State>k__BackingField': 140, '<SellGoods>k__BackingField': 160})
    ui, sell = _current_sell_window(pm, scene, ui_class, sell_class)
    listing = _read_ptr(pm, sell + 160)
    objects = _list_pointers(pm, listing, 600)
    bag = reader.inspect(scene, keep)
    ids = []
    for item in objects:
        if not item or _read_ptr(pm, item) != reader.classes[0]:
            raise RuntimeError('可售列表中包含不可识别对象')
        item_id = _read_i64(pm, item + 16)
        if item_id is None or item_id <= 0:
            raise RuntimeError('可售装备 ID 不可读取')
        ids.append(item_id)
    verified_bag = reader.inspect(scene, keep)
    if not _same_equipment(bag, verified_bag):
        raise RuntimeError('读取期间装备身份、锁定状态或词条发生变化，停止')
    if (not _valid_game_scene(pm, scene, reader.layout)
            or _current_sell_window(pm, scene, ui_class, sell_class) != (ui, sell)
            or _read_ptr(pm, sell + 160) != listing or _list_pointers(pm, listing, 600) != objects):
        raise RuntimeError('读取时贩卖窗口或场景发生变化')
    if any(_read_ptr(pm, item) != reader.classes[0] or _read_i64(pm, item + 16) != item_id
           for item, item_id in zip(objects, ids)):
        raise RuntimeError('读取时可售物品身份发生变化')
    plan = build_plan(verified_bag, ids)
    plan['sell_address'] = sell
    return plan


def main() -> None:
    parser = argparse.ArgumentParser(description='只读核对背包贩卖装备')
    parser.add_argument('--pid', required=True, type=int)
    parser.add_argument('--keep', nargs='*', default=list(DEFAULT_KEEP))
    args = parser.parse_args()
    import pymem
    from tools._bridge_compat import ensure_bridge_compat
    pm = pymem.Pymem()
    pm.open_process_from_id(args.pid)
    bridge, _ = ensure_bridge_compat(args.pid)
    try:
        reader = BagReader(pm, bridge)
        scene = resolve_scene(pm, reader.layout, local_root(ROOT) / 'runtime' / 'cache' / f'bag_scene_{args.pid}.json')
        print(json.dumps(read_plan(pm, bridge, scene, reader, tuple(args.keep)), ensure_ascii=False, indent=2))
    finally:
        bridge.close()
        pm.close_process()


if __name__ == '__main__':
    main()
