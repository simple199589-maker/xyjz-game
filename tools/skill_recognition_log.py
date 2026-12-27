"""Readable identification of recognized skill geometry for combat logs."""
from __future__ import annotations

import re
from typing import Any

_KNOWN_NUMBERS = {512132: 1, 512133: 2, 512134: 3,
                  690122: 1, 690123: 2, 690124: 3,
                  521162: 1, 521163: 2, 521164: 3,
                  513132: 1, 513133: 2, 513134: 3}
_SHAPES = {"circle": "圆形", "rect": "矩形", "fan": "扇形"}


def skill_recognition(zone: dict[str, Any], source: str) -> str:
    try:
        skill_id = int(zone.get("skill_id") or 0)
    except (ValueError, TypeError):
        skill_id = 0
    shape = _SHAPES.get(str(zone.get("shape") or "").lower(), "未知")
    number = _KNOWN_NUMBERS.get(skill_id)
    if number is None and skill_id:
        match = re.search(r"技能\s*([1-9一二三四五六七八九])", str(zone.get("label") or ""))
        if match:
            number = match.group(1)
    tag = f"{number}号技能" if number else "未知"
    system_id = (f"{skill_id}（技能组推测）" if skill_id and zone.get("fallback")
                 else str(skill_id) if skill_id else "未知")
    label = str(zone.get("label") or "未知")
    return (f"技能识别：形状={shape}，我方编号={tag}，系统编号={system_id}，"
            f"名称={label}，来源={source}")
