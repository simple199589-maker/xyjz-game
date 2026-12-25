# -*- coding: utf-8 -*-
"""正式面板与 dev 面板共用的移速主线。

- 读取/写入统一走运行时反射 ``HeroMoveControlManager.MoveSpeed``，
  不依赖会随客户端版本失效的 WSP 静态 MoveSpeed 指针链。
- 保存当前未加速速度，开启加速时固定本轮恢复值。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any


@dataclass
class SpeedBaseline:
    """原始移速基线，由调用方决定何时允许更新。"""

    walk: float | None = None

    def learn(self, native: float) -> None:
        """记录当前有效移速；加速保持期间不得调用。"""
        try:
            value = float(native)
        except (TypeError, ValueError):
            return
        if not math.isfinite(value) or value <= 0:
            return
        self.walk = value

    def restore_target(self) -> float | None:
        return float(self.walk) if self.walk is not None else None

    def state_note(self) -> str:
        return "基线未学习" if self.walk is None else f"原始={self.walk:g}"


def read_current_speed(pm: Any, bridge: Any, *, move_binding: Any = None) -> dict[str, Any]:
    """反射读取当前 MoveSpeed（失败时抛 RuntimeError，不退回 WSP 链）。"""
    from tools.live_movement import read_hero_move_speed

    return read_hero_move_speed(pm, bridge, move_binding=move_binding)


def apply_move_speed(pm: Any, bridge: Any, target: float, *, move_binding: Any = None) -> dict[str, Any]:
    """反射写入 MoveSpeed 并回读；正式与 dev 面板共用。"""
    from tools.live_movement import set_hero_move_speed

    return set_hero_move_speed(pm, bridge, target, move_binding=move_binding)


__all__ = [
    "SpeedBaseline",
    "apply_move_speed",
    "read_current_speed",
]
