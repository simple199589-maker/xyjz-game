# -*- coding: utf-8 -*-
"""Boss 红圈实时跟随：探测场景内活体 Boss，红圈跟随其坐标显示。

原理：通过 task_reflect 定位 GameScene 与 UnitComponent，扫描全部活体单位，
筛选出当前地图 boss 表的 config_id，把 Boss 仇恨红圈（Cylinder）实时放到
Boss 的实际坐标。循环刷新，Boss 移动/玩家切图时红圈自动跟随。

用法：
  python tools/boss_live_tracker.py --pid 25732 --map 151 --hate 12 --interval 1.0
  python tools/boss_live_tracker.py --pid 25732 --map 0 --hate 12     # 0=自动识别地图
  python tools/boss_live_tracker.py --pid 25732 --clear               # 只清除标记

注意：需要注入 build 2026080148+ 的 bridge；若提示旧版已加载，请完全重启游戏。
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.paths import local_root

REPORT_DIR = local_root(ROOT) / "runtime" / "reports"
BOSS_BY_MAP = REPORT_DIR / "boss_by_map.json"

MAP_RECHECK_SECONDS = 60.0  # 定期复查地图 id（防切图）
MAP_JUMP_DISTANCE = 80.0    # 玩家位置突变超过此距离视为可能切图


def load_bosses(map_id: int) -> list[dict]:
    rows = json.loads(BOSS_BY_MAP.read_text(encoding="utf-8"))
    return [r for r in rows if int(r.get("map_id") or 0) == int(map_id)]


def read_live_units(pm: object, bridge: object, layout: object | None = None):
    """读取当前场景全部活体单位，返回 [{config_id, position, address}]。

    ``layout`` 由调用方缓存复用，避免每次 task_reflect（约 15s）。
    """
    from tools.task_live_reader import (
        _find_game_scene,
        _find_scene_component,
        _read_live_units,
        layout_from_reflection,
    )

    if layout is None:
        reflection = bridge.task_reflect()
        layout = layout_from_reflection(reflection)
    scene = _find_game_scene(pm, layout)
    if not scene:
        return []
    component = _find_scene_component(pm, scene, layout.unit_component_class)
    if not component:
        return []
    rows = _read_live_units(pm, component, layout)
    out: list[dict] = []
    for row in rows:
        try:
            fields = json.loads(str(row["fields"]))
        except (TypeError, ValueError):
            continue
        config_id = fields.get("config_id")
        position = fields.get("position")
        address = fields.get("unit_address")
        if config_id is None or not position or not address:
            continue
        out.append({
            "config_id": int(config_id),
            "position": tuple(float(v) for v in position),
            "address": int(address, 0) if isinstance(address, str) else int(address),
        })
    return out


def read_current_map_id(pm: object, bridge: object) -> int | None:
    """从 UnitNpcMono.MapId@0x20 读取当前地图 id（单类扫描，约 3s，仅切图时调用）。"""
    from tools.mail_object_reader import _class_instances, _read_i32, _read_ptr

    try:
        reflection = bridge.task_reflect()
        data = json.loads(reflection)
    except Exception:
        return None
    classes = data.get("classes") if isinstance(data, dict) else None
    cls_addr = 0
    for row in classes or []:
        if isinstance(row, dict) and row.get("class") == "UnitNpcMono" and row.get("class_address"):
            cls_addr = int(str(row["class_address"]), 0)
            break
    if not cls_addr:
        return None
    for addr in _class_instances(pm, cls_addr):
        try:
            if _read_ptr(pm, addr) != cls_addr:
                continue
            mid = _read_i32(pm, addr + 32)
            if mid and 0 < mid <= 99999:
                return int(mid)
        except Exception:
            continue
    return None


def boss_circles(
    units: list[dict],
    boss_ids: set[int],
    hate: float,
    height: float,
) -> list[tuple[float, float, float, float]]:
    """把活体单位里属于 boss 的，转成 (x, z, radius, height) 红圈列表。"""
    out: list[tuple[float, float, float, float]] = []
    for unit in units:
        if unit["config_id"] not in boss_ids:
            continue
        x, y, z = unit["position"]
        if not all(math.isfinite(v) for v in (x, y, z)):
            continue
        h = height if math.isfinite(height) else y
        out.append((float(x), float(z), hate, h))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Boss 红圈实时跟随（活体探测）")
    ap.add_argument("--pid", type=int, required=True)
    ap.add_argument("--map", type=int, default=0, help="地图 id；0=自动识别当前地图（默认）")
    ap.add_argument("--hate", type=float, default=12.0, help="Boss 仇恨半径（米）")
    ap.add_argument("--interval", type=float, default=1.0, help="刷新间隔（秒）")
    ap.add_argument("--min-dist", type=float, default=0.0,
                    help="只显示玩家周边该距离内的 boss（米，0=全部）")
    ap.add_argument("--clear", action="store_true", help="只清除全部标记")
    args = ap.parse_args()

    from memory.xyjz_bridge import BUILD_ID, ensure_bridge

    print(f"[Boss] 连接 PID {args.pid}（需要 bridge build {BUILD_ID}）...")
    try:
        bridge, info = ensure_bridge(args.pid, log=lambda message: print("[bridge]", message))
    except Exception as exc:
        print(f"[Boss] 连接失败：{exc}")
        print("提示：若提示旧版 bridge 已加载，请完全退出游戏和助手后重启，再运行本工具。")
        return 2
    print(f"[Boss] bridge 就绪 build={info.build_id} 协议={info.protocol_version}")

    if args.clear:
        print("[Boss] 清除全部游戏内标记 ...")
        print(bridge.clear_markers())
        bridge.close()
        return 0

    import pymem

    pm = pymem.Pymem(args.pid)

    map_id = args.map
    if map_id == 0:
        map_id = read_current_map_id(pm, bridge)
        if map_id is None:
            print("[Boss] 无法自动识别地图 id，请用 --map 指定")
            bridge.close()
            return 2
        print(f"[Boss] 自动识别当前地图 id = {map_id}")

    boss_ids = {int(b["config_id"]) for b in load_bosses(map_id) if b.get("config_id")}
    print(f"[Boss] 地图 {map_id} boss 配置：{sorted(boss_ids)}")

    last_map_check = time.monotonic()
    last_boss_key: frozenset | None = None
    layout = None
    try:
        while True:
            now = time.monotonic()
            if (now - last_map_check) >= MAP_RECHECK_SECONDS:
                last_map_check = now
                detected = read_current_map_id(pm, bridge)
                if detected and detected != map_id:
                    print(f"[Boss] 检测到切图：{map_id} -> {detected}，切换 boss 表")
                    map_id = detected
                    boss_ids = {int(b["config_id"]) for b in load_bosses(map_id) if b.get("config_id")}
                    layout = None  # 切图后刷新反射布局
                    print(f"[Boss] 新地图 boss 配置：{sorted(boss_ids)}")

            try:
                units = read_live_units(pm, bridge, layout=layout)
            except Exception as exc:  # noqa: BLE001
                print(f"[Boss] 读取活体单位失败：{exc}")
                layout = None
                time.sleep(args.interval)
                continue

            circles = boss_circles(units, boss_ids, args.hate, height=0.0)
            key = frozenset((round(x, 1), round(z, 1)) for x, z, _, _ in circles)
            if key != last_boss_key:
                if circles:
                    result = bridge.set_boss_markers(circles)
                else:
                    result = bridge.clear_markers()
                    print("[Boss] 场景内无活体 boss，已清除红圈")
                print("[Boss]", json.dumps(
                    {"map_id": map_id, "live_bosses": len(circles),
                     "units": len(units), "result": result}, ensure_ascii=False))
                last_boss_key = key
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n[Boss] 退出")
    finally:
        bridge.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
