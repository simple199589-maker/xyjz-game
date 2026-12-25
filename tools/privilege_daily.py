# -*- coding: utf-8 -*-
"""特权卡每日领取的配置和只读状态，不依赖商城窗口。

商城特权页使用 VipConfig 的第 2 组（高级、季度）。该组为排队生效，
只有 MonthlyCardActiveConfigId 对应的卡可以领取；两种卡均使用 Vip2
领取标记。依据客户端 VipConfigData.EndInit / 特权页 RefreshTimeTips。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from tools.collection_points import _decode_msg, _entries
from tools.mail_object_reader import _read, _read_i32, _read_ptr
from tools.npc_dialog_config import _resolve_config
from tools.task_live_reader import find_scene_component


@dataclass(frozen=True)
class PrivilegeCard:
    config_id: int
    name: str
    slot: int


def load_privilege_cards() -> list[PrivilegeCard]:
    path = _resolve_config(None, "VipConfigData.bytes")
    if path is None:
        raise RuntimeError("未找到特权卡配置")
    cards = []
    for entry in _entries(path.read_bytes()):
        fields = list(_decode_msg(entry, 0, len(entry)))
        ints = {f: int(v) for f, w, v in fields if w == 0}
        if ints.get(16) != 2:
            continue
        if ints.get(17) != 1 or ints.get(1) not in (103, 104):
            raise RuntimeError("特权卡配置变化，请重新核对领取接口")
        name = next((v.decode("utf-8") for f, w, v in fields if f == 2 and w == 2), "")
        if not name:
            raise RuntimeError("特权卡配置缺少名称")
        cards.append(PrivilegeCard(ints[1], name, 2))
    if {card.config_id for card in cards} != {103, 104} or len(cards) != 2:
        raise RuntimeError("高级及季度特权配置不完整")
    return sorted(cards, key=lambda card: card.config_id)


class PrivilegeStateReader:
    def __init__(self, pm: Any, bridge: Any, scene: int) -> None:
        self.pm, self.scene = pm, scene
        reflected = json.loads(bridge.reflect_class("Sining.SkinMallComponent"))
        self.class_address = int(str(reflected["class_address"]), 0)
        fields = {f["name"]: f for f in reflected.get("fields", []) if not f.get("static")}

        def offset(name: str, kind: str) -> int:
            field = fields.get(f"<{name}>k__BackingField", {})
            value = field.get("offset")
            if (field.get("type") != kind or isinstance(value, bool)
                    or not isinstance(value, int) or not 80 <= value <= 4096):
                raise RuntimeError("特权卡状态布局变化，停止领取")
            return value

        self.active_offset = offset("MonthlyCardActiveConfigId", "System.Int32")
        self.gotten_offsets = {
            slot: offset(f"MonthlyCardVip{slot}_Gotten", "System.Boolean") for slot in (1, 2)
        }

    def read(self) -> tuple[int, dict[int, bool]]:
        # 每次重找当前场景组件，避免更新过程中继续读取已经替换的对象。
        component = find_scene_component(self.pm, self.scene, "Sining.SkinMallComponent")
        if not component or _read_ptr(self.pm, component) != self.class_address:
            raise RuntimeError("特权卡状态未就绪")
        active = _read_i32(self.pm, component + self.active_offset)
        if active not in (0, 101, 102, 103, 104):
            raise RuntimeError("特权卡生效状态不可读取")
        gotten = {}
        for slot, offset in self.gotten_offsets.items():
            state = _read(self.pm, component + offset, 1)
            if state not in (b"\x00", b"\x01"):
                raise RuntimeError("特权卡领取状态不可读取")
            gotten[slot] = state == b"\x01"
        return active, gotten
