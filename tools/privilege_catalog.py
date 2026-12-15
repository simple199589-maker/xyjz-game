# -*- coding: utf-8 -*-
"""从客户端配置只读加载点券积分兑换商品。"""
from tools.collection_points import _decode_msg, _entries
from tools.npc_dialog_config import _resolve_config


def load_privilege_catalog() -> list[dict]:
    synthesis = _resolve_config(None, "ItemSynthesisData.bytes")
    items = _resolve_config(None, "ItemConfigData.bytes")
    if not synthesis or not items:
        raise FileNotFoundError("未找到客户端兑换或道具配置")
    rows = []
    for entry in _entries(synthesis.read_bytes()):
        fields = list(_decode_msg(entry, 0, len(entry)))
        values = {f: int(v) for f, w, v in fields if w == 0}
        if values.get(12) != 10024 or values.get(4) != 403009:
            continue
        if not all(values.get(f, 0) > 0 for f in (1, 2, 3, 4, 6, 7)):
            raise ValueError("积分券兑换配置不完整")
        reset = next((v.decode("utf-8") for f, w, v in fields if f == 13 and w == 2), "")
        rows.append({"id": values[1], "item_id": values[2], "item_count": values[3],
                     "currency_id": values[4], "order": values.get(5, 0),
                     "limit": values[6], "cost": values[7], "reset": reset,
                     "category": values.get(11, 0)})
    ids = {r["item_id"] for r in rows} | {403009}
    names = {}
    for entry in _entries(items.read_bytes()):
        fields = list(_decode_msg(entry, 0, len(entry)))
        item_id = next((int(v) for f, w, v in fields if f == 1 and w == 0), 0)
        if item_id in ids:
            names[item_id] = next((v.decode("utf-8") for f, w, v in fields if f == 5 and w == 2), "")
    if not rows or any(not names.get(i) for i in ids):
        raise ValueError("积分券商品名称不完整")
    for row in rows:
        row["name"], row["currency"] = names[row["item_id"]], names[403009]
    return sorted(rows, key=lambda row: (row["category"], row["order"], row["id"]))
