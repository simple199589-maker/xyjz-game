# -*- coding: utf-8 -*-
"""通用 il2cpp 容器读取：``ListPool<T>`` 的元素地址列表。

游戏里 ``Sining.ListPool<T>`` 没有公开布局，实测常见三种排布：
``(数组 +0x10, 数量 +0x18)``、``(+0x18, +0x20)``、``(+0x20, +0x28)``。
统一在这里做，掉落盒、交易物品等容器共用。
"""
from __future__ import annotations

import struct
from typing import Any


def list_pool_pointers(pm: Any, pool: int, limit: int = 64) -> list[int]:
    """返回 ``ListPool`` 里各元素的对象地址；布局不符时返回空列表。"""
    if not pool or pool < 0x10000:
        return []
    from tools.mail_object_reader import _read, _read_i32, _read_ptr
    from tools.task_live_reader import _array_length

    for items_offset, size_offset in ((0x10, 0x18), (0x18, 0x20), (0x20, 0x28)):
        items = _read_ptr(pm, pool + items_offset)
        size = _read_i32(pm, pool + size_offset)
        length = _array_length(pm, items) if items else 0
        if not items or size is None or not 0 <= size <= length <= limit:
            continue
        raw = _read(pm, items + 0x20, size * 8) if size else b""
        if raw is None or len(raw) != size * 8:
            continue
        return [struct.unpack_from("<Q", raw, index * 8)[0] for index in range(size)]
    return []
