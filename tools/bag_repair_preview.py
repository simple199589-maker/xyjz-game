# -*- coding: utf-8 -*-
"""读取随身修理所需的角色、地图、金锤及已穿装备；不发请求。"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.paths import local_root

from tools.bag_operations import check_remote_repair_map, read_role
from tools.bag_preview import BagReader, _layout, _list_pointers, resolve_scene
from tools.mail_object_reader import _read, _read_i32, _read_i64, _read_ptr
from tools.task_live_reader import _dictionary_entries, find_scene_component

HAMMER_CONFIG_ID = 416042


def assess_repair(before: dict, after: dict) -> str:
    """Compare two snapshots after one dispatched request; never request a retry."""
    if (before['role'], before['role_id']) != (after['role'], after['role_id']):
        return 'unknown'
    old = {x['item_id']: x for x in before['equipped']}
    new = {x['item_id']: x for x in after['equipped']}
    if (not old or len(old) != len(before['equipped']) or len(new) != len(after['equipped'])
            or old.keys() != new.keys()):
        return 'unknown'
    if any((old[k]['config_id'], old[k]['maximum']) !=
           (new[k]['config_id'], new[k]['maximum']) for k in old):
        return 'unknown'
    if (before['hammer_count'] - after['hammer_count'] == 1
            and any(x['durability'] < x['maximum'] for x in old.values())
            and all(x['durability'] == x['maximum'] for x in new.values())):
        return 'observed_repaired'
    if before['hammer_count'] == after['hammer_count'] and all(
            old[k]['durability'] == new[k]['durability'] for k in old):
        return 'pending'
    return 'unknown'


def repair_fingerprint(snapshot: dict) -> int:
    """Match the native game-thread check over ordered equipped items and hammer count."""
    value = 14695981039346656037
    for row in snapshot['equipped']:
        for field in ('item_id', 'config_id', 'durability', 'maximum'):
            value = ((value ^ int(row[field])) * 1099511628211) & 0xffff_ffff_ffff_ffff
    return ((value ^ int(snapshot['hammer_count'])) * 1099511628211) & 0xffff_ffff_ffff_ffff


def dispatch_repair(reader: BagReader, scene: int, snapshot: dict) -> None:
    result = json.loads(reader.bridge.repair_all(scene_address=scene, role_id=snapshot['role_id'],
                                                  snapshot_hash=repair_fingerprint(snapshot)))
    if result.get('dispatched') is not True:
        raise RuntimeError('修理未确认派发')


def repair_snapshot(reader: BagReader, scene: int, expected_role: str) -> dict:
    pm = reader.pm
    role = read_role(reader, scene)
    if not expected_role or role[2] != expected_role:
        raise RuntimeError('当前角色与指定角色不匹配')
    check_remote_repair_map(reader, scene)
    item_class = _layout(reader.bridge, 'Sining.Item', {
        '<ConfigId>k__BackingField': 84, '<Count>k__BackingField': 88,
        '<Durable>k__BackingField': 148, '<MaxDurable>k__BackingField': 152,
    })
    component = find_scene_component(pm, scene, 'Sining.ContainerComponent')
    entries = _dictionary_entries(pm, _read_ptr(pm, component + 88)) if component else []
    selected = {key: value for key, value in entries if key in (1, 2)}
    if len(selected) != 2 or sum(key in (1, 2) for key, _ in entries) != 2:
        raise RuntimeError('背包或装备容器不可确认')
    listings = {key: _read_ptr(pm, container + 96) for key, container in selected.items()}
    objects = {key: _list_pointers(pm, listing, 600) for key, listing in listings.items()}
    equipped, hammers, ids = [], [], set()
    for container_type in (1, 2):
        for item in objects[container_type]:
            if not item:
                continue
            if (_read_ptr(pm, item) != item_class or _read_ptr(pm, item + 56) != scene
                    or _read(pm, item + 80, 1) != bytes([container_type])):
                raise RuntimeError('容器内物品身份不可确认')
            item_id, config_id = _read_i64(pm, item + 16), _read_i32(pm, item + 84)
            if not item_id or item_id <= 0 or item_id in ids or config_id is None:
                raise RuntimeError('物品 ID 不可读取或重复')
            ids.add(item_id)
            if container_type == 1 and config_id == HAMMER_CONFIG_ID:
                count = _read_i32(pm, item + 88)
                if count is None or count <= 0:
                    raise RuntimeError('金锤数量不可确认')
                hammers.append({'item_id': item_id, 'count': count})
            if container_type == 2:
                durability, maximum = _read_i32(pm, item + 148), _read_i32(pm, item + 152)
                if not _read_ptr(pm, item + 104) or durability is None or maximum is None or not 0 <= durability <= maximum or maximum <= 0:
                    raise RuntimeError('穿戴装备或耐久不可确认')
                equipped.append({'item_id': item_id, 'config_id': config_id,
                                 'durability': durability, 'maximum': maximum})
    if (read_role(reader, scene) != role or
            any(_read_ptr(pm, selected[k] + 96) != listings[k] or
                _list_pointers(pm, listings[k], 600) != objects[k] for k in (1, 2))):
        raise RuntimeError('读取期间角色或容器发生变化')
    return {'role': role[2], 'role_id': role[1], 'hammer_count': sum(x['count'] for x in hammers),
            'hammers': hammers, 'equipped': equipped}


class RepairCancelled(RuntimeError):
    """The caller cancelled before sending the repair request."""


def repair_once(reader: BagReader, scene: int, expected_role: str,
                dispatch: Callable[[int, dict], None], *, timeout: float = 5.0,
                poll: float = 0.2, clock: Callable[[], float] = time.monotonic,
                sleep: Callable[[float], None] = time.sleep) -> dict:
    """Run a supplied backend once and read back; unknown outcomes are never retried.

    The dispatch backend is supplied by the caller; cancellation before
    dispatch is distinguished from an unknown result after a request.
    """
    from tools.bag_operations import OutcomeUnknown
    before = repair_snapshot(reader, scene, expected_role)
    if not before['hammers'] or not before['equipped']:
        raise RuntimeError('缺少金锤或已穿装备，未发起修理')
    if not any(x['durability'] < x['maximum'] for x in before['equipped']):
        raise RuntimeError('装备耐久已满，未发起修理')
    if repair_snapshot(reader, scene, expected_role) != before:
        raise RuntimeError('修理前角色、金锤或装备状态变化，未发起修理')
    try:
        dispatch(scene, before)
    except RepairCancelled:
        raise
    except Exception as exc:
        raise OutcomeUnknown('修理请求结果未知，未重试') from exc
    deadline = clock() + timeout
    while clock() < deadline:
        sleep(poll)
        try:
            after = repair_snapshot(reader, scene, expected_role)
            state = assess_repair(before, after)
        except Exception as exc:
            raise OutcomeUnknown('修理后读取失败，未重试') from exc
        if state == 'observed_repaired':
            return after
        if state == 'unknown':
            raise OutcomeUnknown('修理后状态变化不完整，未重试')
    raise OutcomeUnknown('修理结果未确认，未重试')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pid', required=True, type=int)
    parser.add_argument('--role', required=True)
    parser.add_argument('--execute', action='store_true', help='尝试修理全部已穿装备；默认只预览')
    args = parser.parse_args()
    import pymem
    from tools._bridge_compat import ensure_bridge_compat
    pm, bridge = pymem.Pymem(), None
    try:
        pm.open_process_from_id(args.pid)
        bridge, _ = ensure_bridge_compat(args.pid)
        reader = BagReader(pm, bridge)
        scene = resolve_scene(pm, reader.layout, local_root(ROOT) / 'runtime' / 'cache' / f'bag_scene_{args.pid}.json')
        snapshot = repair_snapshot(reader, scene, args.role)
        print(json.dumps(snapshot, ensure_ascii=False, indent=2), flush=True)
        if args.execute:
            after = repair_once(reader, scene, args.role,
                                lambda current_scene, current: dispatch_repair(reader, current_scene, current))
            print(json.dumps({'status': 'observed_repaired', 'after': after}, ensure_ascii=False))
    finally:
        if bridge:
            bridge.close()
        pm.close_process()


if __name__ == '__main__':
    main()
