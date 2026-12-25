# -*- coding: utf-8 -*-
"""装备保护：逐件锁定并等待客户端状态回读。"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from tools.bag_preview import BagReader, DEFAULT_KEEP, _layout
from tools.mail_object_reader import _read, _read_i64, _read_ptr, read_utf16_string
from tools.task_live_reader import _valid_game_scene, find_scene_component


class OutcomeUnknown(RuntimeError):
    """请求可能已发出，不能自动重试。"""


def read_role(reader: BagReader, scene: int) -> tuple[int, int, str]:
    """Identify the current hero from a verified scene, failing closed."""
    pm = reader.pm
    if not _valid_game_scene(pm, scene, reader.layout):
        raise RuntimeError('当前场景不可用')
    hero = _read_ptr(pm, scene + 104)
    identity = _read_i64(pm, hero + 16)
    name = read_utf16_string(pm, _read_ptr(pm, hero + 112))
    if (_read_ptr(pm, hero) != reader.layout.unit_class or _read_ptr(pm, hero + 56) != scene
            or _read(pm, hero + 32, 1) != b'\x00' or not identity or identity <= 0 or not name):
        raise RuntimeError('当前角色身份不可确认')
    return hero, identity, name


def check_remote_repair_map(reader: BagReader, scene: int) -> None:
    """Require the current map to explicitly permit portable repair."""
    component_class = _layout(reader.bridge, 'Sining.MapSceneComponent',
                              {'<CurrMapConfig>k__BackingField': 80})
    config_class = _layout(reader.bridge, 'Sining.MapConfig',
                           {'<IsAllowLongDistanceRepair>k__BackingField': 359})
    if not _valid_game_scene(reader.pm, scene, reader.layout):
        raise RuntimeError('当前场景不可用')
    component = find_scene_component(reader.pm, scene, 'Sining.MapSceneComponent')
    config = _read_ptr(reader.pm, component + 80) if component else 0
    if (_read_ptr(reader.pm, component) != component_class or not config
            or _read_ptr(reader.pm, config) != config_class
            or _read(reader.pm, config + 359, 1) != b'\x01'):
        raise RuntimeError('当前地图未明确允许随身修理')
    if (not _valid_game_scene(reader.pm, scene, reader.layout)
            or _read_ptr(reader.pm, component + 80) != config):
        raise RuntimeError('读取期间地图发生变化')


def _index(rows: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    result = {int(row['item_id']): row for row in rows}
    if len(result) != len(rows) or any(row['error'] for row in rows):
        raise RuntimeError('装备 ID 重复或词条读取不完整，停止操作')
    return result


def lock_one_direct(reader: BagReader, scene: int, item_id: int, *, expected_role: str,
                    keep: tuple[str, ...] | None = None,
                    is_protected: Callable[[dict[str, Any]], bool] | None = None,
                    may_dispatch: Callable[[], bool] = lambda: True,
                    timeout: float = 10.0, poll: float = 0.2,
                    clock: Callable[[], float] = time.monotonic,
                    sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Send once and require both a successful server response and local readback."""
    if not expected_role or item_id <= 0:
        raise ValueError('必须指定角色和装备 ID')
    role = read_role(reader, scene)
    if role[2] != expected_role:
        raise RuntimeError('当前角色与指定角色不匹配')
    row = _index(reader.inspect(scene, keep) if keep is not None else reader.inspect(scene)).get(item_id)
    if not row or row['locked']:
        raise RuntimeError('装备不存在或已锁定')
    if is_protected is not None and not is_protected(row):
        raise RuntimeError('装备不再匹配保留条件')
    if is_protected is None and keep is not None and not row['matched']:
        raise RuntimeError('装备不再匹配保留词条')
    current = _index(reader.inspect(scene, keep) if keep is not None else reader.inspect(scene)).get(item_id)
    if read_role(reader, scene) != role or current != row:
        raise RuntimeError('调用前角色或装备发生变化')
    if not may_dispatch():
        raise RuntimeError('自动保障已停止，未发起锁定')
    try:
        sent = json.loads(reader.bridge.bag_lock_direct(
            scene_address=scene, item_address=row['item_address'], item_id=item_id, role_id=role[1]))
    except Exception as exc:
        raise OutcomeUnknown('直接锁定请求结果未知；未重试') from exc
    if sent.get('state') != 'dispatched':
        raise OutcomeUnknown('直接锁定请求未确认派发；未重试')
    deadline = clock() + timeout
    while clock() < deadline:
        sleep(poll)
        try:
            response = json.loads(reader.bridge.bag_lock_direct_status())
        except Exception as exc:
            raise OutcomeUnknown('读取锁定响应失败；未重试') from exc
        if response.get('state') == 'pending':
            continue
        if response.get('state') != 'responded':
            raise OutcomeUnknown('锁定响应不明确；未重试')
        if response.get('success') is not True:
            raise RuntimeError(f"服务端拒绝锁定，错误码：{response.get('error_code')}")
        if response.get('synced') is not True:
            raise OutcomeUnknown('服务端成功，但客户端状态未同步；未重试')
        try:
            if read_role(reader, scene) != role:
                raise OutcomeUnknown('服务端成功，但角色已变化；未重试')
            updated = _index(reader.inspect(scene)).get(item_id)
        except OutcomeUnknown:
            raise
        except Exception as exc:
            raise OutcomeUnknown('服务端成功，但回读失败；未重试') from exc
        if not updated or updated['config_id'] != row['config_id'] or not updated['locked']:
            raise OutcomeUnknown('服务端成功，但回读未确认锁定；未重试')
        return {'item_id': item_id, 'name': updated['name'], 'locked': True,
                'error_code': response.get('error_code')}
    raise OutcomeUnknown('等待服务端响应超时；未重试，可稍后只查询响应')


def lock_protected_direct(reader: BagReader, scene: int, keep: tuple[str, ...] = DEFAULT_KEEP,
                          *, expected_role: str) -> list[int]:
    """Lock each matching item through the verified direct callback, stopping on any error."""
    if not keep or not expected_role:
        raise ValueError('必须指定角色和至少一个保留词条')
    role = read_role(reader, scene)
    if role[2] != expected_role:
        raise RuntimeError('当前角色与指定角色不匹配')
    initial = _index(reader.inspect(scene, keep))
    targets = [key for key, row in initial.items() if row['matched'] and not row['locked']]
    confirmed: list[int] = []
    for item_id in targets:
        if read_role(reader, scene) != role:
            raise RuntimeError('当前角色已变化，停止操作')
        current = _index(reader.inspect(scene, keep)).get(item_id)
        if current is None or current['config_id'] != initial[item_id]['config_id']:
            raise RuntimeError('目标装备已变化，停止操作')
        if current['locked']:
            continue
        if not current['matched']:
            raise RuntimeError('目标装备词条已变化，停止操作')
        lock_one_direct(reader, scene, item_id, expected_role=expected_role, keep=keep)
        confirmed.append(item_id)
    return confirmed


def lock_protected(reader: BagReader, scene: int, keep: tuple[str, ...] = DEFAULT_KEEP,
                   *, expected_role: str, timeout: float = 5.0, poll: float = 0.2,
                   clock: Callable[[], float] = time.monotonic,
                   sleep: Callable[[float], None] = time.sleep) -> list[int]:
    """锁住匹配词条的装备；每次请求前重读，结果不明立即停止。"""
    if not keep:
        raise ValueError('至少选择一个保留词条')
    if not expected_role:
        raise ValueError('必须指定角色名称')
    role = read_role(reader, scene)
    if role[2] != expected_role:
        raise RuntimeError('当前角色与指定角色不匹配')
    initial = _index(reader.inspect(scene, keep))
    targets = [key for key, row in initial.items() if row['matched'] and not row['locked']]
    confirmed: list[int] = []
    for item_id in targets:
        if read_role(reader, scene) != role:
            raise RuntimeError('当前角色已变化，停止操作')
        current = _index(reader.inspect(scene, keep)).get(item_id)
        if current is None:
            raise RuntimeError(f'装备 {item_id} 已不在背包，停止操作')
        if current['locked']:
            continue
        if not current['matched'] or current['config_id'] != initial[item_id]['config_id']:
            raise RuntimeError(f'装备 {item_id} 的词条或身份已变化，停止操作')
        if read_role(reader, scene) != role:
            raise RuntimeError('当前角色已变化，停止操作')
        try:
            result = json.loads(reader.bridge.bag_lock(scene_address=scene,
                                item_address=current['item_address'], item_id=item_id,
                                role_id=role[1]))
        except Exception as exc:
            raise OutcomeUnknown(f'装备 {item_id} 锁定结果未知，未重试') from exc
        if result.get('dispatched') is not True:
            raise OutcomeUnknown(f'装备 {item_id} 锁定未确认派发，未重试')
        deadline = clock() + timeout
        while clock() < deadline:
            sleep(poll)
            try:
                if read_role(reader, scene) != role:
                    raise RuntimeError('当前角色已变化')
                updated = _index(reader.inspect(scene, keep)).get(item_id)
            except Exception as exc:
                raise OutcomeUnknown(f'装备 {item_id} 锁定后读取失败，未重试') from exc
            if updated is None:
                raise OutcomeUnknown(f'装备 {item_id} 锁定后消失，未重试')
            if updated['config_id'] != current['config_id']:
                raise OutcomeUnknown(f'装备 {item_id} 锁定后身份变化，未重试')
            if updated['locked']:
                confirmed.append(item_id)
                break
        else:
            raise OutcomeUnknown(f'装备 {item_id} 锁定未获确认，未重试')
    return confirmed
