# -*- coding: utf-8 -*-
"""从本机客户端配置读取战令使者兑换清单（只读）。"""
from __future__ import annotations

from tools.collection_points import _decode_msg, _entries
from tools.npc_dialog_config import _resolve_config

SHOP_ID = 10033


def load_battle_catalog() -> list[dict]:
    synthesis = _resolve_config(None, "ItemSynthesisData.bytes")
    item_config = _resolve_config(None, "ItemConfigData.bytes")
    if not synthesis or not item_config:
        raise FileNotFoundError("未找到客户端兑换或道具配置")
    rows = []
    for entry in _entries(synthesis.read_bytes()):
        fields = list(_decode_msg(entry, 0, len(entry)))
        ints = {field: int(value) for field, wire, value in fields if wire == 0}
        if ints.get(12) != SHOP_ID or ints.get(11) != 661:
            continue
        if not all(ints.get(field, 0) > 0 for field in (1, 2, 3, 4, 6, 7)):
            raise ValueError("战令兑换配置不完整，无法展示")
        reset = next((value.decode("utf-8") for field, wire, value in fields if field == 13 and wire == 2), "")
        rows.append({"id": ints[1], "item_id": ints[2], "item_count": ints[3],
                     "currency_id": ints[4], "order": ints.get(5, 0),
                     "limit": ints[6], "cost": ints[7], "reset": reset})
    ids = {row["item_id"] for row in rows} | {row["currency_id"] for row in rows}
    names = {}
    for entry in _entries(item_config.read_bytes()):
        fields = list(_decode_msg(entry, 0, len(entry)))
        item_id = next((int(v) for f, w, v in fields if f == 1 and w == 0), 0)
        if item_id in ids:
            names[item_id] = next((v.decode("utf-8") for f, w, v in fields if f == 5 and w == 2), "")
    if not rows or any(not names.get(row["item_id"]) or not names.get(row["currency_id"]) for row in rows):
        raise ValueError("战令券商品名称不完整，请检查客户端配置")
    for row in rows:
        row["name"] = names[row["item_id"]]
        row["currency"] = names[row["currency_id"]]
    return sorted(rows, key=lambda row: (row["order"], row["id"]))
