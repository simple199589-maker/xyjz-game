# -*- coding: utf-8 -*-
"""大地图 UI 组件读取：屏幕坐标 → 地图图片像素（滚动自适应）。

旧实现用「游戏窗口 × 固定比例 + 两点校准」猜图片区域，缩放/滚动一变就错。
这里直接读游戏自己的 FairyGUI 组件：

  1. 从 ``FairyGUI.GRoot._inst`` 沿 UI 树定位 ``z_UIMap.UI_c_worldMap`` 实例
     （名字 ``c_worldMap``），再取其中的地图图片子组件；
  2. 沿 ``parent`` 链累加位置与缩放，直到 ``GRoot``，得到图片视口在
     物理屏幕上的真实矩形（与全局鼠标钩子的坐标一致）；
  3. 用 ``ScrollPane`` 的滚动偏移把视口坐标换算回整张图片的像素坐标。

地图滚动只改变 ``ScrollPane`` 偏移，不需要重新校准。所有读取都是只读的。

@author by zb
"""
from __future__ import annotations

import json
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.winutil import client_rect, find_window_for_pid
from tools.mail_object_reader import (
    _read_i32,
    _read_ptr,
    remember_object,
)

from common.paths import local_root

# 大地图实例地址单独缓存：会话的地址缓存条目会被整条覆盖，不能共用。
_BIGMAP_CACHE_PATH = local_root(Path(__file__).resolve().parents[2]) / "runtime" / "captures" / "xyjz_bigmap_cache.json"
_BIGMAP_CACHE_LOCK = threading.Lock()


def _load_bigmap_cache() -> dict[str, Any]:
    try:
        data = json.loads(_BIGMAP_CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_bigmap_cache(data: dict[str, Any]) -> None:
    try:
        _BIGMAP_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _BIGMAP_CACHE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(_BIGMAP_CACHE_PATH)
    except OSError:
        pass

WORLD_MAP_CLASS = "z_UIMap.UI_c_worldMap"
WORLD_MAP_INSTANCE_NAME = "c_worldMap"
MAP_ICON_CLASS_HINT = "worldMapIcon"
MAP_CONTENT_HINT = "miniMapIcon"

# FairyGUI GObject / GComponent 字段偏移（2026-11 构建实测；反射成功时以反射为准）。
_OFF_NAME = 32
_OFF_PARENT = 112
_OFF_SCALE_X = 184
_OFF_SCALE_Y = 188
_OFF_WIDTH = 380
_OFF_HEIGHT = 384
_OFF_DISPOSED = 404
_OFF_SCROLL_PANE = 448
_OFF_CHILDREN = 456

# FairyGUI ScrollPane 字段偏移。
_OFF_PANE_X_POS = 84
_OFF_PANE_Y_POS = 88
_OFF_PANE_OWNER = 248

_MAX_CHAIN = 16
_MAX_CHILDREN = 512
# UI 树遍历预算：正常界面几千个节点，通常几十毫秒走完；上限只防异常 UI。
_GROOT_BUDGET_SECONDS = 1.5
_GROOT_MAX_NODES = 20000
_POINTER_LIMIT = 0x0000_8000_0000_0000


@dataclass(frozen=True)
class BigMapViewport:
    """大地图视口的几何信息（组件单位 + 屏幕换算比例）。"""

    screen_left: float
    screen_top: float
    screen_scale_x: float
    screen_scale_y: float
    view_width: float
    view_height: float
    image_left: float
    image_top: float
    image_scale_x: float
    image_scale_y: float
    image_width: float
    image_height: float
    scroll_x: float = 0.0
    scroll_y: float = 0.0
    # 地图内容可点区域（视口内坐标）；为 0 时退回整个视口。
    hit_left: float = 0.0
    hit_top: float = 0.0
    hit_width: float = 0.0
    hit_height: float = 0.0

    def screen_to_view(self, sx: float, sy: float) -> tuple[float, float] | None:
        """屏幕坐标 → 地图内容区内坐标（不含滚动）；不在可点区域返回 None。"""
        if self.screen_scale_x <= 0.0 or self.screen_scale_y <= 0.0:
            return None
        vx = (float(sx) - self.screen_left) / self.screen_scale_x
        vy = (float(sy) - self.screen_top) / self.screen_scale_y
        left = self.hit_left if self.hit_width > 0.0 else 0.0
        top = self.hit_top if self.hit_height > 0.0 else 0.0
        width = self.hit_width if self.hit_width > 0.0 else self.view_width
        height = self.hit_height if self.hit_height > 0.0 else self.view_height
        if not (left <= vx <= left + width and top <= vy <= top + height):
            return None
        return vx, vy

    def screen_to_image(self, sx: float, sy: float) -> tuple[float, float] | None:
        """屏幕坐标 → 整张地图图片的像素坐标；不在地图图片内返回 None。"""
        view = self.screen_to_view(sx, sy)
        if view is None or self.image_scale_x <= 0.0 or self.image_scale_y <= 0.0:
            return None
        vx, vy = view
        # 图片被 ScrollPane 向上/向左平移后才落在视口里，这里把偏移加回来。
        ix = (vx - self.image_left + self.scroll_x) / self.image_scale_x
        iy = (vy - self.image_top + self.scroll_y) / self.image_scale_y
        if not (0.0 <= ix <= self.image_width and 0.0 <= iy <= self.image_height):
            return None
        return ix, iy

    def image_to_screen(self, ix: float, iy: float) -> tuple[float, float] | None:
        """Invert the viewport conversion, including scroll and clipping."""
        if (self.screen_scale_x <= 0 or self.screen_scale_y <= 0
                or self.image_scale_x <= 0 or self.image_scale_y <= 0
                or not (0 <= ix <= self.image_width and 0 <= iy <= self.image_height)):
            return None
        vx = self.image_left + ix * self.image_scale_x - self.scroll_x
        vy = self.image_top + iy * self.image_scale_y - self.scroll_y
        sx = self.screen_left + vx * self.screen_scale_x
        sy = self.screen_top + vy * self.screen_scale_y
        return (sx, sy) if self.screen_to_view(sx, sy) is not None else None


def _read_bytes(pm: Any, address: int, size: int) -> bytes | None:
    if address < 0x10000 or size <= 0:
        return None
    try:
        raw = bytes(pm.read_bytes(int(address), int(size)))
    except Exception:
        return None
    return raw if len(raw) == size else None


def _read_f32(pm: Any, address: int) -> float | None:
    raw = _read_bytes(pm, address, 4)
    return struct.unpack("<f", raw)[0] if raw else None


def _read_bool(pm: Any, address: int) -> bool | None:
    raw = _read_bytes(pm, address, 1)
    return bool(raw[0]) if raw else None


def _read_string(pm: Any, pointer: int) -> str:
    """读 IL2CPP System.String（长度在 +0x10，UTF-16 字符在 +0x14）。"""
    if not 0x10000 <= int(pointer) < _POINTER_LIMIT:
        return ""
    length = _read_i32(pm, pointer + 0x10)
    if length is None or not 0 <= length <= 256:
        return ""
    raw = _read_bytes(pm, pointer + 0x14, length * 2)
    if raw is None:
        return ""
    return raw.decode("utf-16le", "replace")


def _read_cstring(pm: Any, pointer: int, limit: int = 120) -> str:
    """读 IL2CPP 元数据里的 C 字符串（类名/命名空间）。"""
    if not 0x10000 <= int(pointer) < _POINTER_LIMIT:
        return ""
    raw = _read_bytes(pm, pointer, limit)
    if raw is None:
        return ""
    try:
        text = raw.split(b"\0", 1)[0].decode("ascii")
    except UnicodeDecodeError:
        return ""
    return text if text.isprintable() else ""


def _class_identity(pm: Any, address: int) -> tuple[str, str]:
    """返回托管对象的 (命名空间, 类名)。"""
    klass = _read_ptr(pm, address)
    if klass < 0x10000:
        return "", ""
    return (
        _read_cstring(pm, _read_ptr(pm, klass + 0x18)),
        _read_cstring(pm, _read_ptr(pm, klass + 0x10)),
    )


@dataclass(frozen=True)
class _NodeRect:
    left: float
    top: float
    width: float
    height: float
    scale_x: float
    scale_y: float


class BigMapUIReader:
    """按进程缓存的大地图组件读取器（只读，线程内串行使用）。"""

    def __init__(self, pm: Any, bridge: Any) -> None:
        self._pm = pm
        self._bridge = bridge
        self._lock = threading.RLock()
        self._class_address = 0
        self._offsets: dict[str, int] | None = None
        self._instance = 0
        self._image = 0
        self._ready = False
        self.last_error = ""
        self._cache_base = 0
        self._groot_static = 0
        self._groot_class = 0

    @property
    def process_id(self) -> int:
        return int(getattr(self._pm, "process_id", 0) or 0)

    @property
    def ready(self) -> bool:
        """上一次读取视口是否成功（双击瞬移的前置条件）。"""
        return bool(self._instance) and self._ready

    # ── 缓存控制 ──────────────────────────────────────────────

    def invalidate(self) -> None:
        """丢弃缓存的实例地址，下次读取时重新定位（切图/重开大地图后调用）。"""
        with self._lock:
            self._instance = 0
            self._image = 0
            self._ready = False
            self.last_error = ""

    # ── 地址持久化（跨进程复用）────────────────────────────────

    def _game_base(self) -> int:
        if self._cache_base:
            return self._cache_base
        try:
            self._cache_base = int(self._bridge.ping().game_assembly_base)
        except Exception:  # noqa: BLE001
            return 0
        return self._cache_base

    def _cache_key(self) -> str:
        base = self._game_base()
        return f"{self.process_id}:0x{base:X}" if base else ""

    def _load_cached_instance(self) -> int:
        key = self._cache_key()
        if not key:
            return 0
        with _BIGMAP_CACHE_LOCK:
            entry = _load_bigmap_cache().get(key)
        if not isinstance(entry, dict):
            return 0
        return int(entry.get("instance") or 0)

    def _store_cached_instance(self, instance: int) -> None:
        """单独存一份大地图实例地址。

        不能复用会话的地址缓存：正式会话每秒刷新自己的条目会整条覆盖，
        大地图地址会被顺手抹掉。
        """
        key = self._cache_key()
        if not key or not instance:
            return
        with _BIGMAP_CACHE_LOCK:
            data = _load_bigmap_cache()
            if int((data.get(key) or {}).get("instance") or 0) == int(instance):
                return
            data[key] = {"instance": int(instance), "saved_at": time.time()}
            if len(data) > 40:
                ordered = sorted(
                    data.items(),
                    key=lambda item: float((item[1] or {}).get("saved_at") or 0),
                    reverse=True,
                )
                data = dict(ordered[:20])
            _save_bigmap_cache(data)

    # ── 公开读取 ──────────────────────────────────────────────

    def viewport(self) -> BigMapViewport | None:
        """返回当前大地图视口几何；未找到组件时返回 None 并写入 last_error。"""
        with self._lock:
            self.last_error = ""
            self._ready = False
            instance = self._locate()
            if not instance:
                return None
            geometry = self._screen_geometry(instance)
            if geometry is None:
                self.last_error = "大地图父级变换读取失败"
                return None
            screen_left, screen_top, scale_x, scale_y = geometry
            width = _read_f32(self._pm, instance + self._offset("_width", _OFF_WIDTH)) or 0.0
            height = _read_f32(self._pm, instance + self._offset("_height", _OFF_HEIGHT)) or 0.0
            if width <= 1.0 or height <= 1.0 or scale_x <= 0.0 or scale_y <= 0.0:
                self.last_error = "大地图视口尺寸异常"
                return None
            image = self._image_component(instance)
            if not image:
                self.last_error = "未找到大地图图片组件"
                return None
            image_rect = self._node_rect(image)
            if image_rect is None or image_rect.width <= 1.0 or image_rect.height <= 1.0:
                self.last_error = "大地图图片尺寸异常"
                return None
            source_width, source_height = self._image_source_size(image, image_rect)
            scroll_x, scroll_y = self._scroll_offset(instance)
            hit_left, hit_top, hit_width, hit_height = self._content_rect(instance)
            viewport = BigMapViewport(
                screen_left=screen_left,
                screen_top=screen_top,
                screen_scale_x=scale_x,
                screen_scale_y=scale_y,
                view_width=width,
                view_height=height,
                image_left=image_rect.left,
                image_top=image_rect.top,
                # 组件可能被缩放显示；地图配置里的 ui_map 坐标始终以纹理像素为准。
                image_scale_x=image_rect.scale_x * image_rect.width / source_width,
                image_scale_y=image_rect.scale_y * image_rect.height / source_height,
                image_width=source_width,
                image_height=source_height,
                scroll_x=scroll_x,
                scroll_y=scroll_y,
                hit_left=hit_left,
                hit_top=hit_top,
                hit_width=hit_width,
                hit_height=hit_height,
            )
            self._ready = True
            return viewport

    def scene_map_viewport(self, *, allow_scan: bool = True) -> BigMapViewport | None:
        """Read the current scene map's actual scroll pane and image bounds.

        The scene map is a sibling of c_worldMap, with its own scroll pane.
        Its icon positions use the loader's local coordinates directly.
        """
        with self._lock:
            self.last_error = ""
            self._ready = False
            if not allow_scan and not self._instance:
                self.last_error = "大地图尚未识别，请点击重新识别地图后重试"
                return None
            instance = self._locate(allow_scan=allow_scan)
            if not instance:
                return None
            parent = _read_ptr(self._pm, instance + self._offset("parent", _OFF_PARENT))
            for node in self._children(parent):
                if _class_identity(self._pm, node)[1] != "UI_c_miniMapIcon":
                    continue
                if not self._visible(node):
                    continue
                geometry = self._screen_geometry(node)
                rect = self._node_rect(node)
                image = next((child for child in self._children(node)
                              if _read_string(self._pm, _read_ptr(self._pm, child + self._offset("name", _OFF_NAME))) == "loader_icon1"), 0)
                image_rect = self._node_rect(image) if image else None
                if not geometry or not rect or not image_rect or min(rect.width, rect.height, image_rect.width, image_rect.height) <= 1:
                    continue
                scroll_x, scroll_y = self._scroll_offset(node)
                self._ready = True
                return BigMapViewport(
                    screen_left=geometry[0], screen_top=geometry[1],
                    screen_scale_x=geometry[2], screen_scale_y=geometry[3],
                    view_width=rect.width, view_height=rect.height,
                    image_left=image_rect.left, image_top=image_rect.top,
                    image_scale_x=image_rect.scale_x, image_scale_y=image_rect.scale_y,
                    image_width=image_rect.width, image_height=image_rect.height,
                    scroll_x=scroll_x, scroll_y=scroll_y,
                )
            self.last_error = "未找到可见的当前场景地图组件"
            return None

    def _content_rect(self, instance: int) -> tuple[float, float, float, float]:
        """地图内容实际可点区域（视口内坐标）。

        大地图视口上方有一条固定横幅、四周有边框，这些区域不属于地图。
        同级的 ``miniMapIcon`` 恰好覆盖真实地图内容，用它做命中边界。
        """
        wm = self._node_rect(instance)
        parent = _read_ptr(self._pm, instance + self._offset("parent", _OFF_PARENT))
        if wm is None or not 0x10000 <= parent < _POINTER_LIMIT:
            return 0.0, 0.0, 0.0, 0.0
        for child in self._children(parent):
            _namespace, name = _class_identity(self._pm, child)
            if MAP_CONTENT_HINT not in name:
                continue
            rect = self._node_rect(child)
            if rect is None or rect.width < wm.width * 0.5 or rect.height < wm.height * 0.5:
                continue
            left = max(0.0, rect.left - wm.left)
            top = max(0.0, rect.top - wm.top)
            width = min(rect.width, wm.width - left)
            height = min(rect.height, wm.height - top)
            if width > 0.0 and height > 0.0:
                return left, top, width, height
        return 0.0, 0.0, 0.0, 0.0

    def _image_source_size(self, image: int, rect: _NodeRect) -> tuple[float, float]:
        """图片纹理的原始像素尺寸；读取失败时退回组件显示尺寸。"""
        width = _read_i32(self._pm, image + self._offset("sourceWidth", 48))
        height = _read_i32(self._pm, image + self._offset("sourceHeight", 52))
        if width is None or height is None or width <= 0 or height <= 0:
            return rect.width, rect.height
        return float(width), float(height)

    # ── 定位 ──────────────────────────────────────────────────

    def _locate(self, *, allow_scan: bool = True) -> int:
        pm = self._pm
        instance = self._instance
        if instance:
            if self._valid(instance):
                return instance
            if self._matches(instance):
                # 实例还在，只是大地图被收起（父级 Cache 隐藏）：保留缓存，不重扫。
                self.last_error = "大地图未打开（请先按 M 打开大地图）"
                return 0
        self._instance = 0
        self._image = 0
        # 冷启动/重新识别：先复用磁盘缓存的大地图实例，廉价校验通过就直接用。
        cached = self._load_cached_instance()
        if cached and self._world_map_class():
            if self._valid(cached):
                remember_object(pm, cached)
                self._instance = cached
                return cached
            if self._matches(cached):
                remember_object(pm, cached)
                self._instance = cached
                self.last_error = "大地图未打开（请先按 M 打开大地图）"
                return 0
        # UI 树遍历：从 FairyGUI.GRoot 沿 children 找 c_worldMap，一般几十毫秒；
        # 失败也不回退全堆扫描，直接快速失败。
        if allow_scan:
            tree_best, tree_hidden = self._locate_via_groot()
            if tree_best:
                remember_object(pm, tree_best)
                self._instance = tree_best
                self._store_cached_instance(tree_best)
                return tree_best
            if tree_hidden:
                remember_object(pm, tree_hidden)
                self._instance = tree_hidden
                self._store_cached_instance(tree_hidden)
                self.last_error = "大地图未打开（请先按 M 打开大地图）"
                return 0
        if not allow_scan:
            self.last_error = "大地图缓存已失效，请点击重新识别地图后重试"
            return 0
        # 不再做全堆扫描：GRoot 树遍历已覆盖大地图的打开/收起两种状态，
        # 扫描只在组件尚未创建时白等十几秒。失败直接返回，开图后重新识别即可。
        if not self._world_map_class():
            self.last_error = "大地图类反射失败"
            return 0
        self.last_error = "未找到大地图组件（请先打开大地图 M）"
        return 0

    def _world_map_class(self) -> int:
        if self._class_address:
            return self._class_address
        try:
            data = json.loads(self._bridge.reflect_class(WORLD_MAP_CLASS, timeout=8.0))
            self._class_address = int(str(data.get("class_address") or "0"), 0)
        except Exception:
            return 0
        return self._class_address

    def _groot_instance(self) -> tuple[int, int]:
        """返回 ``FairyGUI.GRoot._inst`` 的 (静态字段地址, GRoot 类地址)。"""
        if self._groot_static:
            return self._groot_static, self._groot_class
        try:
            data = json.loads(self._bridge.reflect_class("FairyGUI.GRoot", timeout=8.0))
        except Exception:  # noqa: BLE001
            return 0, 0
        klass = int(str(data.get("class_address") or "0"), 0)
        static = 0
        for field in data.get("fields", []):
            if field.get("name") == "_inst" and field.get("static") and field.get("static_address"):
                static = int(str(field["static_address"]), 0)
                break
        if not static or not klass:
            return 0, 0
        self._groot_static = static
        self._groot_class = klass
        return static, klass

    def _locate_via_groot(self) -> tuple[int, int]:
        """从 GRoot 沿 UI 树找大地图组件，返回 (可见实例, 隐藏实例)。

        大地图打开时组件挂在 GRoot 下，遍历通常几十毫秒；比全堆扫描
        （数秒到数十秒）快一到两个数量级。找不到时返回 (0, 0)，由调用方快速失败。
        """
        pm = self._pm
        static, klass = self._groot_instance()
        world = self._world_map_class()
        if not static or not klass or not world:
            return 0, 0
        root = _read_ptr(pm, static)
        if root < 0x10000 or _read_ptr(pm, root) != klass:
            return 0, 0
        deadline = time.monotonic() + _GROOT_BUDGET_SECONDS
        frontier = [root]
        seen = {root}
        cursor = 0
        while cursor < len(frontier) and cursor < _GROOT_MAX_NODES:
            if time.monotonic() >= deadline:
                return 0, 0
            node = frontier[cursor]
            cursor += 1
            for child in self._children(node):
                if child in seen:
                    continue
                seen.add(child)
                # 该类在 UI 树里是唯一的，命中即采用，不再遍历完整棵树
                # （界面节点上万，全遍历要数秒）。
                if _read_ptr(pm, child) == world:
                    if self._valid(child):
                        return child, 0
                    if self._matches(child):
                        return 0, child
                frontier.append(child)
        return 0, 0

    def _valid(self, instance: int) -> bool:
        if not self._matches(instance) or not self._visible(instance):
            return False
        pane = _read_ptr(self._pm, instance + self._offset("scrollPane", _OFF_SCROLL_PANE))
        if 0x10000 <= pane < _POINTER_LIMIT and _read_ptr(self._pm, pane + _OFF_PANE_OWNER) != instance:
            return False
        return True

    def _matches(self, instance: int) -> bool:
        """类/名字/未销毁/尺寸合理（不要求可见）。"""
        pm = self._pm
        klass = self._class_address
        if not klass or _read_ptr(pm, instance) != klass:
            return False
        name = _read_string(pm, _read_ptr(pm, instance + self._offset("name", _OFF_NAME)))
        if name != WORLD_MAP_INSTANCE_NAME:
            return False
        if _read_bool(pm, instance + self._offset("_disposed", _OFF_DISPOSED)):
            return False
        width = _read_f32(pm, instance + self._offset("_width", _OFF_WIDTH)) or 0.0
        height = _read_f32(pm, instance + self._offset("_height", _OFF_HEIGHT)) or 0.0
        return width > 1.0 and height > 1.0

    def _visible(self, node: int) -> bool:
        """组件自身及所有祖先都可见（大地图收起时会被移进隐藏的 Cache 容器）。"""
        pm = self._pm
        cursor = node
        for _ in range(_MAX_CHAIN):
            for names in (("_onStage", "onStage"), ("_visible", "visible")):
                offset = self._resolve(names)
                if offset is not None and _read_bool(pm, cursor + offset) is False:
                    return False
            alpha_offset = self._resolve(("_alpha", "alpha"))
            if alpha_offset is not None:
                alpha = _read_f32(pm, cursor + alpha_offset)
                if alpha is not None and alpha <= 0.001:
                    return False
            parent = _read_ptr(pm, cursor + self._offset("parent", _OFF_PARENT))
            if not 0x10000 <= parent < _POINTER_LIMIT:
                break
            cursor = parent
        return True

    def _image_component(self, instance: int) -> int:
        if self._image and self._image_valid(instance, self._image):
            return self._image
        self._image = self._find_image(instance)
        return self._image

    def _image_valid(self, instance: int, image: int) -> bool:
        return self._node_rect(image) is not None and image in self._children(instance)

    def _find_image(self, instance: int) -> int:
        """在地图组件（及其子级）里找工作区图片组件。"""
        frontier = [(instance, 0)]
        seen: set[int] = set()
        fallback = 0
        while frontier:
            node, depth = frontier.pop(0)
            for child in self._children(node):
                if child in seen:
                    continue
                seen.add(child)
                rect = self._node_rect(child)
                if rect is None:
                    continue
                if (
                    not fallback
                    and rect.width >= 512.0
                    and rect.height >= 512.0
                    and abs(rect.width - rect.height) <= 8.0
                ):
                    fallback = child
                _namespace, name = _class_identity(self._pm, child)
                if MAP_ICON_CLASS_HINT.lower() in name.lower():
                    return child
                if depth < 2:
                    frontier.append((child, depth + 1))
        return fallback

    def _children(self, component: int) -> list[int]:
        pm = self._pm
        pointer = _read_ptr(pm, component + self._offset("_children", _OFF_CHILDREN))
        if not 0x10000 <= pointer < _POINTER_LIMIT:
            return []
        items = _read_ptr(pm, pointer + 0x10)
        size = _read_i32(pm, pointer + 0x18)
        if not 0x10000 <= items < _POINTER_LIMIT or size is None or not 0 <= size <= _MAX_CHILDREN:
            return []
        out: list[int] = []
        for index in range(int(size)):
            child = _read_ptr(pm, items + 0x20 + index * 8)
            if 0x10000 <= child < _POINTER_LIMIT:
                out.append(child)
        return out

    # ── 几何 ──────────────────────────────────────────────────

    def _screen_geometry(self, instance: int) -> tuple[float, float, float, float] | None:
        """返回物理屏幕坐标系下的 (左, 上, 像素/组件单位 x, y)。

        全局鼠标钩子（WH_MOUSE_LL）回调给的是物理屏幕像素，而 DPI 未感知
        进程读到的客户区会被系统虚拟化，必须统一到物理坐标再比较。
        """
        pm = self._pm
        rect = self._node_rect(instance)
        if rect is None:
            return None
        x, y = rect.left, rect.top
        scale_x, scale_y = rect.scale_x, rect.scale_y
        node = instance
        groot = 0
        for _ in range(_MAX_CHAIN):
            parent = _read_ptr(pm, node + self._offset("parent", _OFF_PARENT))
            if not 0x10000 <= parent < _POINTER_LIMIT:
                return None
            parent_name = _read_string(pm, _read_ptr(pm, parent + self._offset("name", _OFF_NAME)))
            if parent_name == "GRoot":
                groot = parent
                break
            parent_rect = self._node_rect(parent)
            if parent_rect is None:
                return None
            x = parent_rect.left + x * parent_rect.scale_x
            y = parent_rect.top + y * parent_rect.scale_y
            scale_x *= parent_rect.scale_x
            scale_y *= parent_rect.scale_y
            node = parent
        if not groot:
            return None
        root_rect = self._node_rect(groot)
        hwnd = find_window_for_pid(int(getattr(pm, "process_id", 0) or 0))
        client = client_rect(hwnd) if hwnd else None
        if root_rect is None or client is None:
            return None
        client_width = float(client[2] - client[0])
        client_height = float(client[3] - client[1])
        stage_width = root_rect.width * root_rect.scale_x
        stage_height = root_rect.height * root_rect.scale_y
        if client_width <= 1.0 or client_height <= 1.0:
            return None
        if stage_width <= 1.0 or stage_height <= 1.0:
            return None
        # 舞台按物理像素渲染；客户区坐标被 DPI 虚拟化（例如 1280×720 → 1024×576）。
        # 用舞台尺寸/客户区尺寸求出虚拟化比例，再把客户区换回物理坐标。
        factor_x = client_width / stage_width
        factor_y = client_height / stage_height
        if not 0.25 <= factor_x <= 4.0 or not 0.25 <= factor_y <= 4.0:
            return None
        physical_left = client[0] / factor_x
        physical_top = client[1] / factor_y
        physical_right = client[2] / factor_x
        physical_bottom = client[3] / factor_y
        screen_left = physical_left + root_rect.left + x * root_rect.scale_x
        screen_top = physical_top + root_rect.top + y * root_rect.scale_y
        screen_scale_x = scale_x * root_rect.scale_x
        screen_scale_y = scale_y * root_rect.scale_y
        if not 0.02 <= screen_scale_x <= 6.0 or not 0.02 <= screen_scale_y <= 6.0:
            return None
        # 完整性校验：视口中心必须落在客户区内，否则说明父链读数异常。
        center_x = screen_left + rect.width * screen_scale_x / 2.0
        center_y = screen_top + rect.height * screen_scale_y / 2.0
        if not (
            physical_left <= center_x <= physical_right
            and physical_top <= center_y <= physical_bottom
        ):
            return None
        return screen_left, screen_top, screen_scale_x, screen_scale_y

    def _node_rect(self, node: int) -> _NodeRect | None:
        pm = self._pm
        x = _read_f32(pm, node + self._offset("_x", 136))
        y = _read_f32(pm, node + self._offset("_y", 140))
        width = _read_f32(pm, node + self._offset("_width", _OFF_WIDTH))
        height = _read_f32(pm, node + self._offset("_height", _OFF_HEIGHT))
        if x is None or y is None or width is None or height is None:
            return None
        scale_x = _read_f32(pm, node + self._offset("_scaleX", _OFF_SCALE_X))
        scale_y = _read_f32(pm, node + self._offset("_scaleY", _OFF_SCALE_Y))
        return _NodeRect(
            left=x,
            top=y,
            width=width,
            height=height,
            scale_x=1.0 if scale_x is None else scale_x,
            scale_y=1.0 if scale_y is None else scale_y,
        )

    def _scroll_offset(self, instance: int) -> tuple[float, float]:
        pane = _read_ptr(self._pm, instance + self._offset("scrollPane", _OFF_SCROLL_PANE))
        if not 0x10000 <= pane < _POINTER_LIMIT:
            return 0.0, 0.0
        x_pos = _read_f32(self._pm, pane + _OFF_PANE_X_POS) or 0.0
        y_pos = _read_f32(self._pm, pane + _OFF_PANE_Y_POS) or 0.0
        return x_pos, y_pos

    # ── 字段偏移 ──────────────────────────────────────────────

    def _offsets_map(self) -> dict[str, int]:
        if self._offsets is not None:
            return self._offsets
        offsets = {
            "name": _OFF_NAME,
            "parent": _OFF_PARENT,
            "_scaleX": _OFF_SCALE_X,
            "_scaleY": _OFF_SCALE_Y,
            "_width": _OFF_WIDTH,
            "_height": _OFF_HEIGHT,
            "_disposed": _OFF_DISPOSED,
            "scrollPane": _OFF_SCROLL_PANE,
            "_children": _OFF_CHILDREN,
        }
        try:
            data = json.loads(self._bridge.reflect_class(WORLD_MAP_CLASS, timeout=8.0))
            for field in data.get("fields") or []:
                if not isinstance(field, dict) or field.get("static"):
                    continue
                name = str(field.get("name") or "")
                offset = int(field.get("offset") or 0)
                if name and offset >= 0x10:
                    offsets[name] = offset
        except Exception:
            pass
        self._offsets = offsets
        return offsets

    def _resolve(self, names: tuple[str, ...]) -> int | None:
        offsets = self._offsets_map()
        for name in names:
            if name in offsets:
                return offsets[name]
        lowered = [(name.lower().strip("<>"), offset) for name, offset in offsets.items()]
        for name in names:
            needle = name.lower().strip("<>")
            for key, offset in lowered:
                if needle in key:
                    return offset
        return None

    def _offset(self, name: str, default: int) -> int:
        resolved = self._resolve((name, f"_{name}", f"<{name}>k__BackingField", f"<{name}>"))
        return default if resolved is None else resolved
