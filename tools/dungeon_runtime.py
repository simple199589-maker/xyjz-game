"""只读副本面板：核对已击杀数与游戏显示的剩余怪物数量。"""
from __future__ import annotations

import json
import re
import math
import struct
from typing import Any

from tools.mail_object_reader import _read, _read_i32, _read_i64, _read_managed_string, _read_ptr
from tools.task_live_reader import _dictionary_entries, find_scene_component


class DungeonRuntime:
    def __init__(self, pm: Any, bridge: Any) -> None:
        self.pm = pm
        self.bridge = bridge
        self.layouts: dict[str, dict] = {}

    def layout(self, name: str) -> dict:
        if name not in self.layouts:
            data = json.loads(self.bridge.reflect_class(name))
            self.layouts[name] = {"class": int(data["class_address"], 0),
                                  **{f["name"]: int(f["offset"]) for f in data["fields"] if not f.get("static")}}
        return self.layouts[name]

    def validate(self, address: int, name: str) -> dict:
        layout = self.layout(name)
        if not address or _read_ptr(self.pm, address) != layout["class"]:
            raise RuntimeError(f"副本面板对象已变化：{name}")
        return layout

    def minimap_monsters(self, scene: int, component: int,
                         configs: set[int]) -> dict[int, tuple[float, float]]:
        """只取本场景指定怪物的同步标记；图标是寻路线索，不是存活或击杀证明。"""
        if not component or not configs:
            return {}
        pm = self.pm
        units = self.validate(component, "Sining.UnitComponent")
        if (_read_ptr(pm, component + units["scene"]) != scene
                or _read(pm, component + units["<IsDisposed>k__BackingField"], 1) != b"\x00"):
            return {}
        address = component + units["UnitMiniMapInfos"]
        table = _read_ptr(pm, address)
        entries = _dictionary_entries(pm, table) if table else []
        if not entries or len(entries) > 128:
            return {}
        info = self.layout("Sining.UnitMiniMapInfo")
        result = {}
        for uid, obj in entries:
            if (not uid or _read_ptr(pm, obj) != info["class"]
                    or _read_i32(pm, obj + info["<UnitConfigId>k__BackingField"]) not in configs
                    or _read_ptr(pm, obj + info["scene"]) != scene
                    or _read(pm, obj + info["<IsDisposed>k__BackingField"], 1) != b"\x00"):
                continue
            raw = _read(pm, obj + info["<UnitPosition>k__BackingField"], 8)
            if not raw or len(raw) != 8 or _read_i64(pm, obj + info["<UnitId>k__BackingField"]) != uid:
                continue
            x, z = struct.unpack("<ff", raw)
            if math.isfinite(x) and math.isfinite(z):
                result[uid] = (x, z)
        return result if _read_ptr(pm, address) == table and _read_ptr(pm, component + units["scene"]) == scene else {}

    def read(self, scene: int, map_id: int) -> dict[str, int | None]:
        pm = self.pm
        map_obj = find_scene_component(pm, scene, "Sining.MapSceneDataComponent")
        ml = self.validate(map_obj, "Sining.MapSceneDataComponent")
        if _read_i32(pm, map_obj + ml["mapConfigId"]) != map_id:
            raise RuntimeError("副本地图已变化，等待重读剩余数量")
        ui_component = find_scene_component(pm, scene, "Sining.UIComponent")
        cl = self.validate(ui_component, "Sining.UIComponent")
        ul = self.layout("Sining.UIGameMainReplicaScene")
        candidates = [obj for _, obj in _dictionary_entries(pm, _read_ptr(pm, ui_component + cl["OpenUIScenesDict"]))
                      if _read_ptr(pm, obj) == ul["class"]]
        if len(candidates) != 1:
            raise RuntimeError("未找到唯一的副本统计面板")
        ui = candidates[0]
        if (_read_ptr(pm, ui + ul["scene"]) != scene
                or _read(pm, ui + ul["<IsDisposed>k__BackingField"], 1) != b"\x00"):
            raise RuntimeError("副本面板与统计数据不属于当前场景")
        # 场景注册表可能仍指向上一次已销毁的统计对象；与退出处理器一样，
        # 以当前打开的副本 UI 持有的对象为准，而不是注册表中的第一个同类对象。
        info = _read_ptr(pm, ui + ul["<ReplicaInfoComponent>k__BackingField"])
        il = None
        killed = total = None
        try:
            il = self.validate(info, "Sining.ReplicaInfoComponent")
        except (RuntimeError, OSError):
            il = None
        if il is not None and _read(pm, info + il["<IsDisposed>k__BackingField"], 1) == b"\x00":
            if _read_ptr(pm, info + il["scene"]) != scene:
                raise RuntimeError("副本统计对象不属于当前场景")
            # MonsterCount 是已击杀数，不能当作剩余数。
            killed = _read_i32(pm, info + il["<MonsterCount>k__BackingField"])
            total = _read_i32(pm, info + il["<MonsterMaxCount>k__BackingField"])
        root = _read_ptr(pm, ui + ul["<UIRoot>k__BackingField"])
        rl = self.validate(root, "UI_c_UIReplicaMain")
        panel = _read_ptr(pm, root + rl["m_c_landongScene"])
        pl = self.validate(panel, "UI_c_landongScene")
        if (_read(pm, panel + pl["_visible"], 1) != b"\x01"
                or _read(pm, panel + pl["_internalVisible"], 1) != b"\x01"
                or _read(pm, panel + pl["_disposed"], 1) != b"\x00"):
            raise RuntimeError("剩余怪物数量面板当前未显示")
        text = _read_ptr(pm, panel + pl["m_text_count"])
        tl = self.validate(text, "FairyGUI.GTextField")
        template = _read_managed_string(pm, _read_ptr(pm, text + tl["_text"]))
        variables = dict((_read_managed_string(pm, key), _read_managed_string(pm, value))
                         for key, value in _dictionary_entries(pm, _read_ptr(pm, text + tl["_templateVars"])))
        if re.fullmatch(r"\{key(?:=[^}]*)?\}\s*/\s*\{value(?:=[^}]*)?\}", template.strip()):
            left, maximum = variables.get("key", ""), variables.get("value", "")
        elif match := re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", template):
            left, maximum = match.groups()
        else:
            raise RuntimeError("未识别的剩余怪物数量显示格式")
        if not re.fullmatch(r"\d+", left) or not re.fullmatch(r"\d+", maximum):
            raise RuntimeError("剩余怪物数量尚未初始化")
        remaining, display_total = int(left), int(maximum)
        if not (0 < display_total <= 100000 and remaining <= display_total):
            raise RuntimeError("游戏面板剩余怪物数量无效")
        if total is not None and not (0 < total <= 100000 and 0 <= killed <= total
                                      and display_total == total and remaining == total - killed):
            raise RuntimeError("游戏面板剩余数量与副本统计不一致，等待重读")
        # 读取中途变动时不使用混合帧，更不能据此退本。
        if ((il is not None and total is not None and (
                killed != _read_i32(pm, info + il["<MonsterCount>k__BackingField"])
                or total != _read_i32(pm, info + il["<MonsterMaxCount>k__BackingField"])
                or _read_ptr(pm, ui + ul["<ReplicaInfoComponent>k__BackingField"]) != info
                or _read(pm, info + il["<IsDisposed>k__BackingField"], 1) != b"\x00"))
                or _read_i32(pm, map_obj + ml["mapConfigId"]) != map_id
                or _read(pm, ui + ul["<IsDisposed>k__BackingField"], 1) != b"\x00"):
            raise RuntimeError("副本数量或地图正在变化，等待重读")
        return {"remaining": remaining, "total": total if total is not None else display_total, "killed": killed,
                "ui_address": ui, "info_address": info}
