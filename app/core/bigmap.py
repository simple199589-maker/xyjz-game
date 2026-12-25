# -*- coding: utf-8 -*-
"""大地图坐标换算：整张图片像素 → 场景坐标。

``BigMapMapping`` 用 MapConfig 的 ui_map_position / scene_position 两个点
建立「整张地图图片像素 → 场景坐标」的线性映射（含逆映射）。

视口坐标（屏幕 → 图片像素）由 :mod:`app.core.bigmap_ui` 从游戏 UI 组件
实时读取，不再需要按地图手工校准。

@author by zb
"""
from __future__ import annotations

from typing import Any

_ROUND = 4


def _float_list(value: Any) -> list[float]:
    try:
        return [float(item) for item in (value or [])]
    except (TypeError, ValueError):
        return []


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _unlerp(a: float, b: float, v: float) -> float | None:
    denom = b - a
    if abs(denom) < 1e-9:
        return None
    return (v - a) / denom


class BigMapMapping:
    """单地图换算器：整张图片像素 ↔ 场景坐标（线性双插值）。"""

    def __init__(
        self,
        *,
        ui_start: list[float],
        ui_end: list[float],
        scene_start: list[float],
        scene_end: list[float],
    ) -> None:
        self._ui_start = _float_list(ui_start)
        self._ui_end = _float_list(ui_end)
        self._scene_start = _float_list(scene_start)
        self._scene_end = _float_list(scene_end)

    def valid(self) -> bool:
        return (
            len(self._ui_start) >= 2
            and len(self._ui_end) >= 2
            and len(self._scene_start) >= 2
            and len(self._scene_end) >= 2
        )

    def image_to_scene(self, px: float, py: float) -> tuple[float, float, float] | None:
        """图片全貌像素 (px, py) → 场景坐标 (x, 0, z)。"""
        if not self.valid():
            return None
        ux0, uy0 = self._ui_start[0], self._ui_start[1]
        ux1, uy1 = self._ui_end[0], self._ui_end[1]
        sx0, sy0 = self._scene_start[0], self._scene_start[1]
        sx1, sy1 = self._scene_end[0], self._scene_end[1]
        tx = _unlerp(ux0, ux1, px)
        ty = _unlerp(uy0, uy1, py)
        if tx is None or ty is None:
            return None
        scene_x = _lerp(sx0, sx1, tx)
        scene_z = _lerp(sy0, sy1, ty)
        return (round(scene_x, _ROUND), 0.0, round(scene_z, _ROUND))

    def scene_to_image(self, sx: float, sz: float) -> tuple[float, float] | None:
        """场景坐标 (sx, sz) → 图片全貌像素 (px, py)。"""
        if not self.valid():
            return None
        ux0, uy0 = self._ui_start[0], self._ui_start[1]
        ux1, uy1 = self._ui_end[0], self._ui_end[1]
        sx0, sy0 = self._scene_start[0], self._scene_start[1]
        sx1, sy1 = self._scene_end[0], self._scene_end[1]
        tx = _unlerp(sx0, sx1, sx)
        ty = _unlerp(sy0, sy1, sz)
        if tx is None or ty is None:
            return None
        return (_lerp(ux0, ux1, tx), _lerp(uy0, uy1, ty))
