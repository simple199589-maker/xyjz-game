# -*- coding: utf-8 -*-
"""Read remote-operation catalogs from the client configuration."""
from tools.collection_points import _decode_msg, _entries
from tools.npc_dialog_config import _resolve_config


def _rows(name):
    path = _resolve_config(None, name)
    if not path:
        raise FileNotFoundError(f"未找到客户端配置：{name}")
    for entry in _entries(path.read_bytes()):
        yield list(_decode_msg(entry, 0, len(entry)))


def _ints(fields):
    return {f: int(v) for f, wire, v in fields if wire == 0}


def load_remote_catalog(kind):
    if kind not in ("grocery", "gem", "books"):
        raise ValueError("未知商品类型")
    titles = {}
    for fields in _rows("SynthesisTitleConfigData.bytes"):
        values = _ints(fields)
        titles[values.get(1)] = next((v.decode("utf-8") for f, w, v in fields if f == 2 and w == 2), "")
    result = []
    if kind == "grocery":
        for fields in _rows("ShopConfigData.bytes"):
            v = _ints(fields)
            if v.get(2) in (9004, 9104) and v.get(6) == 1:
                result.append(dict(id=v[1], item_id=v[3], count=v.get(4, 1),
                                   category="无双城杂货店" if v[2] == 9004 else "清河村杂货店", shop_id=v[2],
                                   material_id=0, cost=0, order=v.get(8, 0)))
    else:
        shop_id = 10020 if kind == "gem" else 10001
        for fields in _rows("ItemSynthesisData.bytes"):
            v = _ints(fields)
            if v.get(12) != shop_id:
                continue
            category = v.get(11, 0)
            title_id = category + 100 if 1 <= category <= 9 else category
            result.append(dict(id=v[1], item_id=v[2], count=v.get(3, 1),
                               category=titles.get(title_id) or f"分类 {category}",
                               material_id=v.get(4, 0), cost=v.get(7, 0),
                               order=v.get(5, 0), limit=v.get(6, 0)))
    needed = {r["item_id"] for r in result} | {r["material_id"] for r in result if r["material_id"]}
    names = {}
    for fields in _rows("ItemConfigData.bytes"):
        item_id = _ints(fields).get(1)
        if item_id in needed:
            names[item_id] = next((v.decode("utf-8") for f, w, v in fields if f == 5 and w == 2), "")
    for row in result:
        row["name"] = names.get(row["item_id"]) or f"道具 {row['item_id']}"
        row["material"] = names.get(row["material_id"]) or (f"道具 {row['material_id']}" if row["material_id"] else "")
    return sorted(result, key=lambda r: (r["category"], r["order"], r["id"]))
