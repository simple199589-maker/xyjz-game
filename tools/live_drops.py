# -*- coding: utf-8 -*-
"""读取场景里的地面掉落盒（死亡/掉落背包）归属，供自动拾取判断。

地面盒子是 ``config_type == 4`` 的单位，挂 ``Sining.UDropGroupDataComponent``：
``+104 IsTeam``、``+112 DropBoxes``；每个 ``Sining.DropBox`` 的 ``+80 OwnerId``
是归属者。靠近后需要触发拾取动作，直接调用游戏拾取函数或按 F 才会进包。
"""
from __future__ import annotations

import math
from typing import Any

DROP_GROUP_CLASS = "Sining.UDropGroupDataComponent"


def pickup_approach(position: Any, zones: list[dict[str, Any]],
                    reach: float) -> tuple[float, float] | None:
    """禁行圈限制角色落脚，不限制拾取。盒子在圈边时，沿半径向外找拾取点。"""
    if not position or len(position) < 3:
        return None
    x, z = float(position[0]), float(position[2])
    if not math.isfinite(x) or not math.isfinite(z):
        return None
    for zone in zones:
        dx, dz = x - zone["x"], z - zone["z"]
        distance = math.hypot(dx, dz)
        depth = zone["radius"] - distance
        if depth < 0:
            continue
        if depth >= reach or distance < 1e-6:
            return None
        # 在拾取余量和离圈余量之间取中点，避免落在任意一条边界上。
        offset = (depth + reach) / (2 * distance)
        target = (x + dx * offset, z + dz * offset)
        if any(math.hypot(target[0] - other["x"], target[1] - other["z"]) <= other["radius"]
               for other in zones):
            return None
        return target
    return x, z


def _list_pool(pm: Any, pool: int, limit: int = 64) -> list[int]:
    """兼容旧调用：内部改用公共的 ``list_pool_pointers``。"""
    from tools.il2cpp_lists import list_pool_pointers

    return list_pool_pointers(pm, pool, limit)


def read_drop_group(pm: Any, unit_address: int, trace: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """读掉落组的归属；不是掉落组返回 None。

    返回 ``{"is_team": bool, "owners": [unit_id, ...], "items": 件数,
    "expire_at": 过期时间}``。

    ``trace`` 仅用于诊断：记录读取到的组件类名和归属原始值，
    避免读取失败时只剩一个无法解释的 ``None``。
    """
    if trace is not None:
        trace.update(stage="start", components=[], entry_count=0)
    if not unit_address or int(unit_address) < 0x10000:
        if trace is not None:
            trace.update(stage="skip", reason="invalid-unit-address", unit_address=unit_address)
        return None
    from tools.mail_object_reader import _read, _read_i64, _read_ptr
    from tools.task_live_reader import _dictionary_entries, il2cpp_class_name

    try:
        dictionary = _read_ptr(pm, int(unit_address) + 64)
        entries = _dictionary_entries(pm, dictionary)
    except Exception as exc:  # noqa: BLE001 — 组件读不到就当没有掉落组
        if trace is not None:
            trace.update(stage="error", reason="component-dictionary-read", error=repr(exc))
        return None
    if trace is not None:
        trace.update(entry_count=len(entries))
    for _key, component in entries:
        try:
            class_name = il2cpp_class_name(pm, _read_ptr(pm, component))
            if trace is not None:
                trace["components"].append({"address": hex(int(component)), "class": class_name})
            if class_name != DROP_GROUP_CLASS:
                continue
        except Exception as exc:  # noqa: BLE001
            if trace is not None:
                trace["components"].append({"address": hex(int(component)), "error": repr(exc)})
            continue
        team_raw = _read(pm, component + 104, 1)
        expire_at = _read_i64(pm, component + 96) or 0
        owners: list[int] = []
        items = 0
        boxes = _list_pool(pm, _read_ptr(pm, component + 112))
        for box in boxes:
            if box < 0x10000:
                continue
            owner = int(_read_i64(pm, box + 80) or 0)
            owners.append(owner)
            items += len(_list_pool(pm, _read_ptr(pm, box + 96)))
        info = {"is_team": bool(team_raw and team_raw[0]),
                "owners": owners, "items": items, "expire_at": int(expire_at)}
        if trace is not None:
            trace.update(stage="found", component_address=hex(int(component)),
                         team_raw=bool(team_raw and team_raw[0]),
                         box_addresses=[hex(int(box)) for box in boxes],
                         owners=owners, items=items, expire_at=int(expire_at))
        return info
    if trace is not None:
        trace.update(stage="not-found", reason="no-drop-group-component")
    return None
