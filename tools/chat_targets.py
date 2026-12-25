"""Resolve private recipients from the owning character's chat snapshot."""
from __future__ import annotations


def private_target(rows, to: str, own_name: str, own_id: int) -> tuple[int, str]:
    target = str(to or "").strip()
    if target.isdigit():
        if int(target) <= 0 or int(target) == own_id:
            raise ValueError("私聊对象 ID 无效")
        return int(target), target
    incoming = [(ident, unit, name) for ident, unit, name, _text in rows
                if unit > 0 and unit != own_id and name and name != own_name]
    if target:
        matches = {unit for _ident, unit, name in incoming if name == target}
        if len(matches) != 1:
            raise ValueError(f"没有与“{target}”的唯一私聊会话：请先在游戏里私聊一次，或改用对方 unit_id")
        return matches.pop(), target
    if not incoming:
        raise ValueError("当前角色没有可回复的私聊；用“发私聊 对方名字 内容”指定对象")
    latest = max(ident for ident, _unit, _name in incoming)
    matches = {(unit, name) for ident, unit, name in incoming if ident == latest}
    if len(matches) != 1:
        raise ValueError("最近私聊对象不唯一；用“发私聊 对方名字 内容”指定对象")
    return matches.pop()
