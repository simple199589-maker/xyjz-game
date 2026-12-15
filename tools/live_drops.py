# -*- coding: utf-8 -*-
"""读取场景里的地面掉落盒（死亡/掉落背包）归属，供自动拾取判断。

地面盒子是 ``config_type == 4`` 的单位，挂 ``Sining.UDropGroupDataComponent``：
``+104 IsTeam``、``+112 DropBoxes``；每个 ``Sining.DropBox`` 的 ``+80 OwnerId``
是归属者。走近盒子后客户端会自动把东西收进背包，不需要点击。
"""
from __future__ import annotations

from typing import Any

DROP_GROUP_CLASS = "Sining.UDropGroupDataComponent"


def _list_pool(pm: Any, pool: int, limit: int = 64) -> list[int]:
    """兼容旧调用：内部改用公共的 ``list_pool_pointers``。"""
    from tools.il2cpp_lists import list_pool_pointers

    return list_pool_pointers(pm, pool, limit)


def read_drop_group(pm: Any, unit_address: int) -> dict[str, Any] | None:
    """读掉落组的归属；不是掉落组返回 None。

    返回 ``{"is_team": bool, "owners": [unit_id, ...], "items": 件数,
    "expire_at": 过期时间}``。
    """
    if not unit_address or int(unit_address) < 0x10000:
        return None
    from tools.mail_object_reader import _read, _read_i64, _read_ptr
    from tools.task_live_reader import _dictionary_entries, il2cpp_class_name

    try:
        entries = _dictionary_entries(pm, _read_ptr(pm, int(unit_address) + 64))
    except Exception:  # noqa: BLE001 — 组件读不到就当没有掉落组
        return None
    for _key, component in entries:
        try:
            if il2cpp_class_name(pm, _read_ptr(pm, component)) != DROP_GROUP_CLASS:
                continue
        except Exception:  # noqa: BLE001
            continue
        team_raw = _read(pm, component + 104, 1)
        expire_at = _read_i64(pm, component + 96) or 0
        owners: list[int] = []
        items = 0
        for box in _list_pool(pm, _read_ptr(pm, component + 112)):
            if box < 0x10000:
                continue
            owners.append(int(_read_i64(pm, box + 80) or 0))
            items += len(_list_pool(pm, _read_ptr(pm, box + 96)))
        return {"is_team": bool(team_raw and team_raw[0]),
                "owners": owners, "items": items, "expire_at": int(expire_at)}
    return None
