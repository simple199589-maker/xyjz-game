# -*- coding: utf-8 -*-
"""操作初始化：一键捕获“当前地图”的完整调研快照。

点击开发面板的「操作初始化」后（需要已连接游戏）会执行：
  1. 读取当前业务地图上下文（MapSceneDataComponent/MapConfig）；
  2. 读取玩家本地坐标与朝向；
  3. 读取当前地图存活单位（NPC/怪物/角色，中文名用 UTF-16 直读）；
  4. 从离线表（boss_by_map.json）取出当前地图的 Boss 点位；
  5. 用当前地图资源的碰撞网格渲染「可移动区域」PNG（可叠加 Boss 仇恨圈）；
  6. 全部落盘为 operation_init_<mapid>_<ts>.json，并把 PNG 路径返回给面板。

离线表由 tools/rebuild_collision_index.py 与 tools/rebuild_boss_table.py 生成，
本模块不执行全内存类扫描以外的额外扫描（单次 _find_scene_component 约 3 秒）。
"""
from __future__ import annotations

import json
import struct
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from common.paths import local_root

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
REPORT_DIR = local_root(ROOT) / "runtime" / "reports"
BOSS_BY_MAP = REPORT_DIR / "boss_by_map.json"
MAP_NAMES = REPORT_DIR / "map_names.json"


def _read_utf16_name(pm: Any, pointer: int) -> str:
    from tools.mail_object_reader import _read, _read_i32

    if pointer < 0x10000:
        return ""
    length = _read_i32(pm, pointer + 0x10)
    if length is None or not 0 <= length <= 512:
        return ""
    raw = _read(pm, pointer + 0x14, length * 2)
    if raw is None or len(raw) != length * 2:
        return ""
    return raw.decode("utf-16le", errors="replace").strip()


def read_live_units_utf16(pm: Any, component: int, layout: Any) -> list[dict[str, Any]]:
    """Read live units with correct UTF-16 Chinese names (avoids GB18030 repair)."""
    from tools.mail_object_reader import _read_i32, _read_ptr
    from tools.task_live_reader import _dictionary_entries, _read_vec3, _typed_unit_ids, il2cpp_class_name

    units = _read_ptr(pm, component + 80)
    rows: dict[int, dict[str, Any]] = {}
    unit_entries = _dictionary_entries(pm, units)
    by_id = dict(unit_entries)
    typed_ids = _typed_unit_ids(pm, component)
    candidates = unit_entries + [(uid, by_id[uid]) for uid in typed_ids if uid in by_id]
    for unit_id, address in candidates:
        if _read_ptr(pm, address) != layout.unit_class:
            continue
        position = _read_vec3(pm, address + 160)
        if position is None:
            continue
        config = _read_ptr(pm, address + 192)
        config_class = il2cpp_class_name(pm, _read_ptr(pm, config))
        if config_class != layout.unit_config_name:
            continue
        unit_name = _read_utf16_name(pm, _read_ptr(pm, address + 112))
        config_name = _read_utf16_name(pm, _read_ptr(pm, config + 136))
        unit_type = _read_i32(pm, address + 80)
        config_type = _read_i32(pm, config + 20)
        action_id = _read_i32(pm, config + 152)
        config_id = _read_i32(pm, address + 188)
        if unit_type == 1000:
            kind = "角色"
        elif config_type == 1:
            kind = "玩家"
        elif config_type == 2:
            kind = "NPC"
        elif config_type == 3:
            kind = "怪物"
        else:
            kind = f"单位类型 {config_type}"
        rows.setdefault(address, {
            "id": str(unit_id),
            "name": unit_name or config_name or "(未命名单位)",
            "state": f"{kind} | Unit={unit_type}, Config={config_type}, Action={action_id}",
            "address": f"0x{address:X}",
            "fields": json.dumps({
                "unit_id": unit_id,
                "config_id": config_id,
                "unit_type": unit_type,
                "config_type": config_type,
                "kind": kind,
                "unit_action_id": action_id,
                "position": position,
                "unit_name": unit_name,
                "config_name": config_name,
                "unit_address": f"0x{address:X}",
                "config_address": f"0x{config:X}",
            }, ensure_ascii=False),
        })
    return sorted(rows.values(), key=lambda item: (item["name"], int(item["id"])))


def _offline_map_name(map_id: int) -> dict[str, Any]:
    if not MAP_NAMES.is_file():
        return {}
    try:
        table = json.loads(MAP_NAMES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return table.get(str(map_id)) or {}


def _offline_bosses(map_id: int) -> list[dict[str, Any]]:
    if not BOSS_BY_MAP.is_file():
        return []
    try:
        rows = json.loads(BOSS_BY_MAP.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [r for r in rows if r.get("map_id") == map_id]


def capture_operation_state(
    pm: Any,
    bridge: Any,
    *,
    scene_address: int = 0,
    hate_radius: float = 12.0,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    """Capture the current map's operation snapshot (map + player + units +
    bosses + walkable grid render) and persist it."""
    from tools.live_movement import read_player_binding
    from tools.map_init_capture import read_current_map_context
    from tools.map_walkable import render_walkable_png
    from tools.task_live_reader import _find_game_scene, _find_scene_component, layout_from_reflection

    raw_ref = bridge.task_reflect()
    layout = layout_from_reflection(raw_ref)
    scene = (
        scene_address
        if scene_address and _read_ptr_is_scene(pm, scene_address, layout)
        else _find_game_scene(pm, layout)
    )
    if not scene:
        raise RuntimeError("未发现已初始化的 GameScene")

    map_ctx = read_current_map_context(pm, raw_ref, scene_address=scene) or {}
    player = read_player_binding(pm, layout, scene_address=scene)
    unit_component = _find_scene_component(pm, scene, layout.unit_component_class)
    units = read_live_units_utf16(pm, unit_component, layout) if unit_component else []

    map_id = int(map_ctx.get("map_id") or 0)
    resource = str(map_ctx.get("resource_name") or "").lower()
    offline = _offline_map_name(map_id)
    bosses = _offline_bosses(map_id)

    png_path = None
    collision = None
    if resource:
        try:
            from tools.map_walkable import load_collision

            grid = load_collision(resource)
            collision = {
                "resource": resource,
                "width": grid["width"],
                "height": grid["height"],
                "cell": grid["cell"],
                "origin": [grid["origin_x"], grid["origin_z"]],
                "walkable_cells": len(grid["walkable"]),
            }
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            png_path = (out_dir or REPORT_DIR) / f"operation_init_{map_id}_{resource}_{stamp}.png"
            render_walkable_png(
                resource,
                png_path,
                bosses=bosses,
                player=tuple(float(v) for v in player.position),
                hate_radius=float(hate_radius),
                title=f"操作初始化 {map_id} · 可移动区域 + Boss 仇恨圈",
                viewport_pad=20,
            )
        except (KeyError, FileNotFoundError) as exc:
            collision = {"resource": resource, "error": str(exc)}

    result = {
        "captured_at": datetime.now().isoformat(timespec="seconds"),
        "map": map_ctx,
        "map_name_offline": offline.get("name"),
        "player": {
            "address": f"0x{player.hero:X}",
            "position": list(player.position),
            "angle_y": player.angle_y,
        },
        "units": units,
        "bosses": bosses,
        "collision": collision,
        "hate_radius": hate_radius,
        "output_png": str(png_path) if png_path else None,
    }
    out_dir = out_dir or REPORT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    out_json = out_dir / f"operation_init_{map_id or 'x'}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    out_json.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    result["output_json"] = str(out_json)
    return result


def _read_ptr_is_scene(pm: Any, address: int, layout: Any) -> bool:
    from tools.mail_object_reader import _read_ptr

    if not address:
        return False
    return _read_ptr(pm, address) == layout.scene_class


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--pid", type=int, default=None)
    ap.add_argument("--hate-radius", type=float, default=12.0)
    args = ap.parse_args()

    from memory.session import ProcessSession
    from memory.xyjz_bridge import ensure_bridge
    from tools.xyjz_memory_reader import find_game_process

    pid = args.pid or find_game_process()
    bridge, info = ensure_bridge(pid)
    pm = ProcessSession(pid, allow_writes=True).open()
    try:
        result = capture_operation_state(pm, bridge, hate_radius=args.hate_radius)
        print(json.dumps({k: v for k, v in result.items() if k not in ("units", "bosses")},
                         ensure_ascii=False, indent=1))
        print(f"units={len(result['units'])} bosses={len(result['bosses'])}")
    finally:
        bridge.close()
        pm.close()
