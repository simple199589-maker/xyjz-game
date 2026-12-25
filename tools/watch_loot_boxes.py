# -*- coding: utf-8 -*-
"""只读观察挂机角色附近的掉落盒，并记录拾取前后的现场。

这个工具不控制角色，也不注入 bridge；它复用游戏里已经存在的 bridge。
它适合和正在运行的挂机助手并行使用：在界面开启“自动拾取掉落盒”后启动，
再手动或自动拾取盒子，脚本会把实体类型、距离、归属组件读取结果写入 JSONL。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
import traceback
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _materialize_entity(fields: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    """把场景实体的已解析字段整理成稳定、可写入 JSON 的形式。"""
    return {
        "unit_id": fields.get("unit_id"),
        "unit_address": fields.get("unit_address"),
        "config_type": fields.get("config_type"),
        "config_id": fields.get("config_id"),
        "kind": fields.get("kind"),
        "name": row.get("name") or fields.get("config_name") or fields.get("unit_name"),
        "position": fields.get("position"),
        "is_dead": fields.get("is_dead"),
        "is_disposed": fields.get("is_disposed"),
    }


def sample_scene(
    pm: Any,
    bridge: Any,
    layout: Any,
    scene: int,
    *,
    radius: float,
) -> tuple[dict[str, Any], int, set[int]]:
    """读取一次场景，返回诊断记录、当前场景地址和本 tick 观察到的盒子 ID。"""
    from tools.live_combat import parsed_entities, unit_distance
    from tools.live_drops import read_drop_group
    from tools.live_movement import resolve_hero_move_binding
    from tools.task_live_reader import _valid_game_scene, read_scene_task_state

    if not scene or not _valid_game_scene(pm, scene, layout):
        scene = 0
    snapshot = read_scene_task_state(pm, layout, scene=scene) if scene else None
    if snapshot is None:
        return {"record": "scene_unavailable"}, 0, set()

    player = resolve_hero_move_binding(pm, bridge).position
    counts: dict[str, int] = {}
    boxes: list[dict[str, Any]] = []
    nearby_objects: list[dict[str, Any]] = []
    hero_unit_id = 0
    for row, fields in parsed_entities(snapshot.entities):
        raw_type = fields.get("config_type")
        try:
            config_type = int(raw_type or 0)
        except (TypeError, ValueError):
            config_type = -1
        type_key = str(raw_type)
        counts[type_key] = counts.get(type_key, 0) + 1
        kind = str(fields.get("kind") or "")
        if kind == "角色":
            hero_unit_id = int(fields.get("unit_id") or 0)
        distance = unit_distance(player, fields.get("position"))
        entity = _materialize_entity(fields, row)
        entity["distance"] = round(distance, 2) if distance is not None else None
        if config_type == 4:
            boxes.append(entity)
        elif (config_type not in (1, 3) and distance is not None
              and math.isfinite(distance) and distance <= radius):
            nearby_objects.append(entity)

    boxes.sort(key=lambda item: item.get("distance") if item.get("distance") is not None else 1e9)
    nearby_objects.sort(
        key=lambda item: item.get("distance") if item.get("distance") is not None else 1e9
    )
    for box in boxes:
        trace: dict[str, Any] = {}
        try:
            address = int(str(box.get("unit_address") or "0"), 0)
            info = read_drop_group(pm, address, trace=trace)
        except Exception as exc:  # noqa: BLE001 — 诊断脚本不能在读取异常时退出
            info = None
            trace.update(stage="exception", error=repr(exc))
        own = bool(info and hero_unit_id and
                   (info.get("is_team") or hero_unit_id in (info.get("owners") or [])))
        box["drop_group"] = info
        box["ownership_eligible"] = own
        box["trace"] = trace

    record = {
        "record": "loot_watch",
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "monotonic": round(time.monotonic(), 3),
        "scene": snapshot.scene_address,
        "snapshot_complete": getattr(snapshot, "observation_complete", None),
        "snapshot_note": getattr(snapshot, "note", ""),
        "player": list(player),
        "hero_unit_id": hero_unit_id,
        "entities_by_config_type": counts,
        "boxes": boxes,
        "nearby_non_monster_objects": nearby_objects[:24],
    }
    return record, snapshot.scene_address, {int(box["unit_id"] or 0) for box in boxes}


def _bridge_for_existing_game(pid: int, requested_build: int = 0):
    """连接已注入游戏的 bridge；优先自动识别已加载版本。"""
    from memory.xyjz_bridge import PROTOCOL_VERSION, XyjzBridge
    from tools._bridge_compat import _probe_loaded_version

    build = int(requested_build or 0)
    if not build:
        try:
            build = int(_probe_loaded_version(pid) or 0)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                "无法识别游戏内已加载的 bridge 版本；请完全以管理员身份运行，"
                "或用 --build 指定版本号"
            ) from exc
    if not build:
        raise RuntimeError("未发现游戏内已注入的 bridge；请先让挂机助手连接该角色，或用 --build 指定版本号")
    protocol = 8 if build <= 2026080136 else PROTOCOL_VERSION
    bridge = XyjzBridge(pid, build_id=build, protocol_version=protocol)
    bridge.open()
    info = bridge.ping()
    return bridge, info


def _resolve_scene(pm: Any, bridge: Any, layout: Any, info: Any) -> int:
    from app.core import address_cache
    from tools.task_live_reader import _find_game_scene, _valid_game_scene

    cached = address_cache.load_addresses(int(info.pid), int(info.game_assembly_base)) or {}
    try:
        scene = int(cached.get("scene_address") or 0)
    except (TypeError, ValueError):
        scene = 0
    if scene and _valid_game_scene(pm, scene, layout):
        return scene
    # 地址缓存缺失或过图后失效时才允许一次进程内查找；之后每 tick 复用。
    return int(_find_game_scene(pm, layout) or 0)


def _write_record(stream: Any, record: dict[str, Any]) -> None:
    stream.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    stream.flush()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pid", type=int, required=True, help="游戏进程 PID")
    parser.add_argument("--seconds", type=float, default=60.0,
                        help="观察秒数；0 表示一直观察到 Ctrl+C，默认 60")
    parser.add_argument("--interval", type=float, default=0.5, help="采样间隔，默认 0.5 秒")
    parser.add_argument("--radius", type=float, default=30.0, help="附近未知物体半径，默认 30 米")
    parser.add_argument("--build", type=int, default=0, help="手动指定已加载 bridge 的构建号")
    parser.add_argument("--output", default="", help="JSONL 输出路径；默认 runtime/reports/loot_watch_<pid>.jsonl")
    args = parser.parse_args()
    if args.pid <= 0:
        parser.error("PID 必须为正整数")
    if args.seconds < 0 or args.interval < 0.1 or not math.isfinite(args.radius) or args.radius <= 0:
        parser.error("seconds 不能为负，interval 至少 0.1 秒，radius 必须大于 0")

    output = (Path(args.output) if args.output else
              ROOT / "runtime" / "reports" / f"loot_watch_{args.pid}.jsonl")
    output.parent.mkdir(parents=True, exist_ok=True)
    bridge, info = _bridge_for_existing_game(args.pid, args.build)
    try:
        from memory.session import ProcessSession
        from tools.task_live_reader import layout_from_reflection

        with ProcessSession(args.pid, allow_writes=False) as pm:
            layout = layout_from_reflection(bridge.task_reflect())
            scene = _resolve_scene(pm, bridge, layout, info)
            if not scene:
                raise RuntimeError("当前游戏场景尚未就绪或无法验证")
            deadline = None if args.seconds == 0 else time.monotonic() + args.seconds
            previous_ids: set[int] = set()
            print(
                f"PID {args.pid}｜bridge {info.build_id}｜只读观察掉落盒｜"
                f"输出 {output}",
                flush=True,
            )
            with output.open("a", encoding="utf-8") as stream:
                while deadline is None or time.monotonic() < deadline:
                    try:
                        scene = _valid_scene(pm, scene, layout) or _resolve_scene(
                            pm, bridge, layout, info
                        )
                        record, resolved_scene, current_ids = sample_scene(
                            pm, bridge, layout, scene, radius=args.radius
                        )
                        if resolved_scene:
                            scene = resolved_scene
                        record["pid"] = args.pid
                        record["bridge_build"] = info.build_id
                        if previous_ids - current_ids:
                            record["disappeared_box_ids"] = sorted(previous_ids - current_ids)
                        if current_ids - previous_ids:
                            record["new_box_ids"] = sorted(current_ids - previous_ids)
                        _write_record(stream, record)
                        boxes = record.get("boxes") or []
                        if boxes or previous_ids != current_ids:
                            summary = "；".join(
                                f"ID {box.get('unit_id')} {box.get('distance')}m "
                                f"归属={'是' if box.get('ownership_eligible') else '否/未读出'}"
                                for box in boxes[:5]
                            )
                            print(
                                f"{time.strftime('%H:%M:%S')} 盒子{len(boxes)}个 "
                                f"{summary or '（已消失）'}",
                                flush=True,
                            )
                        previous_ids = current_ids
                    except Exception as exc:  # noqa: BLE001 — 单次快照失败不终止采样
                        _write_record(stream, {
                            "record": "loot_watch_error",
                            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                            "pid": args.pid,
                            "error": f"{type(exc).__name__}: {exc}",
                        })
                        print(f"读取失败，稍后重试：{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                    if deadline is not None and time.monotonic() >= deadline:
                        break
                    time.sleep(args.interval)
        return 0
    finally:
        bridge.close()


def _valid_scene(pm: Any, scene: int, layout: Any) -> bool:
    from tools.task_live_reader import _valid_game_scene

    return bool(scene and _valid_game_scene(pm, scene, layout))


def _write_startup_error(exc: BaseException) -> None:
    """隐藏窗口启动时也要留下可检查的失败证据。"""
    pid = 0
    try:
        index = sys.argv.index("--pid")
        pid = int(sys.argv[index + 1])
    except (ValueError, IndexError):
        pass
    name = f"loot_watch_{pid}.error.txt" if pid > 0 else "loot_watch.error.txt"
    path = ROOT / "runtime" / "reports" / name
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {type(exc).__name__}: {exc}\n"
            + traceback.format_exc(),
            encoding="utf-8",
        )
    except OSError:
        pass


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n已停止只读观察。")
    except Exception as exc:
        _write_startup_error(exc)
        print(f"无法启动：{exc}", file=sys.stderr)
        raise SystemExit(1)
