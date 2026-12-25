# -*- coding: utf-8 -*-
"""游戏快捷键配置，按动作统一校验并持久化。"""
import json
from pathlib import Path

from common.paths import local_root

PATH = local_root(Path(__file__).resolve().parents[2]) / "runtime" / "reports" / "hotkeys.json"
LABELS = {"panel": "显示或隐藏面板", "forward": "向前传送", "speed": "速度开关",
          "range_farm": "范围挂机开关（停用原地挂机）",
          "pk_toggle": "锁人开关", "pk_list": "在名单内切换锁人目标",
          "pk_free": "切换到附近任意玩家（含名单外）",
          "pk_cancel": "清掉当前选中（按 Tab 重新锁定）"}
SPECIAL = {"TAB": 0x09, "DEL": 0x2e, "DELETE": 0x2e, "SPACE": 0x20, "ESC": 0x1b, "ESCAPE": 0x1b}

def defaults(toggle_key=0x7b):
    return {"panel": "F12" if toggle_key == 0x7b else "DEL", "forward": "SHIFT+W",
            "speed": "SHIFT+T", "range_farm": "SHIFT+G", "pk_toggle": "SHIFT+S", "pk_list": "TAB",
            "pk_free": "SHIFT+TAB", "pk_cancel": "ESC"}

def parse(value):
    parts = [x.strip().upper() for x in str(value).split("+")]
    if not parts or any(not x for x in parts):
        raise ValueError("快捷键不能为空")
    modifiers = parts[:-1]
    if any(x not in ("SHIFT", "CTRL", "ALT") for x in modifiers) or len(set(modifiers)) != len(modifiers):
        raise ValueError("修饰键仅支持 Ctrl、Alt、Shift，且不能重复")
    key = parts[-1]
    if len(key) == 1 and key.isascii() and key.isalnum():
        vk = ord(key)
    elif key in SPECIAL:
        vk = SPECIAL[key]
    elif key.startswith("F") and key[1:].isdigit() and 1 <= int(key[1:]) <= 12:
        vk = 0x70 + int(key[1:]) - 1
    else:
        raise ValueError("按键支持字母、数字、F1-F12、Tab、Del、Space、Esc")
    return vk, tuple(x for x in ("CTRL", "ALT", "SHIFT") if x in modifiers)

def format_keypress(vk, state):
    """把 Windows/Tk 按键事件转换为配置格式；单独按修饰键不修改设置。"""
    if 0x41 <= vk <= 0x5a or 0x30 <= vk <= 0x39:
        key = chr(vk)
    elif 0x70 <= vk <= 0x7b:
        key = f"F{vk - 0x70 + 1}"
    else:
        key = {9: "TAB", 0x2e: "DEL", 0x20: "SPACE", 0x1b: "ESC"}.get(vk)
    if key is None:
        return None
    modifiers = [name for name, bit in (("CTRL", 0x0004), ("ALT", 0x0008), ("SHIFT", 0x0001)) if state & bit]
    return "+".join((*modifiers, key))

def validate(config):
    result = {}
    seen = set()
    for action in LABELS:
        vk, mods = parse(config[action])
        combo = (vk, mods)
        if combo in seen:
            raise ValueError("快捷键不能重复")
        seen.add(combo)
        key = ("DEL" if vk == 0x2e else "TAB" if vk == 9 else "SPACE" if vk == 32
               else "ESC" if vk == 0x1b else f"F{vk - 0x70 + 1}" if 0x70 <= vk <= 0x7b else chr(vk))
        result[action] = "+".join((*mods, key))
    return result

def load(toggle_key=0x7b):
    base = defaults(toggle_key)
    try:
        data = json.loads(PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            base.update({k: v for k, v in data.items() if k in base})
            if "range_farm" not in data:
                # 旧配置可能已经自定义了 Shift+G；迁移时保留原来的动作。
                used = {parse(value) for key, value in base.items() if key != "range_farm"}
                if parse(base["range_farm"]) in used:
                    base["range_farm"] = next(
                        key for key in ("CTRL+SHIFT+G", *(f"CTRL+SHIFT+F{i}" for i in range(1, 13)))
                        if parse(key) not in used
                    )
        return validate(base)
    except (OSError, ValueError, TypeError, KeyError):
        return defaults(toggle_key)

def save(config):
    result = validate(config)
    PATH.parent.mkdir(parents=True, exist_ok=True)
    PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result
