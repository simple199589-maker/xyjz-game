# -*- coding: utf-8 -*-
"""只读读取玩家间的交易会话 ``Sining.DealComponent``。

字段偏移由实机反射确认（2026-12-15，Game.Hotfix.dll）：

- +80 MyDealGoods / +88 HeDealGoods：``ListPool<Sining.Item>``
- +104 UnitID / +112 Name：交易对象
- +128 HeConfirm / +129 MyConfirm / +130 HeLock / +131 MyLock
- +132 DealType（TradeSessionState）/ +136 RequestState（TradeRequestState）
- +140 State（TradeState）

物品 ``Sining.Item``：Id +16、ConfigId +84、Count +88、IsBind +156。
枚举成员数值反射读不到，这里按客户端声明顺序取值；实机日志会打印原始值，
首次交易后据此核对（见 ``REQUEST_STATE_*`` / ``SESSION_STATE_*``）。
"""
from __future__ import annotations

from typing import Any

DEAL_COMPONENT_CLASS = "Sining.DealComponent"

# TradeRequestState
REQUEST_STATE_NONE = 0
REQUEST_STATE_REQUEST = 1
REQUEST_STATE_ACCEPT = 2
REQUEST_STATE_REFUSE = 3
REQUEST_STATE_CANCEL = 4
REQUEST_STATE_TIMEOUT = 5
REQUEST_STATE_START_SESSION = 6
REQUEST_STATE_REQUEST_STATE = 7

# TradeSessionState
SESSION_STATE_NONE = 0
SESSION_STATE_LOCK = 1
SESSION_STATE_UNLOCK = 2
SESSION_STATE_CONFIRM = 3
SESSION_STATE_CANCEL_CONFIRM = 4
SESSION_STATE_CANCEL = 5
SESSION_STATE_COMPLETE = 6
SESSION_STATE_TIMEOUT = 7

# TradeState
TRADE_STATE_NONE = 0
TRADE_STATE_REQUEST = 1
TRADE_STATE_SESSION = 2
TRADE_STATE_COMPLETE = 3

# 九州通宝：400021=绑定、400022=非绑定。
CURRENCY_CONFIG_IDS = frozenset({400021, 400022})


def is_currency(config_id: int) -> bool:
    return int(config_id or 0) in CURRENCY_CONFIG_IDS


def _read_items(pm: Any, pool: int) -> list[dict[str, Any]]:
    """读一侧交易物品：``item_id/config_id/count/is_bind``。"""
    from tools.il2cpp_lists import list_pool_pointers
    from tools.mail_object_reader import _read, _read_i32, _read_i64

    items: list[dict[str, Any]] = []
    for address in list_pool_pointers(pm, pool):
        if address < 0x10000:
            continue
        item_id = _read_i64(pm, address + 16)
        config_id = _read_i32(pm, address + 84)
        count = _read_i32(pm, address + 88)
        if item_id is None or config_id is None or count is None:
            continue
        bind = _read(pm, address + 156, 1)
        items.append({"item_id": int(item_id), "config_id": int(config_id),
                      "count": int(count), "is_bind": bool(bind and bind[0])})
    return items


def read_deal(pm: Any, scene: int) -> dict[str, Any] | None:
    """读当前交易会话；没有交易组件时返回 None。"""
    if not scene or int(scene) < 0x10000:
        return None
    from tools.mail_object_reader import _read, _read_i32, _read_i64, _read_ptr
    from tools.task_live_reader import find_scene_component

    component = find_scene_component(pm, int(scene), DEAL_COMPONENT_CLASS)
    if not component:
        return None
    my_goods = _read_ptr(pm, component + 80)
    he_goods = _read_ptr(pm, component + 88)

    def _bool(offset: int) -> bool:
        raw = _read(pm, component + offset, 1)
        return bool(raw and raw[0])

    return {
        "component": component,
        "unit_id": int(_read_i64(pm, component + 104) or 0),
        "name": _read_name(pm, _read_ptr(pm, component + 112)),
        "tax": int(_read_i64(pm, component + 96) or 0),
        "time_handler": int(_read_i64(pm, component + 120) or 0),
        "he_confirm": _bool(128),
        "my_confirm": _bool(129),
        "he_lock": _bool(130),
        "my_lock": _bool(131),
        "deal_type": int(_read_i32(pm, component + 132) or 0),
        "request_state": int(_read_i32(pm, component + 136) or 0),
        "state": int(_read_i32(pm, component + 140) or 0),
        "my_goods": _read_items(pm, my_goods),
        "he_goods": _read_items(pm, he_goods),
    }


def _read_name(pm: Any, pointer: int) -> str:
    if not pointer or pointer < 0x10000:
        return ""
    from tools.mail_object_reader import _read_managed_string
    try:
        return str(_read_managed_string(pm, pointer) or "").strip()
    except Exception:  # noqa: BLE001 — 名字读不到不影响对账
        return ""


def deal_in_session(deal: dict[str, Any]) -> bool:
    """是否已经进入交易会话（不是"收到请求"阶段）。

    ``TradeState`` 的枚举数值反射读不到，所以不只依赖 ``state``：
    会话状态非 None、双方有物品、或已经锁定/确认，都算会话中。
    """
    return bool(
        int(deal.get("state") or 0) == TRADE_STATE_SESSION
        or int(deal.get("deal_type") or 0) != SESSION_STATE_NONE
        or deal.get("my_goods") or deal.get("he_goods")
        or deal.get("my_lock") or deal.get("he_lock")
        or deal.get("my_confirm") or deal.get("he_confirm"))


def trade_signature(deal: dict[str, Any]) -> tuple[tuple[int, int], ...]:
    """对方物品指纹：他增加/取回任何一格都会变化。

    只取 ``HeDealGoods``：我方通宝可能被服务端拆堆/合并，算进来会误判成
    "对方改了东西"而反复解锁。
    """
    return tuple(sorted((int(item["config_id"]), int(item["count"]))
                        for item in deal.get("he_goods") or []))


def goods_total(items: list[dict[str, Any]], config_ids: frozenset[int] | set[int]) -> int:
    return sum(int(item["count"]) for item in items
               if int(item["config_id"]) in config_ids)


def currency_total(deal: dict[str, Any]) -> int:
    """我方已放入的通宝数量。"""
    return goods_total(deal.get("my_goods") or [], CURRENCY_CONFIG_IDS)
