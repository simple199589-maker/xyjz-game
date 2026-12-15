# -*- coding: utf-8 -*-
"""单件出售草案；结果不确定时停止，禁止自动重发。"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from tools.bag_operations import OutcomeUnknown, _index, read_role
from tools.bag_preview import BagReader, DEFAULT_KEEP
from tools.bag_sell_plan import read_plan


class SaleRejected(RuntimeError):
    """桥明确未派发，或服务端明确拒绝。"""


def prepare_sale_channel(bridge: Any) -> bool:
    """新会话只读取遗留回执，不重发旧出售，也不将它算作本次出售。"""
    try:
        response = json.loads(bridge.sell_one_status())
    except RuntimeError as exc:
        # 当前桥在没有请求时没有 JSON 响应，只返回这一条固定提示。
        if str(exc) == 'sale: no outstanding request or runtime unavailable':
            return False
        raise
    if response.get('state') == 'responded' and isinstance(response.get('success'), bool):
        return True
    if response.get('state') == 'pending':
        raise RuntimeError('上次会话的出售仍在等待回执，本轮未发起新出售')
    raise RuntimeError('上次出售回执状态不可确认，本轮未发起新出售')


def sale_fingerprint(row: dict[str, Any]) -> int:
    value = 14695981039346656037
    for number in [row['config_id'], *(a['id'] for a in row['attributes'])]:
        value = ((value ^ int(number)) * 1099511628211) & 0xffff_ffff_ffff_ffff
    return value


def sell_one(reader: BagReader, scene: int, item_id: int, *, expected_role: str,
             keep: tuple[str, ...] = DEFAULT_KEEP, direct: bool = False, timeout: float = 5.0,
             is_protected: Callable[[dict[str, Any]], bool] | None = None,
             may_dispatch: Callable[[], bool] = lambda: True,
             poll: float = 0.2, clock: Callable[[], float] = time.monotonic,
             sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Send once, require a successful server callback and verify removal."""
    if not expected_role or (not keep and is_protected is None) or int(item_id) <= 0:
        raise ValueError('必须指定角色、保留词条和有效物品 ID')
    role = read_role(reader, scene)
    if role[2] != expected_role:
        raise RuntimeError('当前角色与指定角色不匹配')
    if direct:
        rows = _index(reader.inspect(scene, keep))
        row = rows.get(item_id)
        if not row or row['locked'] or row['matched'] or (is_protected is not None and is_protected(row)):
            raise RuntimeError('目标不存在、已锁定或匹配保留词条')
        current = _index(reader.inspect(scene, keep))
        if current.get(item_id) != row or (is_protected is not None and is_protected(current[item_id])):
            raise RuntimeError('出售目标或保留装备发生变化')
        plan = {'to_lock': [], 'sale_candidates': [row], 'sell_address': 0}
    else:
        plan = read_plan(reader.pm, reader.bridge, scene, reader, keep)
    if plan['to_lock']:
        raise RuntimeError('仍有匹配保留词条的装备未锁定，停止出售')
    matches = [row for row in plan['sale_candidates'] if row['item_id'] == item_id]
    if len(matches) != 1:
        raise RuntimeError('目标物品不在当前可售候选中')
    row = matches[0]
    if read_role(reader, scene) != role:
        raise RuntimeError('当前角色已变化，停止出售')
    if not may_dispatch():
        raise RuntimeError('出售条件已变化，未发起出售')
    try:
        result = json.loads(reader.bridge.sell_one(scene_address=scene, item_address=row['item_address'],
                            ui_address=plan['sell_address'], role_id=role[1], item_id=item_id,
                            snapshot_hash=sale_fingerprint(row)))
        if result.get('state') == 'rejected' and result.get('dispatched') is False and reader.bridge.build_id >= 2026112804:
            raise SaleRejected('游戏未派发出售请求，该装备已跳过')
        if result.get('dispatched') is not True:
            raise RuntimeError('未确认派发')
    except SaleRejected:
        raise
    except Exception as exc:
        raise OutcomeUnknown(f'装备 {item_id} 出售结果未知：{exc}，未重试') from exc
    deadline = clock() + timeout
    acknowledged = False
    last_read_error = None
    while clock() < deadline:
        sleep(poll)
        try:
            if not acknowledged:
                response = json.loads(reader.bridge.sell_one_status())
                if response.get('state') == 'responded':
                    if response.get('success') is not True:
                        raise SaleRejected(f"服务端拒绝出售，错误码 {response.get('error_code')}")
                    acknowledged = True
                elif response.get('state') != 'pending':
                    raise RuntimeError('出售回调状态不可识别')
            if read_role(reader, scene) != role:
                raise RuntimeError('角色已变化')
        except SaleRejected:
            raise
        except Exception as exc:
            raise OutcomeUnknown(f'装备 {item_id} 出售后回调或背包读取未确认：{exc}，未重试') from exc
        try:
            # 拾取与出售并行时，物品列表可能在扫描中变化。只重读确认，
            # 保留已经收到的成功回执，绝不重新派发出售请求。
            current = _index(reader.inspect(scene, keep))
        except Exception as exc:
            last_read_error = exc
            continue
        absent = item_id not in current
        if acknowledged and absent:
            try:
                if read_role(reader, scene) != role:
                    raise RuntimeError('角色已变化')
            except Exception as exc:
                raise OutcomeUnknown(f'装备 {item_id} 出售确认时角色不可确认，未重试') from exc
            return {'item_id': item_id, 'item': row, 'status': 'confirmed_sold',
                    'note': '服务端回调成功，且背包中已观察不到该物品。'}
    detail = f'；最后一次背包读取：{last_read_error}' if last_read_error is not None else ''
    raise OutcomeUnknown(f'装备 {item_id} 出售结果未确认{detail}，未重试')
