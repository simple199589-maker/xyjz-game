# -*- coding: utf-8 -*-
"""Render the walkable (可移动) area of a map from its collision grid.

The collision bundle ``*_collision_config_*.bundle`` stores a grid of walkable
cell indices (verified against live player positions on S5_YellowOutSide:
8/8 points inside the grid are walkable).  This module renders that grid as a
colored top-down PNG, optionally overlaying boss spawn points (red circles with
an adjustable hate radius) and the live player position.

Usage:
    python tools/map_walkable.py --resource s5_yellowoutside \
        --boss-map 151 --out runtime/reports/wudao_zhou_walkable.png
"""
from __future__ import annotations

import argparse
import json
import struct
import sys
from pathlib import Path
from typing import Any

from common.paths import local_root

if sys.stdout is not None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
REPORT_DIR = local_root(ROOT) / "runtime" / "reports"
COLLISION_DIR = REPORT_DIR / "collisions"
COLLISION_INDEX = REPORT_DIR / "collision_index.json"
BOSS_BY_MAP = REPORT_DIR / "boss_by_map.json"

# 仇恨范围默认半径（米）。客户端配置/二进制中没有仇恨距离常量（已在
# global-metadata.dat 与 GameAssembly.dll 中检索，服务端实现），因此该值作为
# 可调估计值；进入游戏实测后可在面板或参数里校准。
DEFAULT_HATE_RADIUS = 12.0

FONT_CJK = Path("C:/Windows/Fonts/msyh.ttc")

COLOR_BG = (16, 22, 30)
COLOR_WALK = (72, 200, 150)
COLOR_GRID_LINE = (28, 38, 50)
COLOR_PLAYER = (70, 170, 255)
COLOR_BOSS = (255, 70, 70)


def _load_collision_index() -> dict[str, Any]:
    if not COLLISION_INDEX.is_file():
        raise FileNotFoundError(f"缺少碰撞索引 {COLLISION_INDEX}，请先运行 tools/rebuild_collision_index.py")
    return json.loads(COLLISION_INDEX.read_text(encoding="utf-8"))["resources"]


def parse_collision_raw(raw: bytes) -> dict[str, Any]:
    """Parse the custom collision blob: [len][name][pad][remain][w][h][cell][ox][oz][count][u32 indices]."""
    (name_len,) = struct.unpack_from("<I", raw, 0)
    name = raw[4 : 4 + name_len].decode("ascii", errors="replace")
    pos = 4 + name_len
    if pos % 4:
        pos += 4 - (pos % 4)
    pos += 4  # remaining length
    width, height = struct.unpack_from("<II", raw, pos)
    pos += 8
    cell, ox, oz = struct.unpack_from("<fff", raw, pos)
    pos += 12
    count = struct.unpack_from("<I", raw, pos)[0]
    pos += 4
    indices = struct.unpack_from(f"<{count}I", raw, pos)
    return {
        "name": name,
        "width": int(width),
        "height": int(height),
        "cell": float(cell),
        "origin_x": float(ox),
        "origin_z": float(oz),
        "count": int(count),
        "walkable": set(int(v) for v in indices),
    }


def load_collision(resource: str) -> dict[str, Any]:
    """Load a parsed collision grid (cached raw + index)."""
    resource = resource.lower()
    index = _load_collision_index()
    meta = index.get(resource)
    if not meta:
        raise KeyError(f"未在碰撞索引中找到资源 {resource}")
    raw_path = COLLISION_DIR / str(meta["raw"])
    if not raw_path.is_file():
        raise FileNotFoundError(f"缺少碰撞缓存 {raw_path}")
    grid = parse_collision_raw(raw_path.read_bytes())
    grid["resource"] = resource
    return grid


def cell_of(grid: dict[str, Any], x: float, z: float) -> tuple[int, int]:
    cell = grid["cell"]
    return int((x - grid["origin_x"]) / cell), int((z - grid["origin_z"]) / cell)


def is_walkable(grid: dict[str, Any], x: float, z: float) -> bool:
    c, r = cell_of(grid, x, z)
    if not (0 <= c < grid["width"] and 0 <= r < grid["height"]):
        return False
    return r * grid["width"] + c in grid["walkable"]


def _font(size: int) -> Any:
    from PIL import ImageFont

    if FONT_CJK.is_file():
        return ImageFont.truetype(str(FONT_CJK), size)
    return ImageFont.load_default()


def render_walkable_png(
    resource: str,
    out_png: Path,
    *,
    bosses: list[dict[str, Any]] | None = None,
    player: tuple[float, float, float] | None = None,
    hate_radius: float = DEFAULT_HATE_RADIUS,
    title: str | None = None,
    scale: int = 2,
    margin: int = 40,
    viewport_pad: float = 0.0,
) -> dict[str, Any]:
    """Render the walkable grid to a PNG.

    ``bosses`` entries: {"config_id": int, "pos": [x, y, z], "map_name": str}.
    Walkable cells are teal; boss spawns get a red cross + red circle of
    ``hate_radius`` meters; the player position is a blue marker.
    """
    from PIL import Image, ImageDraw

    grid = load_collision(resource)
    w, h = grid["width"], grid["height"]
    cell = grid["cell"]

    buf = bytearray(w * h * 3)
    for idx in grid["walkable"]:
        i = idx * 3
        buf[i] = COLOR_WALK[0]
        buf[i + 1] = COLOR_WALK[1]
        buf[i + 2] = COLOR_WALK[2]
    base = Image.frombytes("RGB", (w, h), bytes(buf))
    base = base.resize((w * scale, h * scale), Image.NEAREST)

    pad_px = int(viewport_pad / cell * scale)
    canvas_w = w * scale + 2 * (margin + pad_px)
    canvas_h = h * scale + 2 * (margin + pad_px)
    canvas = Image.new("RGB", (canvas_w, canvas_h), COLOR_BG)
    canvas.paste(base, (margin + pad_px, margin + pad_px))
    draw = ImageDraw.Draw(canvas)

    def to_px(x: float, z: float) -> tuple[float, float]:
        return (margin + pad_px + (x - grid["origin_x"]) / cell * scale,
                margin + pad_px + (z - grid["origin_z"]) / cell * scale)

    # grid frame
    draw.rectangle((margin + pad_px, margin + pad_px,
                    margin + pad_px + w * scale, margin + pad_px + h * scale),
                   outline=COLOR_GRID_LINE, width=2)

    # tick labels (every 50 m)
    tick_font = _font(14)
    step = 50
    ox, oz = grid["origin_x"], grid["origin_z"]
    for gx in range(int(ox // step) * step, int(ox + w * cell), step):
        px, _ = to_px(gx + 0.0, oz)
        x_left, x_right = margin + pad_px, margin + pad_px + w * scale
        y_bottom = margin + pad_px + h * scale
        if x_left <= px <= x_right:
            draw.line((px, y_bottom, px, y_bottom + 6), fill=(200, 210, 220))
            draw.text((px - 14, y_bottom + 8), f"{gx}", fill=(200, 210, 220), font=tick_font)
    for gz in range(int(oz // step) * step, int(oz + h * cell), step):
        _, py = to_px(ox, gz + 0.0)
        if margin + pad_px <= py <= margin + pad_px + h * scale:
            draw.line((margin + pad_px - 6, py, margin + pad_px, py), fill=(200, 210, 220))
            draw.text((2, py - 8), f"{gz}", fill=(200, 210, 220), font=tick_font)

    # player marker
    if player is not None:
        px, py = to_px(player[0], player[2])
        r = 6
        draw.ellipse((px - r, py - r, px + r, py + r), outline=COLOR_PLAYER, width=3)
        draw.text((px + 10, py - 8), "玩家", fill=COLOR_PLAYER, font=_font(16))

    # boss markers + hate circles
    boss_pts = [b for b in (bosses or []) if b.get("pos")]
    for b in boss_pts:
        x, _, z = b["pos"]
        px, py = to_px(x, z)
        rad = max(4, int(hate_radius / cell * scale))
        draw.ellipse((px - rad, py - rad, px + rad, py + rad), outline=COLOR_BOSS, width=3)
        draw.line((px - 6, py, px + 6, py), fill=COLOR_BOSS, width=3)
        draw.line((px, py - 6, px, py + 6), fill=COLOR_BOSS, width=3)
        label = f"boss {b.get('config_id') or ''}".strip()
        draw.text((px + 10, py + 4), label, fill=COLOR_BOSS, font=_font(15))

    # legend
    ly = margin
    draw.rectangle((margin, ly, margin + 14, ly + 14), fill=COLOR_WALK)
    draw.text((margin + 20, ly - 2), "可移动区域（碰撞网格 walkable）", fill=(230, 240, 245), font=_font(16))
    draw.ellipse((margin, ly + 22, margin + 14, ly + 36), outline=COLOR_BOSS, width=2)
    draw.text((margin + 20, ly + 20), f"boss 出生点 + 仇恨圈（半径 {hate_radius:g} 米，可调）", fill=(230, 240, 245), font=_font(16))

    head = title or f"{resource} 可移动区域"
    draw.text((margin, ly + 46), f"{head}   网格 {w}x{h}  cell={cell:g}  origin=({ox:g}, {oz:g})", fill=(150, 170, 190), font=_font(14))

    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_png)
    return {
        "png": str(out_png),
        "resource": resource,
        "width": w,
        "height": h,
        "cell": cell,
        "origin": [ox, oz],
        "walkable_cells": len(grid["walkable"]),
        "boss_count": len(boss_pts),
        "hate_radius": hate_radius,
        "player": list(player) if player else None,
    }


def _load_bosses_for_map(map_id: int) -> list[dict[str, Any]]:
    if not BOSS_BY_MAP.is_file():
        return []
    rows = json.loads(BOSS_BY_MAP.read_text(encoding="utf-8"))
    return [r for r in rows if r.get("map_id") == map_id]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--resource", required=True)
    ap.add_argument("--boss-map", type=int, default=None, help="把该地图的 boss 点叠加上去")
    ap.add_argument("--player", default=None, help="x,y,z 玩家坐标")
    ap.add_argument("--hate-radius", type=float, default=DEFAULT_HATE_RADIUS)
    ap.add_argument("--out", default=None)
    ap.add_argument("--title", default=None)
    ap.add_argument("--viewport-pad", type=float, default=0.0)
    args = ap.parse_args()

    bosses = _load_bosses_for_map(args.boss_map) if args.boss_map else None
    player = None
    if args.player:
        player = tuple(float(v) for v in args.player.split(","))
    out = args.out or REPORT_DIR / f"walkable_{args.resource}.png"
    result = render_walkable_png(args.resource, out, bosses=bosses, player=player,
                                 hate_radius=args.hate_radius, title=args.title,
                                 viewport_pad=args.viewport_pad)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
