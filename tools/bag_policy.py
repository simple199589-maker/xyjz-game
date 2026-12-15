# -*- coding: utf-8 -*-
"""用户保留规则：附加词条、名称关键词、品质任一命中即保留。"""
from __future__ import annotations
from typing import Any
from tools.trading_bank import QUALITY_NAMES


def protection_reasons(row: dict[str, Any], names: tuple[str, ...] = (),
                       qualities: tuple[int, ...] = ()) -> list[str]:
    reasons = [f'附加词条：{name}' for name in row.get('matched', ())]
    item_name = row.get('name', '')
    reasons.extend(f'名称：{name}' for name in names if name in item_name)
    quality = row.get('quality')
    if qualities and (not isinstance(quality, int) or quality not in QUALITY_NAMES or quality == 0):
        raise RuntimeError('装备品质不可确认，停止操作')
    if quality in qualities:
        reasons.append(f'品质：{QUALITY_NAMES[quality]}')
    return reasons
