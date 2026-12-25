# -*- coding: utf-8 -*-
"""精英/Boss 技能施放采集与实时识别探针（只读）。

默认模式直接复用副本挂机的 ``DungeonDodge`` 识别内核：Boss/精英筛选、
技能开始消息、出招动作、特效映射、形状/方向/落点、是否覆盖角色。
识别到技能立即打印，不暂停攻击、不走位、不写游戏内存。

旧的详细采集循环仍可通过 ``--collect`` 使用（Buff、CurrentSkill、
原始特效全量落盘）。实时识别模式只把原始信号写 ``events.jsonl``，
控制台只打印识别结果。

用法::

  python tools/skill_cast_probe.py --pid 12345 --interval 0.3
  python tools/skill_cast_probe.py --pid 12345 --interval 0.3 --snapshot-interval 0.5
  python tools/skill_cast_probe.py --pid 12345 --collect --duration 600
  python tools/skill_cast_probe.py --pid 12345 --all-units --name 藏六元龟

输出目录 ``runtime/reports/skill_probe_YYYYMMDD_HHMMSS/``：

- ``recognitions.jsonl``：实时识别出的技能（含覆盖判断）；
- ``events.jsonl``：技能开始/出招/特效原始信号；
- ``catalog.json``：本次目标单位；
- ``session.json``：会话参数、轮询耗时与统计。

@author by zb
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.paths import local_root

from tools import live_combat  # noqa: E402
from app.core.dungeon_dodge import DungeonDodge  # noqa: E402
from tools.mail_object_reader import _read_ptr  # noqa: E402
from tools.skill_catalog import SkillCatalog, skill_details, token_candidates  # noqa: E402
from tools.skill_runtime import (  # noqa: E402
    BuffReader,
    SkillStartReader,
    SkillStateReader,
)
from tools.task_live_reader import (  # noqa: E402
    layout_from_reflection,
    read_bound_task_state,
    read_live_task_state,
)

CAST_GROUP_SECONDS = 1.5
SNAPSHOT_SECONDS = 1.0


def _iso_now() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if isinstance(value, str):
            return int(value, 0)
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_entities(entities: Any) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    rows: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for row in entities or []:
        if not isinstance(row, dict):
            continue
        try:
            fields = json.loads(str(row.get("fields") or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(fields, dict):
            rows.append((row, fields))
    return rows


def _player_position(
    pm: Any, bridge: Any, layout: Any, scene: int
) -> tuple[float, float, float] | None:
    try:
        from tools.live_movement import read_rendered_player_binding

        binding = read_rendered_player_binding(
            pm, bridge, layout, scene_address=scene
        )
        return tuple(float(value) for value in binding.position)
    except Exception:  # noqa: BLE001
        return None


def _distance(a: Any, b: Any) -> float | None:
    try:
        if not a or not b or len(a) < 3 or len(b) < 3:
            return None
        return round(
            ((float(a[0]) - float(b[0])) ** 2 + (float(a[2]) - float(b[2])) ** 2)
            ** 0.5,
            2,
        )
    except (TypeError, ValueError):
        return None


def _is_target(
    catalog: SkillCatalog,
    fields: dict[str, Any],
    pm: Any,
    args: argparse.Namespace,
    hp_cache: dict[tuple[int, int], int],
) -> bool:
    config_id = _to_int(fields.get("config_id"))
    if args.config_ids and config_id not in args.config_ids:
        return False
    name = str(fields.get("unit_name") or fields.get("config_name") or "")
    if args.names and not any(keyword in name for keyword in args.names):
        return False
    if args.all_units:
        return True
    if catalog.is_boss_or_elite(config_id):
        return True
    if args.min_hp > 0:
        key = (config_id, _to_int(fields.get("unit_id")))
        if key not in hp_cache:
            address = _to_int(fields.get("unit_address"))
            health = (
                live_combat.read_unit_health(pm, address) if address else None
            )
            hp_cache[key] = int(health[1]) if health else 0
        return hp_cache[key] >= args.min_hp
    return False


def _cast_id(
    cast_state: dict[int, tuple[int, float]],
    address: int,
    now: float,
    counter: int,
) -> tuple[int, int]:
    previous = cast_state.get(address)
    if previous is None or now - previous[1] > CAST_GROUP_SECONDS:
        counter += 1
        cast_state[address] = (counter, now)
        return counter, counter
    cast_state[address] = (previous[0], now)
    return previous[0], counter


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


class _ProbeDodgeHost:
    """DungeonDodge 只读运行所需的最小宿主，不控制角色。"""

    def __init__(self, log_line: Any) -> None:
        self.pid = 0
        self._pm: Any = None
        self._bridge: Any = None
        self._scene_address = 0
        self._position: tuple[float, float, float] = (0.0, 0.0, 0.0)
        self._map_resource_name = None
        self._log_line = log_line

    def _log(self, _section: str, message: str) -> None:
        self._log_line(str(message))

    def _current_map_bounds(self) -> None:
        return None

    def _tick_position(self) -> tuple[float, float, float]:
        return self._position

    def _combat_event(self, *args: Any, **kwargs: Any) -> None:
        pass


class _RecognitionDungeonDodge(DungeonDodge):
    """把副本挂机的技能识别内核跑成只读监听。

    复用 ``DungeonDodge`` 的 Boss/精英筛选、技能开始消息、出招动作、
    特效映射、形状/方向/落点与覆盖判断；``read_only`` 会在识别后直接
    返回，不暂停攻击、不走位、不瞬移。
    """

    PRIME_CAST_BASELINE = True

    def __init__(self, catalog: Any, emit: Any, log_line: Any) -> None:
        self._emit_event = emit
        self._log_line = log_line
        self._units_by_address: dict[int, dict[str, Any]] = {}
        host = _ProbeDodgeHost(log_line)
        run = SimpleNamespace(point={"position": (0.0, 0.0, 0.0)}, stage=None)
        super().__init__(catalog, run, host)
        self.read_only = True

    def feed(
        self,
        pm: Any,
        bridge: Any,
        player: Any,
        entities: Any,
        scene_address: int,
        hero: int,
        now: float,
    ) -> dict[str, Any]:
        units: dict[int, dict[str, Any]] = {}
        for row, fields in _parse_entities(entities):
            address = _to_int(fields.get("unit_address"))
            if not address:
                continue
            units[address] = {
                "name": str(
                    fields.get("unit_name")
                    or fields.get("config_name")
                    or row.get("name")
                    or "?"
                ),
                "config_id": _to_int(fields.get("config_id")),
                "unit_id": _to_int(fields.get("unit_id")),
                "position": fields.get("position"),
                "address": f"0x{address:X}",
            }
        self._units_by_address = units
        host = self.host
        host.pid = int(getattr(pm, "process_id", 0) or 0)
        host._pm = pm
        host._bridge = bridge
        host._scene_address = int(scene_address or 0)
        host._position = player
        self._pm = pm
        self._bridge = bridge
        self._player = player
        return self.tick(
            pm,
            bridge,
            player,
            entities,
            now=now,
            scene_address=scene_address,
            hero=hero,
        )

    def _unit_info(self, address: int) -> dict[str, Any]:
        info = self._units_by_address.get(int(address or 0))
        return dict(info) if info else {"address": f"0x{int(address or 0):X}"}

    def _emit(self, record: dict[str, Any]) -> None:
        try:
            self._emit_event(record)
        except Exception:  # noqa: BLE001 — 监听写入失败不能影响只读识别。
            pass

    def _log_skill_category(self, zone: dict[str, Any], *, source: str) -> None:
        # 统一由 ``SkillDodge._report_recognition`` 输出完整识别行，
        # 避免同一技能在控制台打印两条。
        self._with_skill_category(zone)

    def _register_cast(
        self,
        pm: Any,
        cast: dict[str, Any],
        source_position: Any,
        now: float,
        player: Any = None,
        *,
        source_address: int = 0,
    ) -> None:
        skill_id = int(cast.get("skill_id") or 0)
        skill = self.catalog.skill(skill_id)
        is_anim = cast.get("source") == "anim"
        self._emit(
            {
                "kind": "skill_anim" if is_anim else "skill_start",
                "time": _iso_now(),
                "unit": self._unit_info(source_address),
                "skill": {
                    "skill_id": skill_id,
                    "name": skill.name if skill else "",
                    **(skill_details(skill) if skill else {}),
                },
                "cast": cast,
                "source_position": source_position,
                "player_distance": _distance(player, source_position),
            }
        )
        super()._register_cast(
            pm,
            cast,
            source_position,
            now,
            player,
            source_address=source_address,
        )

    def _register(
        self,
        effect: dict[str, Any],
        source_position: Any,
        now: float,
        player: Any = None,
        *,
        source_address: int = 0,
    ) -> None:
        path = str(effect.get("path") or "")
        try:
            hint = self.catalog.effect_hint(path)
        except Exception:  # noqa: BLE001
            hint = {}
        self._emit(
            {
                "kind": "effect",
                "time": _iso_now(),
                "unit": self._unit_info(source_address),
                "effect": effect,
                "hint": {
                    "exact_skill_id": hint.get("exact_skill_id"),
                    "exact_skill_name": hint.get("exact_skill_name"),
                    "warning": hint.get("warning"),
                    "skill_family": hint.get("skill_family"),
                },
                "source_position": source_position,
                "player_distance": _distance(player, source_position),
            }
        )
        super()._register(
            effect,
            source_position,
            now,
            player,
            source_address=source_address,
        )

    def _on_recognition(
        self,
        zone: dict[str, Any],
        player: Any,
        inside: bool,
        distance: float | None,
        line: str,
    ) -> None:
        skill_id = int(zone.get("skill_id") or 0)
        skill = self.catalog.skill(skill_id) if skill_id else None
        self._emit(
            {
                "kind": "recognized",
                "time": _iso_now(),
                "unit": self._unit_info(int(zone.get("source_address") or 0)),
                "skill": {
                    "skill_id": skill_id,
                    "name": skill.name if skill else str(zone.get("label") or ""),
                    "description": getattr(skill, "description", "") if skill else "",
                    "shape": zone.get("shape"),
                    "shape_params": list(getattr(skill, "shape_params", ()) or ())
                    if skill
                    else [],
                    "action_seconds": getattr(skill, "action_seconds", None) if skill else None,
                    "hit_seconds": getattr(skill, "hit_seconds", None) if skill else None,
                    "category": zone.get("skill_category"),
                },
                "zone": {
                    "center": zone.get("_center") or zone.get("center"),
                    "radius": zone.get("radius"),
                    "length": zone.get("length"),
                    "width": zone.get("width"),
                    "axis": zone.get("axis"),
                    "source": zone.get("recognition_source"),
                    "warning": bool(zone.get("warning")),
                    "ground_bomb": bool(zone.get("ground_bomb")),
                },
                "inside": bool(inside),
                "player": player,
                "distance": distance,
                "line": line,
            }
        )


def _recognition_loop(
    args: argparse.Namespace,
    catalog: Any,
    pm: Any,
    bridge: Any,
    layout: Any,
    state: Any,
    hero_address: int,
    output_dir: Path,
) -> int:
    """只读实时识别：按 interval 轮询，技能一出现就打印识别结果。"""
    started = time.monotonic()
    started_text = _iso_now()
    events_path = output_dir / "events.jsonl"
    recognitions_path = output_dir / "recognitions.jsonl"
    snapshot_interval = (
        args.snapshot_interval
        if args.snapshot_interval and args.snapshot_interval > 0
        else args.interval
    )
    counts: Counter[str] = Counter()
    skill_counts: Counter[str] = Counter()
    coverage_counts: Counter[str] = Counter()
    seen_targets: dict[int, dict[str, Any]] = {}
    slow_loops = 0
    slow_snapshots = 0
    loops = 0
    max_loop = 0.0
    max_tick = 0.0
    max_snapshot = 0.0
    slow_log_at = 0.0
    reason = "duration"
    snapshot_lock = threading.Lock()
    snapshot_state: dict[str, Any] = {
        "state": state,
        "player": _player_position(pm, bridge, layout, state.scene_address),
        "hero": int(hero_address or 0),
        "scene": int(state.scene_address or 0),
        "at": time.monotonic(),
        "cost": 0.0,
        "count": 0,
        "scene_changed": False,
    }
    stop_snapshot = threading.Event()

    def log_line(message: str) -> None:
        print(f"[{_iso_now()[11:]}] {message}", flush=True)

    def snapshot_worker() -> None:
        """独立线程刷新场景单位；单次内存读取再慢也不能卡住识别循环。"""
        current = state
        while not stop_snapshot.is_set():
            started_at = time.monotonic()
            try:
                bound = read_bound_task_state(
                    pm,
                    layout,
                    scene=current.scene_address,
                    unit_component=current.unit_component_address,
                    task_component=current.task_component_address,
                )
                new_state = (
                    bound if bound is not None else read_live_task_state(pm, layout)
                )
            except Exception:  # noqa: BLE001 — 单次读取失败继续下一轮。
                time.sleep(max(0.2, snapshot_interval))
                continue
            cost = time.monotonic() - started_at
            scene = int(new_state.scene_address or 0)
            with snapshot_lock:
                previous_scene = int(snapshot_state["scene"] or 0)
                new_hero = int(snapshot_state["hero"] or 0)
            if scene and scene != previous_scene:
                new_hero = _read_ptr(pm, scene + 104)
            new_player = (
                _player_position(pm, bridge, layout, scene) if scene else None
            )
            current = new_state
            with snapshot_lock:
                snapshot_state.update(
                    state=new_state,
                    player=new_player,
                    hero=new_hero,
                    scene=scene,
                    at=time.monotonic(),
                    cost=cost,
                    count=int(snapshot_state["count"]) + 1,
                    scene_changed=(scene != previous_scene),
                )
            time.sleep(max(0.1, snapshot_interval))

    with events_path.open("w", encoding="utf-8") as events_file, \
            recognitions_path.open("w", encoding="utf-8") as recognition_file:

        def emit(record: dict[str, Any]) -> None:
            line = json.dumps(record, ensure_ascii=False) + "\n"
            events_file.write(line)
            events_file.flush()
            kind = str(record.get("kind") or "")
            counts[kind] += 1
            if kind == "recognized":
                recognition_file.write(line)
                recognition_file.flush()
                skill = record.get("skill") or {}
                skill_id = int(skill.get("skill_id") or 0)
                skill_counts[str(skill_id)] += 1
                coverage_counts["覆盖" if record.get("inside") else "未覆盖"] += 1

        recognizer = _RecognitionDungeonDodge(catalog, emit, log_line)
        snapshot_thread = threading.Thread(
            target=snapshot_worker,
            name="skill-probe-snapshot",
            daemon=True,
        )
        snapshot_thread.start()
        print(
            f"[技能识别] 只读监听已启动：间隔 {args.interval:g}s，"
            f"快照 {snapshot_interval:g}s；按 Boss/精英 + 30m 内实体扫描",
            flush=True,
        )
        last_snapshot_count = 0
        try:
            while True:
                loop_started = time.monotonic()
                if args.stop_file is not None and args.stop_file.exists():
                    reason = "stop-file"
                    break
                if args.duration and loop_started - started >= args.duration:
                    break
                with snapshot_lock:
                    snap = dict(snapshot_state)
                    snapshot_state["scene_changed"] = False
                if int(snap["count"]) != last_snapshot_count:
                    last_snapshot_count = int(snap["count"])
                    max_snapshot = max(max_snapshot, float(snap["cost"]))
                    if float(snap["cost"]) >= 1.0:
                        slow_snapshots += 1
                        log_line(
                            f"快照读取 {float(snap['cost']):.2f}s，"
                            "识别继续使用上一次单位列表"
                        )
                    for _row, fields in _parse_entities(snap["state"].entities):
                        config_id = _to_int(fields.get("config_id"))
                        if config_id and config_id not in seen_targets:
                            seen_targets[config_id] = catalog.target_summary(config_id)
                if snap["scene_changed"]:
                    recognizer.reset()
                tick_started = time.monotonic()
                if snap["player"] is not None and snap["scene"] and snap["hero"]:
                    recognizer.feed(
                        pm,
                        bridge,
                        snap["player"],
                        snap["state"].entities,
                        snap["scene"],
                        snap["hero"],
                        time.monotonic(),
                    )
                tick_cost = time.monotonic() - tick_started
                loop_cost = time.monotonic() - loop_started
                loops += 1
                max_tick = max(max_tick, tick_cost)
                max_loop = max(max_loop, loop_cost)
                now = time.monotonic()
                if loop_cost > args.interval * 1.5:
                    slow_loops += 1
                    if now - slow_log_at >= 5.0:
                        slow_log_at = now
                        log_line(
                            f"慢轮询 {loop_cost:.2f}s"
                            f"（识别 {tick_cost:.2f}s），"
                            "可调大 --interval"
                        )
                age = now - float(snap["at"])
                if age > max(2.0, snapshot_interval * 3) and now - slow_log_at >= 5.0:
                    slow_log_at = now
                    log_line(
                        f"单位快照 {age:.1f}s 未更新，识别仍按已知 Boss/特效继续"
                    )
                time.sleep(max(0.02, args.interval - (time.monotonic() - loop_started)))
        except KeyboardInterrupt:
            reason = "keyboard-interrupt"
            print("\n[技能识别] 收到 Ctrl+C，正在收尾...", flush=True)
        finally:
            stop_snapshot.set()
            snapshot_thread.join(timeout=1.0)
            if args.stop_file is not None:
                try:
                    args.stop_file.unlink(missing_ok=True)
                except OSError:
                    pass
    summary = {
        "mode": "recognize",
        "pid": args.pid,
        "started": started_text,
        "ended": _iso_now(),
        "duration_seconds": round(time.monotonic() - started, 2),
        "interval": args.interval,
        "snapshot_interval": snapshot_interval,
        "reason": reason,
        "loops": loops,
        "slow_loops": slow_loops,
        "slow_snapshots": slow_snapshots,
        "max_loop_seconds": round(max_loop, 3),
        "max_tick_seconds": round(max_tick, 3),
        "max_snapshot_seconds": round(max_snapshot, 3),
        "events": dict(counts.most_common()),
        "recognized_skills": dict(skill_counts.most_common()),
        "coverage": dict(coverage_counts.most_common()),
        "targets": list(seen_targets.values()),
    }
    _write_json(output_dir / "session.json", summary)
    _write_json(output_dir / "catalog.json", list(seen_targets.values()))
    print(
        f"[技能识别] 结束：识别 {sum(skill_counts.values())} 次技能，"
        f"{len(seen_targets)} 个目标，输出 {output_dir}",
        flush=True,
    )
    for skill_id, count in skill_counts.most_common(10):
        skill = catalog.skill(int(skill_id)) if skill_id.isdigit() else None
        print(
            f"  {count:4d}  {skill_id} "
            f"{(skill.description if skill else '')}",
            flush=True,
        )
    return 0


def _wait_for_scene(
    pm: Any, layout: Any, wait_seconds: float, stop_file: Path | None = None
) -> Any:
    """等待玩家进入角色（GameScene 出现）。``wait_seconds=0`` 表示一直等。"""
    deadline = None if wait_seconds <= 0 else time.monotonic() + wait_seconds
    last_note = 0.0
    while True:
        state = read_live_task_state(pm, layout)
        if state.scene_address:
            return state
        if stop_file is not None and stop_file.exists():
            return state
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            return state
        if now - last_note >= 5.0:
            last_note = now
            print("[技能采集] 等待进入角色（GameScene）...")
        time.sleep(2.0)


def main() -> int:
    parser = argparse.ArgumentParser(description="精英/Boss 技能施放采集探针（只读）")
    parser.add_argument("--pid", type=int, required=True, help="游戏进程 PID")
    parser.add_argument(
        "--inject", action="store_true", help="bridge 未加载时允许注入（默认只连已加载的）"
    )
    parser.add_argument("--interval", type=float, default=0.5, help="轮询间隔（秒）")
    parser.add_argument(
        "--snapshot-interval", type=float, default=1.0,
        help="场景/单位快照刷新间隔（秒，0=跟随 --interval；默认 1.0，降低与挂机助手争抢读取）",
    )
    parser.add_argument(
        "--collect", action="store_true",
        help="使用旧的详细采集循环（默认使用只读实时技能识别监听）",
    )
    parser.add_argument("--duration", type=float, default=0.0, help="采集时长（秒，0=一直跑）")
    parser.add_argument("--output", type=Path, default=None, help="输出目录")
    parser.add_argument("--all-units", action="store_true", help="采集所有怪物，不只 Boss/精英")
    parser.add_argument(
        "--config-id", type=int, action="append", default=[], dest="config_ids",
        help="只采集指定单位配置 ID（可重复）",
    )
    parser.add_argument(
        "--name", action="append", default=[], dest="names",
        help="只采集名称包含该关键字的单位（可重复）",
    )
    parser.add_argument(
        "--min-hp", type=int, default=0,
        help="未标注 Boss/精英时，最大生命达到该值也采集（0=关闭）",
    )
    parser.add_argument("--max-targets", type=int, default=32, help="每轮最多采集多少个单位")
    parser.add_argument(
        "--no-skill-state", action="store_true", help="只采集特效，不读 CurrentSkill"
    )
    parser.add_argument(
        "--no-skill-start", action="store_true",
        help="不读 USkillComponent 的技能开始消息（默认开启，最可靠的技能信号）",
    )
    parser.add_argument(
        "--no-buffs", action="store_true", help="不采集 Buff"
    )
    parser.add_argument(
        "--all-buffs", action="store_true",
        help="上报所有新增 Buff（默认只报能映射到技能或红圈预警的）",
    )
    parser.add_argument(
        "--player-skills", action="store_true",
        help="同时采集玩家自己的技能开始（用于验证读取链路）",
    )
    parser.add_argument(
        "--wait-scene", type=float, default=120.0,
        help="启动时等待进入角色的秒数（0=一直等，默认 120）",
    )
    parser.add_argument("--config-dir", type=Path, default=None, help="离线配置表目录")
    parser.add_argument(
        "--stop-file", type=Path, default=None,
        help="该文件一旦出现就优雅退出（dev 面板停止采集用，保证写出 session.json）",
    )
    args = parser.parse_args()

    from memory.xyjz_bridge import BUILD_ID, XyjzBridge, ensure_bridge
    from memory.session import ProcessSession

    print(f"[技能采集] 连接 PID {args.pid}（bridge build {BUILD_ID}）...")
    try:
        if args.inject:
            bridge, info = ensure_bridge(
                args.pid, log=lambda message: print("[bridge]", message)
            )
        else:
            bridge = XyjzBridge(args.pid)
            bridge.open()
            info = bridge.ping(timeout=2.0)
    except Exception as exc:  # noqa: BLE001
        print(f"[技能采集] bridge 未就绪：{exc}")
        print("提示：先在 dev 面板连接该 PID，或加 --inject 让探针自行注入。")
        return 2
    print(
        f"[技能采集] bridge 就绪 build={info.build_id} 协议={info.protocol_version} "
        f"GameAssembly=0x{info.game_assembly_base:X}"
    )

    catalog = SkillCatalog.load(args.config_dir)
    print(
        f"[技能采集] 配置目录 {catalog.config_dir}："
        f"技能 {len(catalog.skills)} 条，单位 {len(catalog.units)} 条，"
        f"特效资源 {len(catalog.effect_paths)} 条"
    )

    session = ProcessSession(args.pid, allow_writes=False).open()
    pm = session.require_open()
    output_dir = args.output or (
        local_root(ROOT)
        / "runtime"
        / "reports"
        / f"skill_probe_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    events_path = output_dir / "events.jsonl"
    print(f"[技能采集] 输出目录 {output_dir}")

    layout = layout_from_reflection(bridge.task_reflect())
    state = read_live_task_state(pm, layout)
    if not state.scene_address:
        print(
            f"[技能采集] 尚未进入角色，等待 GameScene"
            f"（{args.wait_scene:g} 秒，0=一直等）..."
        )
        state = _wait_for_scene(pm, layout, args.wait_scene, args.stop_file)
    if not state.scene_address:
        print("[技能采集] 未进入角色或收到停止请求；请进入角色后重跑")
        session.close()
        bridge.close()
        return 2
    print(
        f"[技能采集] GameScene=0x{state.scene_address:X} "
        f"UnitComponent=0x{state.unit_component_address:X}"
    )

    if not args.collect:
        hero_address = _read_ptr(pm, state.scene_address + 104)
        try:
            return _recognition_loop(
                args,
                catalog,
                pm,
                bridge,
                layout,
                state,
                hero_address,
                output_dir,
            )
        finally:
            session.close()
            bridge.close()

    started = time.monotonic()
    started_text = _iso_now()
    next_snapshot = 0.0
    since: dict[int, int] = {}
    last_skill: dict[int, int] = {}
    cast_state: dict[int, tuple[int, float]] = {}
    cast_counter = 0
    hp_cache: dict[tuple[int, int], int] = {}
    targets: dict[int, dict[str, Any]] = {}
    effect_counts: Counter[str] = Counter()
    family_counts: Counter[str] = Counter()
    warning_counts: Counter[str] = Counter()
    player_position: tuple[float, float, float] | None = None
    reader = None if args.no_skill_state else SkillStateReader(pm, bridge, catalog)
    starter = None if args.no_skill_start else SkillStartReader(pm)
    buff_reader = None if args.no_buffs else BuffReader(pm)
    skill_start_counts: Counter[str] = Counter()
    buff_counts: Counter[str] = Counter()
    warning_buff_counts: Counter[str] = Counter()
    hero_address = _read_ptr(pm, state.scene_address + 104)
    last_scene = state.scene_address
    if reader is not None:
        print(
            "[技能采集] CurrentSkill 读取已开启（反射 MartialComponent）；读不到会自动跳过。"
        )
    if starter is not None:
        print("[技能采集] 技能开始消息读取已开启（USkillComponent.CacheSkillStartMessage）。")
    if buff_reader is not None:
        print("[技能采集] Buff 读取已开启（默认只报能映射到技能/红圈的）。")
    reason = "duration"

    try:
        with events_path.open("w", encoding="utf-8") as events_file:
            def emit(record: dict[str, Any], line: str = "") -> None:
                events_file.write(json.dumps(record, ensure_ascii=False) + "\n")
                events_file.flush()
                if line:
                    print(line)

            def emit_buffs(
                unit_address: int,
                unit_name: str,
                config_id: int,
                unit_fields: dict[str, Any],
            ) -> None:
                if buff_reader is None or not unit_address:
                    return
                for buff in buff_reader.read(unit_address):
                    buff_config = int(buff.get("config_id") or 0)
                    skill = catalog.buff_skill(buff_config)
                    path = catalog.buff_effects.get(buff_config, "")
                    hint = catalog.effect_hint(path) if path else None
                    is_warning = bool(hint and hint["warning"])
                    if not args.all_buffs and skill is None and not is_warning:
                        continue
                    buff_counts[str(buff_config)] += 1
                    if is_warning:
                        warning_buff_counts[str(buff_config)] += 1
                    position = unit_fields.get("position")
                    record = {
                        "kind": "buff",
                        "time": _iso_now(),
                        "elapsed": round(time.monotonic() - started, 3),
                        "unit": {
                            "name": unit_name,
                            "config_id": config_id,
                            "unit_id": _to_int(unit_fields.get("unit_id")),
                            "address": f"0x{unit_address:X}",
                            "position": position,
                            "player_distance": _distance(player_position, position),
                        },
                        "buff": {
                            "key": buff.get("key"),
                            "buff_id": buff.get("buff_id"),
                            "config_id": buff_config,
                            "source_unit_id": buff.get("source_unit_id"),
                            "expire_time": buff.get("expire_time"),
                            "effect_path": path,
                            "warning": is_warning,
                            "warning_radius": (
                                hint["warning_radius"] if is_warning and hint else None
                            ),
                        },
                        "skill": {
                            "skill_id": skill.skill_id if skill else 0,
                            "name": skill.name if skill else "",
                            "source": "buff",
                            **(
                                skill_details(skill)
                                if skill
                                else {
                                    "description": "",
                                    "action_seconds": 0.0,
                                    "hit_seconds": 0.0,
                                    "target_count": 0,
                                    "shape_params": [],
                                    "target_buffs": [],
                                    "self_buffs": [],
                                }
                            ),
                        },
                    }
                    skill_note = (
                        f"{skill.name}({skill.skill_id}) {skill.description} "
                        f"读条={skill.action_seconds}s 命中={skill.hit_seconds}s"
                        if skill
                        else "未映射技能"
                    )
                    warning_note = (
                        f" 红圈半径≈{hint['warning_radius']:.0f}m"
                        if is_warning and hint
                        else ""
                    )
                    emit(
                        record,
                        f"[{record['time'][11:]}] {unit_name}({config_id}) "
                        f"新增Buff {buff_config} → {skill_note}{warning_note}",
                    )

            def emit_skill_start(
                unit_address: int,
                unit_name: str,
                config_id: int,
                unit_fields: dict[str, Any],
                cast: dict[str, Any],
            ) -> None:
                nonlocal cast_counter
                skill_id = int(cast.get("skill_id") or 0)
                skill = catalog.skill(skill_id)
                cast_counter += 1
                this_cast = cast_counter
                cast_state[unit_address] = (this_cast, time.monotonic())
                skill_start_counts[str(skill_id)] += 1
                unit_id = _to_int(unit_fields.get("unit_id"))
                attacker_id = _to_int(cast.get("attacker_id"))
                position = unit_fields.get("position")
                record = {
                    "kind": "skill_start",
                    "time": _iso_now(),
                    "elapsed": round(time.monotonic() - started, 3),
                    "cast_id": this_cast,
                    "unit": {
                        "name": unit_name,
                        "config_id": config_id,
                        "unit_id": unit_id,
                        "address": f"0x{unit_address:X}",
                        "position": position,
                        "player_distance": _distance(player_position, position),
                    },
                    "skill": {
                        "skill_id": skill_id,
                        "name": skill.name if skill else "",
                        "cooldown_ms": skill.cooldown_ms if skill else None,
                        "target_type": skill.target_type if skill else None,
                        "source": "skill_start",
                        "rpc_id": cast.get("rpc_id"),
                        "attacker_id": attacker_id,
                        "attacker_mismatch": bool(
                            attacker_id and unit_id and attacker_id != unit_id
                        ),
                        "target_id": cast.get("target_id"),
                        "cast_position": [cast.get("x"), cast.get("z")],
                        "action_time": cast.get("action_time"),
                        "hit_time": cast.get("hit_time"),
                        "skill_resource": cast.get("skill_resource"),
                        "dir": [cast.get("dir_x"), cast.get("dir_z")],
                        "is_first": cast.get("is_first"),
                        **(
                            skill_details(skill)
                            if skill
                            else {
                                "description": "",
                                "action_seconds": 0.0,
                                "hit_seconds": 0.0,
                                "target_count": 0,
                                "shape_params": [],
                                "target_buffs": [],
                                "self_buffs": [],
                            }
                        ),
                    },
                }
                name_note = (
                    f"{skill.name}({skill_id})" if skill else f"技能 {skill_id}"
                )
                distance_note = (
                    f" 距离={record['unit']['player_distance']}m"
                    if record["unit"]["player_distance"] is not None
                    else ""
                )
                emit(
                    record,
                    f"[{record['time'][11:]}] {unit_name}({config_id}) "
                    f"技能开始 {name_note} rpc={cast.get('rpc_id')} "
                    f"动作={cast.get('action_time')}ms "
                    f"命中={cast.get('hit_time')}ms{distance_note} "
                    f"目标={cast.get('target_id')}",
                )

            while True:
                now = time.monotonic()
                if args.stop_file is not None and args.stop_file.exists():
                    reason = "stop-file"
                    break
                if args.duration and now - started >= args.duration:
                    break
                if now >= next_snapshot:
                    bound = read_bound_task_state(
                        pm,
                        layout,
                        scene=state.scene_address,
                        unit_component=state.unit_component_address,
                        task_component=state.task_component_address,
                    )
                    if bound is not None:
                        state = bound
                    else:
                        state = read_live_task_state(pm, layout)
                    next_snapshot = now + SNAPSHOT_SECONDS
                    player_position = _player_position(
                        pm, bridge, layout, state.scene_address
                    )
                    if state.scene_address != last_scene:
                        # 切图后场景/单位地址全部失效，清掉缓存与上一条技能消息。
                        last_scene = state.scene_address
                        hero_address = _read_ptr(pm, state.scene_address + 104)
                        since.clear()
                        cast_state.clear()
                        if starter is not None:
                            starter.reset()
                        if buff_reader is not None:
                            buff_reader.reset()
                if buff_reader is not None and hero_address:
                    emit_buffs(
                        hero_address,
                        "玩家",
                        0,
                        {
                            "unit_id": 0,
                            "position": player_position,
                            "unit_address": f"0x{hero_address:X}",
                        },
                    )
                if args.player_skills and starter is not None and hero_address:
                    hero_cast = starter.read(hero_address)
                    if hero_cast:
                        emit_skill_start(
                            hero_address,
                            "玩家",
                            0,
                            {
                                "unit_id": 0,
                                "position": player_position,
                                "unit_address": f"0x{hero_address:X}",
                            },
                            hero_cast,
                        )
                selected = 0
                for row, fields in _parse_entities(state.entities):
                    if fields.get("config_type") != 3 or fields.get("is_dead"):
                        continue
                    if not _is_target(catalog, fields, pm, args, hp_cache):
                        continue
                    if selected >= args.max_targets:
                        break
                    selected += 1
                    config_id = _to_int(fields.get("config_id"))
                    address = _to_int(fields.get("unit_address"))
                    unit_name = str(
                        fields.get("unit_name")
                        or fields.get("config_name")
                        or row.get("name")
                        or "?"
                    )
                    if config_id not in targets:
                        targets[config_id] = catalog.target_summary(config_id)
                        targets[config_id]["runtime_name"] = unit_name
                        family = targets[config_id]["skill_family"]
                        family_note = ", ".join(
                            dict.fromkeys(item["name"] for item in family)
                        ) or "未映射"
                        print(f"[技能采集] 目标 {unit_name}({config_id}) 技能组：{family_note}")
                        for item in family:
                            print(
                                f"    {item['skill_id']} {item['name']} "
                                f"{item['description']} 读条={item['action_seconds']}s "
                                f"命中={item['hit_seconds']}s"
                            )
                    if reader is not None and address:
                        skill = reader.read(address, config_id)
                        if skill is not None and last_skill.get(address) != skill.skill_id:
                            last_skill[address] = skill.skill_id
                            record = {
                                "kind": "skill_state",
                                "time": _iso_now(),
                                "elapsed": round(time.monotonic() - started, 3),
                                "unit": {
                                    "name": unit_name,
                                    "config_id": config_id,
                                    "unit_id": _to_int(fields.get("unit_id")),
                                    "address": f"0x{address:X}",
                                    "position": fields.get("position"),
                                },
                                "skill": {
                                    "skill_id": skill.skill_id,
                                    "name": skill.name,
                                    "cooldown_ms": skill.cooldown_ms,
                                    "target_type": skill.target_type,
                                    "source": "martial",
                                    "confidence": "heuristic",
                                },
                            }
                            events_file.write(
                                json.dumps(record, ensure_ascii=False) + "\n"
                            )
                            events_file.flush()
                            print(
                                f"[{record['time'][11:]}] {unit_name}({config_id}) "
                                f"CurrentSkill {skill.name} ({skill.skill_id})"
                            )
                    if not address:
                        continue
                    cast = starter.read(address) if starter is not None else None
                    if cast:
                        emit_skill_start(address, unit_name, config_id, fields, cast)
                    max_key, effects = live_combat.read_warning_effects(
                        pm, address, since.get(address)
                    )
                    since[address] = max_key
                    for effect in effects:
                        path = str(effect.get("path") or "")
                        if not path:
                            continue
                        hint = catalog.effect_hint(path)
                        this_cast, cast_counter = _cast_id(
                            cast_state, address, time.monotonic(), cast_counter
                        )
                        record = {
                            "kind": "effect",
                            "time": _iso_now(),
                            "elapsed": round(time.monotonic() - started, 3),
                            "cast_id": this_cast,
                            "unit": {
                                "name": unit_name,
                                "config_id": config_id,
                                "unit_id": _to_int(fields.get("unit_id")),
                                "address": f"0x{address:X}",
                                "position": fields.get("position"),
                                "player_distance": _distance(
                                    player_position, fields.get("position")
                                ),
                            },
                            "effect": {
                                "path": path,
                                "center": effect.get("center"),
                                "unit_position": effect.get("unit_position"),
                                "scale": effect.get("scale"),
                                "owner": f"0x{int(effect.get('owner') or 0):X}",
                                "res_id": hint["effect_res_id"],
                                "warning": hint["warning"],
                                "warning_radius": hint["warning_radius"],
                                "is_buff": hint["is_buff"],
                                "buff_ids": hint["buff_ids"],
                            },
                            "skill": {
                                "tokens": [
                                    token for token in token_candidates(path)
                                ],
                                "family": hint["skill_family"],
                                "names": hint["skill_names"],
                                "ids": hint["skill_ids"],
                                "exact_skill_id": hint["exact_skill_id"],
                                "exact_skill_name": hint["exact_skill_name"],
                                "exact_confidence": hint["exact_confidence"],
                                "variant_index": hint["variant_index"],
                                "exact_detail": (
                                    skill_details(
                                        catalog.skill(hint["exact_skill_id"])
                                    )
                                    if catalog.skill(hint["exact_skill_id"])
                                    else None
                                ),
                            },
                        }
                        events_file.write(json.dumps(record, ensure_ascii=False) + "\n")
                        events_file.flush()
                        effect_counts[path] += 1
                        if hint["skill_family"]:
                            family_counts[hint["skill_family"]] += 1
                        if hint["warning"]:
                            warning_counts[path] += 1
                        family = hint["skill_family"] or (
                            "红圈预警" if hint["warning"] else "未知特效"
                        )
                        exact_note = ""
                        if hint.get("exact_skill_id"):
                            exact = catalog.skill(hint["exact_skill_id"])
                            exact_note = (
                                f" → {hint['exact_skill_name']}"
                                f"({hint['exact_skill_id']})"
                            )
                            if exact is not None:
                                exact_note += (
                                    f" [{exact.description} 读条={exact.action_seconds}s"
                                    f" 命中={exact.hit_seconds}s]"
                                )
                        warning_note = (
                            f" 预警半径≈{hint['warning_radius']:.0f}m"
                            if hint["warning"]
                            else ""
                        )
                        distance_note = (
                            f" 距离={record['unit']['player_distance']}m"
                            if record["unit"]["player_distance"] is not None
                            else ""
                        )
                        print(
                            f"[{record['time'][11:]}] {unit_name}({config_id}) "
                            f"cast#{this_cast} {path} 技能={family}{exact_note}"
                            f"{distance_note}{warning_note}"
                        )
                    emit_buffs(address, unit_name, config_id, fields)
                remaining = args.interval - (time.monotonic() - now)
                time.sleep(max(0.05, remaining))
    except KeyboardInterrupt:
        reason = "keyboard-interrupt"
        print("\n[技能采集] 收到 Ctrl+C，正在收尾...")
    finally:
        if args.stop_file is not None:
            try:
                args.stop_file.unlink(missing_ok=True)
            except OSError:
                pass
        ended_text = _iso_now()
        summary = {
            "pid": args.pid,
            "build_id": info.build_id,
            "protocol_version": info.protocol_version,
            "config_dir": str(catalog.config_dir),
            "started": started_text,
            "ended": ended_text,
            "duration_seconds": round(time.monotonic() - started, 2),
            "interval": args.interval,
            "reason": reason,
            "targets": list(targets.values()),
            "skill_starts": dict(skill_start_counts.most_common()),
            "buff_events": dict(buff_counts.most_common()),
            "warning_buffs": dict(warning_buff_counts.most_common()),
            "effects": dict(effect_counts.most_common()),
            "skill_families": dict(family_counts.most_common()),
            "warnings": dict(warning_counts.most_common()),
        }
        _write_json(output_dir / "catalog.json", list(targets.values()))
        _write_json(output_dir / "session.json", summary)
        print(
            f"[技能采集] 结束：{sum(effect_counts.values())} 条特效，"
            f"{len(targets)} 个目标，输出 {output_dir}"
        )
        for path, count in effect_counts.most_common(10):
            print(f"  {count:4d}  {path}")
        session.close()
        bridge.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
