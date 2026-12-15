# -*- coding: utf-8 -*-
"""Small live-memory experimental panel for 侠义九州.

Only three capabilities are exposed: map-unit scanning, speed control, and
position movement (selected NPC/monster coordinates or forward drift).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
import traceback
import tkinter as tk
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from tkinter import messagebox, scrolledtext, ttk
from typing import Any, Callable

from common.paths import local_root


ROOT = Path(__file__).resolve().parent
APP_ICON = ROOT / "assets" / "xyjz_dev.ico"
# dev 面板停止技能采集时写这个文件，探针看到后优雅退出并写出 session.json。
SKILL_PROBE_STOP_FILE = local_root(ROOT) / "runtime" / "reports" / ".skill_probe_stop"


@dataclass
class RuntimeState:
    pid: int | None = None
    pm: Any = None
    bridge: Any = None
    game_assembly_base: int = 0
    default_move_speed: float | None = None
    speed_override: float | None = None
    task_layout: Any = None
    scene_address: int = 0
    unit_component_address: int = 0
    task_component_address: int = 0
    player_name: str = ""
    camera_reflection: str | None = None
    default_camera_view: tuple[float, float] | None = None
    select_component_scene: int = 0
    select_component_address: int = 0


class DevPanel(tk.Tk):
    """Explicit controls only. No automatic scans, probes, or mock results."""

    def __init__(self) -> None:
        super().__init__()
        self.title("侠义九州 · 实验研究")
        if APP_ICON.is_file():
            try:
                self.iconbitmap(default=str(APP_ICON))
            except tk.TclError:
                pass
        self.geometry("1120x600")
        self.minsize(1020, 560)
        self._state = RuntimeState()
        self._events: queue.Queue[tuple[str, Any]] = queue.Queue()
        # Tasks only block operations that touch the same state.  Read-only
        # scans and independent writes can proceed together; lifecycle work
        # remains exclusive because it replaces the process handles.
        self._active: dict[str, frozenset[str]] = {}
        self._speed_watch_stop = threading.Event()
        self._speed_watch_thread: threading.Thread | None = None
        self._auto_path_var = tk.BooleanVar(value=False)
        self.auto_name_filter_var = tk.StringVar(value="")
        # 精英处理：不处理 / 避让 / 攻击+躲技能；仇恨半径复用上方输入框。
        self._elite_mode_var = tk.StringVar(value="不处理")
        self._elite_guard: Any = None
        self._elite_error_at = 0.0
        self._skill_catalog: Any = None
        self._skill_dodge: Any = None
        self._auto_attack_stop: threading.Event | None = None
        self._auto_attack_thread: threading.Thread | None = None
        self._move_path: list[tuple[float, float]] = []
        self._move_path_index = 0
        self._move_path_unit = 0
        self._move_path_scene = 0
        self._rows: list[dict[str, Any]] = []
        self._mail_items: list[Any] = []
        self._mail_scene_address = 0
        self._restore_points: deque[tuple[float, float, float]] = deque(maxlen=50)
        self._mail_window: tk.Toplevel | None = None
        self.mail_tree: ttk.Treeview | None = None
        self.mail_count_var = tk.StringVar(value="1")
        self._resource_window: tk.Toplevel | None = None
        self._resource_tree: ttk.Treeview | None = None
        self._resource_summary_var = tk.StringVar(value="")
        self._resource_rows: list[dict[str, Any]] = []
        self._scene_window: tk.Toplevel | None = None
        self._scene_log: scrolledtext.ScrolledText | None = None
        self._scene_map_combo: ttk.Combobox | None = None
        self._scene_map_choices: dict[str, dict[str, Any]] = {}
        self._scene_all_labels: list[str] = []
        self._scene_filter_var = tk.StringVar(value="")
        self._scene_scene_var = tk.StringVar(value="")
        self._scene_resource_var = tk.StringVar(value="")
        self._scene_map_id_var = tk.StringVar(value="")
        self._scene_busy = False
        # NPC 远程任务窗口：对话窗口独立的场景地址与选中 NPC 缓存。
        self._dialog_window: tk.Toplevel | None = None
        self._dialog_tree: ttk.Treeview | None = None
        self._dialog_log: scrolledtext.ScrolledText | None = None
        self._dialog_rows: list[dict[str, Any]] = []
        self._dialog_npc: dict[str, Any] | None = None
        self._dialog_map_combo: ttk.Combobox | None = None
        self._dialog_map_var = tk.StringVar(value="")
        self._dialog_map_choices: dict[str, int] = {}
        self._dialog_map_names: dict[int, str] = {}
        self._dialog_map_id = 0
        self._live_map_cache = 0
        self._live_map_cache_at = 0.0
        self._npc_unit_cache: dict[str, int] = {}
        self._dialog_npc_points: list[dict[str, Any]] = []
        self._dialog_npc_var = tk.StringVar(value="未选择 NPC")
        self._dialog_task_combo: ttk.Combobox | None = None
        self._dialog_task_choices: dict[str, dict[str, Any]] = {}
        self._dialog_task_tree: ttk.Treeview | None = None
        self._dialog_tasks_rows: list[dict[str, Any]] = []
        self._can_get_tasks: set[int] = set()
        self._preferred_task_config = 0
        self._npc_task_catalog: dict[int, list[dict[str, Any]]] = {}
        self._task_by_id: dict[int, dict[str, Any]] = {}
        self._unit_names: dict[int, str] = {}
        self._unit_types: dict[int, int] = {}
        # 打怪任务已试过但没怪刷出的静态刷怪点（config_id -> point_id 集合）。
        self._monster_point_visited: dict[int, set[int]] = {}
        self._full_scene_scan_at = 0.0
        self.dialog_task_var = tk.StringVar(value="")
        self.dialog_server_task_var = tk.StringVar(value="")
        self.dialog_reward_var = tk.StringVar(value="0")
        self.dialog_auto_approach_var = tk.BooleanVar(value=True)
        self.dialog_return_var = tk.BooleanVar(value=True)
        self.dialog_auto_loop_var = tk.BooleanVar(value=False)
        self.dialog_auto_attack_var = tk.BooleanVar(value=False)
        self._auto_task_stop: threading.Event | None = None
        self._auto_task_thread: threading.Thread | None = None
        self._auto_task_button: ttk.Button | None = None
        # 游戏内标记（Boss 仇恨红圈）：从正式面板迁到 dev 面板。
        self._marker_proc: subprocess.Popen | None = None
        self._marker_log: Any = None
        # 技能采集：直接拉起 tools/skill_cast_probe.py，日志回流到独立窗口。
        self._skill_window: tk.Toplevel | None = None
        self._skill_log: scrolledtext.ScrolledText | None = None
        self._skill_proc: subprocess.Popen | None = None
        self._skill_thread: threading.Thread | None = None
        self._skill_out_dir: Path | None = None
        self._skill_start_btn: ttk.Button | None = None
        self._skill_stop_btn: ttk.Button | None = None
        self._skill_status_var = tk.StringVar(value="未开始")
        self._skill_interval_var = tk.StringVar(value="0.3")
        self._skill_all_units_var = tk.BooleanVar(value=True)
        self._skill_player_var = tk.BooleanVar(value=True)
        self._skill_name_var = tk.StringVar(value="")

        self.pid_var = tk.StringVar(value="未连接")
        self.status_var = tk.StringVar(value="等待连接")
        self.instance_var = tk.StringVar(value="")
        self._instance_choices: dict[str, int] = {}
        self._pid_names: dict[int, str] = {}
        self.map_var = tk.StringVar(value="地图：未扫描")
        self.player_var = tk.StringVar(value="角色：未扫描")
        self.speed_var = tk.StringVar(value="8")
        self.drift_var = tk.StringVar(value="5")
        self.x_var = tk.StringVar(value="0")
        self.y_var = tk.StringVar(value="0")
        self.z_var = tk.StringVar(value="0")
        self.world_x_var = tk.StringVar(value="")
        self.world_y_var = tk.StringVar(value="")
        self.world_z_var = tk.StringVar(value="")
        self.world_map_var = tk.StringVar(value="131")
        self._last_player_position: tuple[float, float, float] | None = None
        self.wsp_map_var = tk.StringVar(value="")
        self.wsp_point_var = tk.StringVar(value="")
        self.camera_distance_var = tk.StringVar(value="")
        self.camera_height_var = tk.StringVar(value="")
        self.map_name_var = tk.StringVar(value="")
        self.hate_radius_var = tk.StringVar(value="12")
        self.obstacle_radius_var = tk.StringVar(value="1.5")
        self.obstacle_height_var = tk.StringVar(value="3")
        self.flight_point_name_var = tk.StringVar(value="")
        self._wsp_points: dict[str, list[dict[str, Any]]] = {}

        self._build_ui()
        self._load_static_wsp_points()
        self.refresh_instances(quiet=True)
        self.after(100, self._drain_events)

    def _load_static_wsp_points(self) -> None:
        """Load the static WSP map point tables at startup so the map/point
        dropdowns are usable without a live scan.

        WSP map data under ``data/wsp_points/*.json`` is a bundled static
        resource; selecting a point only needs to fill the X/Y/Z boxes and
        does not require a connected game session.
        """
        from tools.wsp_adapter import load_wsp_points

        self._wsp_points = load_wsp_points()
        maps = sorted(self._wsp_points)
        self.wsp_map_combo["values"] = maps
        if maps:
            self.wsp_map_var.set(maps[0])
            self._select_wsp_map()

    def list_map_npcs(self) -> None:
        """Read and display only the current business map's saved points."""

        def action() -> dict[str, Any]:
            from tools.custom_flight_points import iter_flight_points
            from tools.map_init_capture import read_current_map_context

            pm, bridge = self._require()
            self._events.put(("notice", "地图点位：正在识别当前地图并筛选点位…"))
            reflection = bridge.task_reflect()
            current = read_current_map_context(
                pm,
                reflection,
                scene_address=self._state.scene_address,
            )
            if not current:
                raise RuntimeError("未能读取当前业务地图，请确认角色已经进入地图")
            map_id = int(current["map_id"])
            map_name = str(current.get("map_name") or f"地图{map_id}")
            report = local_root(ROOT) / "runtime" / "reports" / "all_map_npcs.json"
            if not report.is_file():
                raise RuntimeError("未找到 all_map_npcs.json")
            try:
                data = json.loads(report.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise RuntimeError(f"NPC 数据文件读取失败: {exc}") from exc
            points = data.get("points") if isinstance(data, dict) else None
            rows: list[dict[str, Any]] = []
            npc_count = 0
            if isinstance(points, list):
                for point in points:
                    if not isinstance(point, dict) or int(point.get("map_id") or 0) != map_id:
                        continue
                    name = str(point.get("name") or "(无名)")
                    position = tuple(float(value) for value in point.get("position", []))
                    if len(position) != 3:
                        continue
                    rows.append(
                        {
                            "id": f"{map_name}:{name}",
                            "name": name,
                            "state": map_name,
                            "address": "",
                            "fields": json.dumps(
                                {
                                    "kind": "NPC",
                                    "position": position,
                                    "map_id": map_id,
                                    "map_name": map_name,
                                    "npc_name": name,
                                },
                                ensure_ascii=False,
                            ),
                        }
                    )
                    npc_count += 1
            custom_count = 0
            for point in iter_flight_points():
                if int(point.get("map_id") or 0) != map_id:
                    continue
                name = str(point.get("name") or "(未命名飞行点)")
                position = tuple(float(value) for value in point.get("position", []))
                if len(position) != 3:
                    continue
                rows.append(
                    {
                        "id": f"{map_name}:✈{name}",
                        "name": name,
                        "state": map_name,
                        "address": "扩展JSON",
                        "fields": json.dumps(
                            {
                                "kind": "飞行点",
                                "position": position,
                                "map_id": map_id,
                                "map_name": map_name,
                                "point_id": point.get("point_id"),
                                "scene_name": point.get("scene_name"),
                                "resource_name": point.get("resource_name"),
                                "line_at_capture": point.get("line_at_capture"),
                                "source": "custom_flight_points.json",
                            },
                            ensure_ascii=False,
                        ),
                    }
                )
                custom_count += 1
            rows.sort(
                key=lambda row: (
                    1 if json.loads(str(row["fields"])).get("kind") == "飞行点" else 0,
                    str(row["name"]),
                )
            )
            return {
                "map_id": map_id,
                "map_name": map_name,
                "scene_name": str(current.get("scene_name") or ""),
                "line": int(current.get("line") or 0),
                "rows": rows,
                "npc_count": npc_count,
                "custom_count": custom_count,
            }

        self._run("地图点位", frozenset({"scan"}), action)

    def init_current_map(self) -> None:
        """初始化地图：捕获业务地图ID/名称与玩家本地坐标并持久化。

        地图 ID/名称来自当前 GameScene 的 MapSceneDataComponent/MapConfig；
        “地图名”输入框只用于手动覆盖。结果追加进 all_map_npcs.json 的 map_init
        列表，并把该地图已有点位的占位地图名（地图N）更新为真实名。

        @author by zb
        """
        def action() -> dict[str, Any]:
            from tools.map_init_capture import (
                REPORT_PATH,
                capture_current_map,
                load_report,
                persist_map_init,
                save_report,
            )

            pm, bridge = self._require()
            name = self.map_name_var.get().strip() or None
            self._events.put(("notice", "初始化地图：正在读取 MapSceneDataComponent（约3秒，请稍候）…"))
            report = load_report(REPORT_PATH)
            record = capture_current_map(
                pm,
                bridge,
                name=name,
                scene_address=self._state.scene_address,
                report=report,
            )
            summary = persist_map_init(report, record)
            save_report(REPORT_PATH, report)
            return summary

        self._run("初始化地图", frozenset({"scan"}), action)

    def init_operation(self) -> None:
        """操作初始化：一键捕获当前地图上下文 + 玩家 + 存活单位 + Boss 点位，
        并渲染该地图的「可移动区域」图（叠加 Boss 仇恨圈）后落盘。

        数据源：live 地图/单位读取 + 离线碰撞网格 + 离线 Boss 点位表。
        “仇恨半径”输入框用于调节红圈半径（客户端未公开该常量，默认 12 米，
        进入 Boss 战实测后可在此校准）。
        """
        def action() -> dict[str, Any]:
            from tools.operation_init_capture import capture_operation_state

            pm, bridge = self._require()
            try:
                radius = float(self.hate_radius_var.get())
            except (TypeError, ValueError):
                radius = 12.0
            self._events.put(("notice", "操作初始化：正在读取地图/角色/单位与碰撞数据（约3-6秒，请稍候）…"))
            return capture_operation_state(
                pm,
                bridge,
                scene_address=self._state.scene_address,
                hate_radius=radius,
            )

        self._run("操作初始化", frozenset({"scan"}), action)

    def add_flight_point(self) -> None:
        """Save the hero's current local position under the current map."""
        name = self.flight_point_name_var.get().strip()
        if not name:
            self._log("添加飞行点失败：请先输入飞行点名称")
            return

        def action() -> dict[str, Any]:
            from tools.custom_flight_points import capture_and_save_flight_point

            pm, bridge = self._require()
            self._events.put(("notice", f"添加飞行点“{name}”：正在读取当前地图与角色坐标…"))
            return capture_and_save_flight_point(
                pm,
                bridge,
                name,
                scene_address=self._state.scene_address,
            )

        self._run("添加飞行点", frozenset({"scan", "position", "points_file"}), action)

    def _close_marker_log(self) -> None:
        log = self._marker_log
        self._marker_log = None
        if log is not None:
            try:
                log.close()
            except OSError:
                pass

    def marker_start(self) -> None:
        """开启 Boss 仇恨红圈（游戏内标记，实时跟随）。"""
        if self._marker_proc is not None and self._marker_proc.poll() is None:
            self._log("Boss红圈：已在运行")
            return
        pid = self._state.pid
        if pid is None:
            messagebox.showerror("Boss红圈", "请先连接游戏")
            return
        log_path = local_root(ROOT) / "runtime" / "captures" / f"boss_tracker_{pid}.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._marker_log = open(log_path, "a", encoding="utf-8", errors="replace")
            self._marker_log.write(
                f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} start ===\n"
            )
            self._marker_log.flush()
            self._marker_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-u",
                    str(ROOT / "tools" / "boss_live_tracker.py"),
                    "--pid", str(pid),
                    "--map", "0",
                    "--hate", "12",
                    "--interval", "1.0",
                ],
                cwd=str(ROOT),
                stdout=self._marker_log,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception as exc:  # noqa: BLE001
            self._close_marker_log()
            messagebox.showerror("Boss红圈", f"启动失败：{exc}")
            return
        self._log(f"Boss红圈：已启动 PID {self._marker_proc.pid}（日志 {log_path.name}）")

    def marker_stop(self) -> None:
        """清除游戏内标记并结束跟踪进程。"""
        pid = self._state.pid
        proc = self._marker_proc
        self._marker_proc = None
        if pid is not None:
            try:
                subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "tools" / "boss_live_tracker.py"),
                        "--pid", str(pid),
                        "--clear",
                    ],
                    cwd=str(ROOT),
                    timeout=15,
                    capture_output=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except Exception:  # noqa: BLE001
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
            except Exception:  # noqa: BLE001
                pass
        self._close_marker_log()
        self._log("Boss红圈：已清除")

    def open_skill_probe_window(self) -> None:
        """技能采集窗口：一键拉起 tools/skill_cast_probe.py，输出实时回流。"""
        window = self._skill_window
        if window is not None and window.winfo_exists():
            window.deiconify()
            window.lift()
            return

        window = tk.Toplevel(self)
        window.title("侠义九州 · 技能采集")
        window.geometry("960x540")
        window.minsize(760, 400)
        window.columnconfigure(0, weight=1)
        window.rowconfigure(2, weight=1)
        window.protocol("WM_DELETE_WINDOW", self._close_skill_window)
        self._skill_window = window

        controls = ttk.Frame(window, padding=10)
        controls.grid(row=0, column=0, sticky="ew")
        ttk.Label(controls, text="间隔s").pack(side="left")
        ttk.Entry(controls, textvariable=self._skill_interval_var, width=5).pack(
            side="left", padx=(3, 10)
        )
        ttk.Checkbutton(
            controls, text="全部单位", variable=self._skill_all_units_var
        ).pack(side="left")
        ttk.Checkbutton(
            controls, text="玩家技能", variable=self._skill_player_var
        ).pack(side="left", padx=(6, 10))
        ttk.Label(controls, text="名称包含").pack(side="left")
        ttk.Entry(controls, textvariable=self._skill_name_var, width=12).pack(
            side="left", padx=(3, 10)
        )
        self._skill_start_btn = self._button(
            controls, "开始采集", self.skill_probe_start, style="Accent.TButton"
        )
        self._skill_start_btn.pack(side="left")
        self._skill_stop_btn = self._button(controls, "停止", self.skill_probe_stop)
        self._skill_stop_btn.pack(side="left", padx=(6, 10))
        self._skill_stop_btn.configure(state="disabled")
        self._button(controls, "打开输出目录", self._open_skill_output).pack(side="left")

        ttk.Label(window, textvariable=self._skill_status_var).grid(
            row=1, column=0, sticky="w", padx=12
        )
        log = scrolledtext.ScrolledText(
            window, state="disabled", font=("Consolas", 9)
        )
        log.grid(row=2, column=0, sticky="nsew", padx=10, pady=(4, 10))
        self._skill_log = log
        self._skill_write("选好参数后点“开始采集”；需要先在主面板连接游戏。")

    def skill_probe_start(self) -> None:
        proc = self._skill_proc
        if proc is not None and proc.poll() is None:
            self._skill_write("采集已在运行")
            return
        pid = self._state.pid
        if pid is None:
            messagebox.showerror("技能采集", "请先在主面板连接游戏")
            return
        try:
            interval = float(self._skill_interval_var.get().strip() or "0.3")
        except ValueError:
            messagebox.showerror("技能采集", "采集间隔必须是数字（秒）")
            return
        interval = min(max(interval, 0.1), 5.0)
        self._skill_interval_var.set(f"{interval:g}")

        command = [
            sys.executable,
            "-u",
            str(ROOT / "tools" / "skill_cast_probe.py"),
            "--pid", str(pid),
            "--duration", "0",
            "--interval", f"{interval:g}",
        ]
        if self._skill_all_units_var.get():
            command.append("--all-units")
        if self._skill_player_var.get():
            command.append("--player-skills")
        name = self._skill_name_var.get().strip()
        if name:
            command.extend(["--name", name])
        try:
            SKILL_PROBE_STOP_FILE.unlink(missing_ok=True)
        except OSError:
            pass
        command.extend(["--stop-file", str(SKILL_PROBE_STOP_FILE)])
        # 子进程 stdout 是管道时 Python 默认用系统编码（GBK），这里强制 UTF-8，
        # 否则面板按 UTF-8 解码会显示乱码。
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            proc = subprocess.Popen(
                command,
                cwd=str(ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("技能采集", f"启动失败：{exc}")
            return
        self._skill_proc = proc
        self._skill_out_dir = None
        self._skill_status_var.set(f"采集中（进程 {proc.pid}，PID {pid}）")
        if self._skill_start_btn is not None:
            self._skill_start_btn.configure(state="disabled")
        if self._skill_stop_btn is not None:
            self._skill_stop_btn.configure(state="normal")
        self._skill_write("开始采集：" + " ".join(command[2:]))
        thread = threading.Thread(
            target=self._skill_probe_reader,
            args=(proc,),
            name="xyjz-skill-probe",
            daemon=True,
        )
        self._skill_thread = thread
        thread.start()

    def skill_probe_stop(self) -> None:
        proc = self._skill_proc
        if proc is None or proc.poll() is not None:
            self._skill_proc = None
            self._skill_status_var.set("未开始")
            return
        try:
            SKILL_PROBE_STOP_FILE.parent.mkdir(parents=True, exist_ok=True)
            SKILL_PROBE_STOP_FILE.write_text("stop", encoding="utf-8")
        except OSError:
            pass
        self._skill_write("已请求停止采集（等待写出报告）")
        self.after(8000, lambda proc=proc: self._force_stop_skill_probe(proc))

    def _force_stop_skill_probe(self, proc: subprocess.Popen) -> None:
        if proc is not self._skill_proc or proc.poll() is not None:
            return
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            return
        self._skill_write("采集未在 8 秒内收尾，已强制结束")

    def _skill_probe_reader(self, proc: subprocess.Popen) -> None:
        """后台读子进程输出，统一丢进事件队列（Tk 只能在主线程更新）。"""
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    text = line.rstrip()
                    if text:
                        self._events.put(("skill_probe_log", text))
        finally:
            try:
                code = proc.wait()
            except Exception:  # noqa: BLE001
                code = -1
            self._events.put(("skill_probe_exit", code))

    def _skill_write(self, message: str) -> None:
        log = self._skill_log
        if log is None or not log.winfo_exists():
            self._log(message)
            return
        log.configure(state="normal")
        log.insert("end", f"[{time.strftime('%H:%M:%S')}] {message}\n")
        try:
            lines = int(str(log.index("end-1c")).split(".")[0])
        except (ValueError, tk.TclError):
            lines = 0
        if lines > 2000:
            log.delete("1.0", f"{lines - 2000}.0")
        log.see("end")
        log.configure(state="disabled")

    def _open_skill_output(self) -> None:
        directory = self._skill_out_dir
        if directory is None or not directory.is_dir():
            messagebox.showinfo("技能采集", "还没有输出目录，先开始一次采集")
            return
        os.startfile(str(directory))

    def _close_skill_window(self) -> None:
        self.skill_probe_stop()
        window = self._skill_window
        self._skill_window = None
        self._skill_log = None
        self._skill_start_btn = None
        self._skill_stop_btn = None
        if window is not None and window.winfo_exists():
            window.destroy()

    def _build_ui(self) -> None:
        menubar = tk.Menu(self)
        marker_menu = tk.Menu(menubar, tearoff=False)
        marker_menu.add_command(label="开启 Boss 仇恨红圈", command=self.marker_start)
        marker_menu.add_command(label="清除游戏内标记", command=self.marker_stop)
        menubar.add_cascade(label="标记", menu=marker_menu)
        probe_menu = tk.Menu(menubar, tearoff=False)
        probe_menu.add_command(label="打开技能采集窗口", command=self.open_skill_probe_window)
        probe_menu.add_command(label="停止采集", command=self.skill_probe_stop)
        menubar.add_cascade(label="技能采集", menu=probe_menu)
        self.config(menu=menubar)

        root = ttk.Frame(self, padding=12)
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)

        connection = ttk.LabelFrame(root, text="连接")
        connection.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        connection.columnconfigure(1, weight=1)
        ttk.Label(connection, text="实例").grid(row=0, column=0, padx=(10, 4), pady=8)
        self.instance_combo = ttk.Combobox(
            connection, textvariable=self.instance_var, state="readonly"
        )
        self.instance_combo.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        self._button(connection, "刷新实例", self.refresh_instances).grid(row=0, column=2, padx=(0, 8))
        self._button(connection, "连接游戏", self.connect_game, style="Accent.TButton").grid(
            row=0, column=3, padx=(0, 6)
        )
        self._button(connection, "断开", self.disconnect_game).grid(row=0, column=4, padx=(0, 6))
        self._button(connection, "邮件", self.open_mail_window).grid(row=0, column=5, padx=(0, 10))
        ttk.Label(connection, text="PID").grid(row=1, column=0, padx=(10, 4), pady=(0, 8), sticky="w")
        ttk.Label(connection, textvariable=self.pid_var, width=10).grid(
            row=1, column=1, sticky="w", pady=(0, 8)
        )
        ttk.Label(connection, textvariable=self.status_var).grid(
            row=1, column=2, columnspan=4, sticky="e", padx=10, pady=(0, 8)
        )

        scan = ttk.LabelFrame(root, text="1. 扫描角色、地图、NPC、怪物")
        scan.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        self._button(scan, "实时扫描", self.scan_live, style="Accent.TButton").pack(side="left", padx=10, pady=8)
        self._button(scan, "地图点位", self.list_map_npcs, style="Accent.TButton").pack(side="left", padx=(0, 10), pady=8)
        self._button(scan, "初始化地图", self.init_current_map, style="Accent.TButton").pack(side="left", padx=(0, 6), pady=8)
        self._button(scan, "操作初始化", self.init_operation, style="Accent.TButton").pack(side="left", padx=(0, 6), pady=8)
        self._button(scan, "切场景实验", self.open_scene_window).pack(side="left", padx=(0, 6), pady=8)
        ttk.Label(scan, text="仇恨半径m").pack(side="left", padx=(0, 2), pady=8)
        ttk.Entry(scan, textvariable=self.hate_radius_var, width=4).pack(side="left", padx=(0, 10), pady=8)
        ttk.Label(scan, text="地图名").pack(side="left", padx=(0, 2), pady=8)
        ttk.Entry(scan, textvariable=self.map_name_var, width=12).pack(side="left", padx=(0, 10), pady=8)
        ttk.Label(scan, textvariable=self.map_var).pack(side="left", padx=12)
        ttk.Label(scan, textvariable=self.player_var).pack(side="left", padx=12)

        table = ttk.Frame(root)
        table.grid(row=2, column=0, sticky="nsew")
        table.rowconfigure(1, weight=1)
        table.columnconfigure(0, weight=1)
        toolbar = ttk.Frame(table)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        self._button(toolbar, "附近怪", self.list_nearby_monsters, style="Accent.TButton").pack(side="left")
        ttk.Checkbutton(
            toolbar,
            text="自动寻路打怪",
            variable=self._auto_path_var,
            command=self._toggle_auto_path,
        ).pack(side="left", padx=(6, 0))
        from tools.elite_guard import LABEL_MODES

        ttk.Label(toolbar, text="精英").pack(side="left", padx=(10, 2))
        ttk.Combobox(
            toolbar,
            textvariable=self._elite_mode_var,
            values=list(LABEL_MODES),
            state="readonly",
            width=12,
        ).pack(side="left")
        self._button(
            toolbar, "技能采集", self.open_skill_probe_window, style="Accent.TButton"
        ).pack(side="left", padx=(10, 0))
        self._button(toolbar, "当前地图资源", self.open_resource_window, style="Accent.TButton").pack(
            side="left", padx=(6, 0)
        )
        self._button(toolbar, "NPC对话/远程任务", self.open_npc_dialog_window, style="Accent.TButton").pack(
            side="left", padx=(6, 0)
        )
        columns = ("kind", "name", "id", "position", "dist", "address")
        self.entity_tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="browse")
        for key, label, width in (
            ("kind", "类型", 76), ("name", "名称", 155), ("id", "实体 ID", 150),
            ("position", "坐标", 165), ("dist", "距离", 64), ("address", "对象地址", 130),
        ):
            self.entity_tree.heading(key, text=label)
            self.entity_tree.column(key, width=width, anchor="w")
        self.entity_tree.grid(row=1, column=0, sticky="nsew")
        self.entity_tree.bind("<<TreeviewSelect>>", self._select_entity)
        self.entity_tree.bind("<Button-3>", self._show_entity_context_menu)
        self.entity_tree.bind("<Double-1>", self._on_entity_double_click)

        movement = ttk.LabelFrame(root, text="2. 加速  3. 瞬移 / 向前移动")
        movement.grid(row=3, column=0, sticky="ew", pady=(10, 8))
        ttk.Label(movement, text="速度").grid(row=0, column=0, padx=(10, 4), pady=8)
        ttk.Entry(movement, textvariable=self.speed_var, width=8).grid(row=0, column=1)
        self._button(movement, "应用加速", self.apply_speed, style="Accent.TButton").grid(row=0, column=2, padx=(6, 18))
        self._button(movement, "重置默认", self.reset_speed).grid(row=0, column=3, padx=(0, 8))
        ttk.Label(movement, text="向前距离").grid(row=0, column=4, padx=(18, 4))
        ttk.Entry(movement, textvariable=self.drift_var, width=8).grid(row=0, column=5)
        self._button(movement, "向前移动", self.drift_forward, style="Accent.TButton").grid(row=0, column=6, padx=6)

        ttk.Label(movement, text="X").grid(row=1, column=0, padx=(10, 3), pady=(0, 8))
        ttk.Entry(movement, textvariable=self.x_var, width=12).grid(row=1, column=1, sticky="w")
        ttk.Label(movement, text="Y").grid(row=1, column=2, padx=(8, 3))
        ttk.Entry(movement, textvariable=self.y_var, width=12).grid(row=1, column=3, sticky="w")
        ttk.Label(movement, text="Z").grid(row=1, column=4, padx=(8, 3))
        ttk.Entry(movement, textvariable=self.z_var, width=12).grid(row=1, column=5, sticky="w")
        self._button(movement, "瞬移到坐标", self.teleport_coordinates, style="Accent.TButton").grid(row=1, column=6, padx=6)
        self._button(movement, "复原", self.restore_position).grid(row=1, column=7, padx=(6, 10))
        self._button(movement, "当前（回到正常坐标）", self.fill_current_coordinates).grid(
            row=1, column=8, padx=(0, 10)
        )

        ttk.Label(movement, text="WSP 地图点 (X,Z,Y)").grid(row=2, column=0, padx=(10, 4), pady=(0, 8))
        self.wsp_map_combo = ttk.Combobox(movement, textvariable=self.wsp_map_var, state="readonly", width=12)
        self.wsp_map_combo.grid(row=2, column=1, columnspan=2, sticky="w")
        self.wsp_map_combo.bind("<<ComboboxSelected>>", self._select_wsp_map)
        self.wsp_point_combo = ttk.Combobox(movement, textvariable=self.wsp_point_var, state="readonly", width=20)
        self.wsp_point_combo.grid(row=2, column=3, columnspan=3, sticky="w")
        self.wsp_point_combo.bind("<<ComboboxSelected>>", self._select_wsp_point)
        self._button(movement, "填入点位", self._select_wsp_point).grid(row=2, column=6, padx=6, pady=(0, 8))
        self._button(movement, "读取视距高度", self.read_camera_view, style="Accent.TButton").grid(
            row=3, column=0, columnspan=2, sticky="w", padx=10, pady=(0, 8)
        )
        ttk.Label(movement, text="视距").grid(row=3, column=2, padx=(8, 3), pady=(0, 8))
        ttk.Entry(movement, textvariable=self.camera_distance_var, width=10).grid(row=3, column=3, sticky="w")
        ttk.Label(movement, text="高度").grid(row=3, column=4, padx=(8, 3), pady=(0, 8))
        ttk.Entry(movement, textvariable=self.camera_height_var, width=10).grid(row=3, column=5, sticky="w")
        self._button(movement, "应用镜头", self.apply_camera_view, style="Accent.TButton").grid(
            row=3, column=6, padx=6, pady=(0, 8)
        )
        self._button(movement, "重置镜头", self.reset_camera_view).grid(row=4, column=0, columnspan=2, sticky="w", padx=10, pady=(0, 8))
        self._button(movement, "移动到选中实体", self.fly_selected, style="Accent.TButton").grid(
            row=4, column=2, columnspan=3, sticky="w", padx=10, pady=(0, 8)
        )

        # 世界坐标 -> 地图本地坐标（local = world - offset，偏移表见 world_offsets.json）
        ttk.Label(movement, text="世界坐标→本地").grid(row=5, column=0, padx=(10, 4), pady=(0, 8))
        ttk.Label(movement, text="地图ID").grid(row=5, column=1, padx=(0, 3))
        ttk.Entry(movement, textvariable=self.world_map_var, width=7).grid(row=5, column=2, sticky="w")
        ttk.Label(movement, text="X").grid(row=5, column=3, padx=(10, 3))
        ttk.Entry(movement, textvariable=self.world_x_var, width=11).grid(row=5, column=4, sticky="w")
        ttk.Label(movement, text="Y").grid(row=5, column=5, padx=(6, 3))
        ttk.Entry(movement, textvariable=self.world_y_var, width=11).grid(row=5, column=6, sticky="w")
        ttk.Label(movement, text="Z").grid(row=5, column=7, padx=(6, 3))
        ttk.Entry(movement, textvariable=self.world_z_var, width=11).grid(row=5, column=8, sticky="w")
        self._button(movement, "世界→本地并填入", self.world_to_local_fill).grid(
            row=5, column=9, padx=(10, 2), pady=(0, 8)
        )
        self._button(movement, "瞬移(世界坐标)", self.teleport_world, style="Accent.TButton").grid(
            row=5, column=10, padx=2, pady=(0, 8)
        )
        self._button(movement, "校准偏移", self.calibrate_world_offset).grid(
            row=5, column=11, padx=(2, 10), pady=(0, 8)
        )

        ttk.Label(movement, text="飞行点名称").grid(
            row=6, column=0, padx=(10, 4), pady=(0, 8)
        )
        ttk.Entry(movement, textvariable=self.flight_point_name_var, width=24).grid(
            row=6, column=1, columnspan=3, sticky="w", pady=(0, 8)
        )
        self._button(
            movement,
            "添加飞行点",
            self.add_flight_point,
            style="Accent.TButton",
        ).grid(row=6, column=4, columnspan=2, sticky="w", padx=(8, 6), pady=(0, 8))
        ttk.Label(
            movement,
            text="记录角色当前位置，并按当前地图保存到 custom_flight_points.json",
        ).grid(row=6, column=6, columnspan=6, sticky="w", padx=(4, 10), pady=(0, 8))

        ttk.Label(movement, text="测试障碍：半径").grid(
            row=7, column=0, padx=(10, 4), pady=(0, 8)
        )
        ttk.Entry(movement, textvariable=self.obstacle_radius_var, width=8).grid(
            row=7, column=1, sticky="w", pady=(0, 8)
        )
        ttk.Label(movement, text="高度").grid(row=7, column=2, padx=(8, 3), pady=(0, 8))
        ttk.Entry(movement, textvariable=self.obstacle_height_var, width=8).grid(
            row=7, column=3, sticky="w", pady=(0, 8)
        )
        self._button(
            movement, "生成障碍", self.create_obstacle, style="Accent.TButton"
        ).grid(row=7, column=4, columnspan=2, sticky="w", padx=(8, 6), pady=(0, 8))
        self._button(movement, "清除障碍", self.clear_obstacles).grid(
            row=7, column=6, sticky="w", padx=(4, 6), pady=(0, 8)
        )
        ttk.Label(
            movement,
            text="以 X/Y/Z 为地面中心生成带碰撞圆柱（Y 为脚下高度），可用来测试卡住/绕行",
        ).grid(row=7, column=7, columnspan=5, sticky="w", padx=(4, 10), pady=(0, 8))

        log = scrolledtext.ScrolledText(root, height=6, state="disabled", font=("Consolas", 9))
        log.grid(row=4, column=0, sticky="ew")
        self.log_text = log
        self._button(root, "复制日志", self.copy_log).grid(
            row=4, column=1, sticky="n", padx=(8, 0)
        )

    def copy_log(self) -> None:
        """把主日志整段复制到剪贴板（dev 面板调试用，替代截图）。"""
        if not hasattr(self, "log_text"):
            return
        text = self.log_text.get("1.0", tk.END).strip()
        if not text:
            self._log("日志为空，未复制")
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        self._log(f"已复制日志（{len(text.splitlines())} 行）到剪贴板")

    @staticmethod
    def _button(parent: tk.Misc, text: str, command: Callable[[], Any], **kwargs: Any) -> ttk.Button:
        return ttk.Button(parent, text=text, command=command, **kwargs)

    @staticmethod
    def _display_value(value: Any) -> Any:
        """Keep live values exact internally while making the UI readable."""
        if isinstance(value, float):
            return round(value, 4)
        if isinstance(value, tuple):
            return tuple(DevPanel._display_value(item) for item in value)
        if isinstance(value, list):
            return [DevPanel._display_value(item) for item in value]
        if isinstance(value, dict):
            return {key: DevPanel._display_value(item) for key, item in value.items()}
        return value

    def _run(self, title: str, resources: frozenset[str], action: Callable[[], Any]) -> None:
        if title in self._active:
            self._log(f"{title} 正在进行中，请稍候…")
            return
        conflicts = [name for name, active_resources in self._active.items() if active_resources & resources]
        if conflicts:
            self._log(f"{title} 未启动：正在执行 {', '.join(sorted(conflicts))}，请等它完成")
            return
        self._active[title] = resources
        self.status_var.set(f"运行中：{', '.join(sorted(self._active))}")

        def worker() -> None:
            try:
                self._events.put(("done", (title, action())))
            except Exception:
                self._events.put(("error", (title, traceback.format_exc())))

        threading.Thread(target=worker, name="xyjz-live-panel", daemon=True).start()

    def refresh_instances(self, quiet: bool = False) -> None:
        """枚举本机所有客户端进程，供多开时选择要连接的实例。"""
        try:
            from tools.xyjz_memory_reader import list_game_instances

            instances = list_game_instances()
        except Exception as exc:  # noqa: BLE001
            self._log(f"枚举客户端实例失败：{exc}")
            return
        choices: dict[str, int] = {}
        for item in instances:
            pid = int(item["pid"])
            stamp = time.strftime("%H:%M:%S", time.localtime(float(item["create_time"])))
            directory = item.get("directory") or "?"
            name = self._pid_names.get(pid)
            label = f"PID {pid} · {directory}" + (f" · {name}" if name else "") + f" · 启动 {stamp}"
            choices[label] = pid
        self._instance_choices = choices
        combo = self.instance_combo
        if combo is not None:
            combo["values"] = list(choices)
        current_pid = self._state.pid
        selected = next((label for label, pid in choices.items() if pid == current_pid), None)
        if selected:
            self.instance_var.set(selected)
        elif choices and self.instance_var.get() not in choices:
            self.instance_var.set(next(iter(choices)))
        elif not choices:
            self.instance_var.set("")
        if quiet:
            return
        if choices:
            self._log(f"发现 {len(choices)} 个客户端实例，请选择要连接的实例")
        else:
            self._log("未发现九州客户端进程")

    def _selected_instance_pid(self) -> int | None:
        return self._instance_choices.get(self.instance_var.get())

    def connect_game(self) -> None:
        target = self._selected_instance_pid()
        if target is not None and self._state.pid and self._state.pid != target:
            if self._active:
                self._log("有进行中的任务，暂不切换实例")
                return
            self.disconnect_game()

        def action() -> int:
            from memory.session import ProcessSession
            from memory.xyjz_bridge import ensure_bridge
            from tools.live_movement import read_hero_move_speed
            from tools.xyjz_memory_reader import find_game_process

            pid = target or self._selected_instance_pid() or find_game_process()
            if pid is None:
                raise RuntimeError("未找到侠义九州客户端进程；请先刷新实例")
            bridge, info = ensure_bridge(pid)
            try:
                pm = ProcessSession(pid, allow_writes=True).open()
            except Exception:
                bridge.close()
                raise
            # 原始移速优先用运行时反射定位（WSP 静态指针链会随客户端换包失效）。
            baseline = None
            default_note = "；未读取到原始移速"
            try:
                probe = read_hero_move_speed(pm, bridge)
                baseline = float(probe["move_speed"])
                self._state = RuntimeState(
                    pid=pid, pm=pm, bridge=bridge,
                    game_assembly_base=info.game_assembly_base,
                )
                self._learn_speed_baseline(baseline)
                default_note = (
                    f"；当前移速={self._display_value(baseline)}"
                    f"（HeroMoveControlManager+{probe['move_speed_offset']}，"
                    f"{self._speed_state_note()}）"
                )
            except Exception as exc:
                self._state = RuntimeState(
                    pid=pid, pm=pm, bridge=bridge,
                    game_assembly_base=info.game_assembly_base,
                )
                default_note = f"；未读取到原始移速（{exc}）"
            self._log(f"已连接 PID={info.pid}，bridge build={info.build_id}；实验操作将直接写入并回读验证{default_note}")
            return pid

        self._run("连接游戏", frozenset({"lifecycle", "scan", "speed", "position", "mail"}), action)

    def disconnect_game(self) -> None:
        if self._active:
            self._log("存在进行中的进程访问，暂不关闭")
            return
        self._stop_auto_attack()
        self._stop_speed_hold()
        self.skill_probe_stop()
        if self._state.bridge is not None:
            self._state.bridge.close()
        if self._state.pm is not None:
            self._state.pm.close()
        self._state = RuntimeState()
        self.pid_var.set("未连接")
        self.status_var.set("已断开")

    def _stop_speed_hold(self) -> None:
        self._state.speed_override = None
        self._speed_watch_stop.set()
        thread = self._speed_watch_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=0.5)
        self._speed_watch_thread = None

    def _start_speed_hold(self, target: float) -> None:
        self._stop_speed_hold()
        pm = self._state.pm
        bridge = self._state.bridge
        if pm is None or bridge is None:
            return
        stop = threading.Event()
        self._speed_watch_stop = stop
        self._state.speed_override = float(target)

        def watch() -> None:
            from tools.live_movement import read_hero_move_speed, set_hero_move_speed

            while not stop.wait(0.1):
                if self._state.pm is not pm or self._state.speed_override is None:
                    return
                try:
                    current = float(read_hero_move_speed(pm, bridge)["move_speed"])
                    target_speed = self._state.speed_override
                    if target_speed is None:
                        return
                    if math.isclose(current, target_speed, rel_tol=0.0, abs_tol=0.0001):
                        continue
                    result = set_hero_move_speed(pm, bridge, target_speed)
                    self._events.put((
                        "notice",
                        f"加速保持：检测到游戏覆盖 {current:.4f}（{self._speed_state_note()}），"
                        f"已恢复 {result['after']:.4f} 并回读确认",
                    ))
                except Exception as exc:
                    self._events.put(("notice", f"加速保持暂停：{exc}"))
                    return

        self._speed_watch_thread = threading.Thread(
            target=watch,
            name="xyjz-speed-hold",
            daemon=True,
        )
        self._speed_watch_thread.start()
        self._log(f"加速保持已开启：目标={self._display_value(target)}")

    def _learn_speed_baseline(self, native: float) -> None:
        """只记录首次读到的原始移速；加速只做开关，不再区分骑马/步行。"""
        if not math.isfinite(native) or native <= 0:
            return
        if self._state.default_move_speed is None:
            self._state.default_move_speed = float(native)

    def _restore_target(self) -> float | None:
        return self._state.default_move_speed

    def _speed_state_note(self) -> str:
        baseline = self._state.default_move_speed
        return "基线未学习" if baseline is None else f"原始={self._display_value(baseline)}"

    def _require(self) -> tuple[Any, Any]:
        if self._state.pm is None or self._state.bridge is None or not self._state.bridge.ready:
            raise RuntimeError("请先连接游戏")
        return self._state.pm, self._state.bridge

    def open_mail_window(self) -> None:
        if self._mail_window is not None and self._mail_window.winfo_exists():
            self._mail_window.deiconify()
            self._mail_window.lift()
            return
        window = tk.Toplevel(self)
        window.title("侠义九州 · 邮件")
        window.geometry("820x440")
        window.minsize(680, 320)
        window.columnconfigure(0, weight=1)
        window.rowconfigure(1, weight=1)
        self._mail_window = window

        controls = ttk.Frame(window, padding=10)
        controls.grid(row=0, column=0, sticky="ew")
        self._button(controls, "从游戏读取邮件", self.read_live_mails, style="Accent.TButton").pack(side="left")
        ttk.Label(controls, text="并发数").pack(side="left", padx=(16, 4))
        ttk.Spinbox(controls, from_=1, to=64, textvariable=self.mail_count_var, width=6).pack(side="left")
        self._button(controls, "领取选中邮件", self.claim_selected_mail, style="Accent.TButton").pack(side="left", padx=8)

        columns = ("id", "title", "state", "attachments")
        tree = ttk.Treeview(window, columns=columns, show="headings", selectmode="browse")
        for key, label, width in (
            ("id", "邮件 ID", 180), ("title", "标题", 360), ("state", "状态", 100), ("attachments", "附件", 80),
        ):
            tree.heading(key, text=label)
            tree.column(key, width=width, anchor="w")
        tree.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self.mail_tree = tree
        window.protocol("WM_DELETE_WINDOW", window.withdraw)

    def read_live_mails(self) -> None:
        def action() -> dict[str, Any]:
            from tools.mail_object_reader import find_mail_scene, layout_from_reflection, read_live_mails

            pm, bridge = self._require()
            layout = layout_from_reflection(bridge.mail_reflect())
            result = read_live_mails(pm, layout)
            scene = find_mail_scene(pm, layout)
            return {"mails": result.mails, "scene": scene, "source": result.source}

        self._run("读取邮件", frozenset({"mail"}), action)

    def claim_selected_mail(self) -> None:
        if self.mail_tree is None or not self.mail_tree.selection():
            self._log("请先读取并选择一封邮件")
            return
        try:
            count = int(self.mail_count_var.get())
        except ValueError:
            self._log("并发数必须是整数")
            return
        if not 1 <= count <= 64:
            self._log("并发数必须在 1 到 64 之间")
            return
        item = self._mail_items[int(self.mail_tree.selection()[0])]
        if str(item.state) != "3":
            self._log(f"邮件 {item.mail_id} 当前状态为 {item.state}，不是可领取状态")
            return
        if not self._mail_scene_address:
            self._log("未定位活动 MailComponent.Scene，请先重新读取邮件")
            return

        def action() -> dict[str, Any]:
            from tools.mail_object_reader import find_mail_scene, layout_from_reflection, read_live_mails

            pm, bridge = self._require()
            response = bridge.claim_mail(
                scene_address=self._mail_scene_address,
                mail_id=int(item.mail_id),
                concurrency=count,
            )
            layout = layout_from_reflection(bridge.mail_reflect())
            refreshed = read_live_mails(pm, layout)
            scene = find_mail_scene(pm, layout)
            return {"mails": refreshed.mails, "scene": scene, "source": refreshed.source, "response": response}

        self._run("领取邮件", frozenset({"mail"}), action)

    def scan_live(self) -> None:
        def action() -> dict[str, Any]:
            from tools.live_movement import read_hero_move_speed, read_rendered_player_binding
            from tools.task_live_reader import (
                layout_from_reflection,
                read_bound_task_state,
                read_live_task_state,
            )
            from tools.wsp_adapter import load_wsp_points, probe_wsp_chains

            pm, bridge = self._require()
            layout = self._state.task_layout
            snapshot = None
            if layout is not None:
                snapshot = read_bound_task_state(
                    pm,
                    layout,
                    scene=self._state.scene_address,
                    unit_component=self._state.unit_component_address,
                    task_component=self._state.task_component_address,
                )
            if snapshot is None:
                # The class addresses are stable per process; only the scene
                # addresses go stale (e.g. after a map change).  Reuse the cached
                # layout instead of re-running the heavy IL2CPP reflection.
                if layout is None:
                    layout = layout_from_reflection(bridge.task_reflect())
                    self._state.task_layout = layout
                snapshot = read_live_task_state(pm, layout)
                self._state.scene_address = snapshot.scene_address
                self._state.unit_component_address = snapshot.unit_component_address
                self._state.task_component_address = snapshot.task_component_address
            player = read_rendered_player_binding(
                pm, bridge, layout, scene_address=snapshot.scene_address
            )
            # 移速走运行时反射（WSP 静态链只作为旧版兼容诊断保留）。
            reflected = None
            reflected_error = ""
            try:
                reflected = read_hero_move_speed(pm, bridge)
            except Exception as exc:
                reflected_error = str(exc)
            return {
                "snapshot": snapshot,
                "player": player,
                "reflected_speed": reflected,
                "reflected_error": reflected_error,
                "wsp": probe_wsp_chains(pm, self._state.game_assembly_base),
                "wsp_points": load_wsp_points(),
            }

        self._run("实时扫描", frozenset({"scan"}), action)

    def list_nearby_monsters(self) -> None:
        """按距离升序列出当前地图已加载的怪物（复用共享扫描内核）。

        @author by zb
        """
        def action() -> dict[str, Any]:
            from tools.live_movement import read_rendered_player_binding
            from tools.task_live_reader import (
                layout_from_reflection,
                read_bound_task_state,
                read_live_task_state,
            )

            pm, bridge = self._require()
            layout = self._state.task_layout
            snapshot = None
            if layout is not None:
                snapshot = read_bound_task_state(
                    pm,
                    layout,
                    scene=self._state.scene_address,
                    unit_component=self._state.unit_component_address,
                    task_component=self._state.task_component_address,
                )
            if snapshot is None:
                if layout is None:
                    layout = layout_from_reflection(bridge.task_reflect())
                    self._state.task_layout = layout
                snapshot = read_live_task_state(pm, layout)
                self._state.scene_address = snapshot.scene_address
                self._state.unit_component_address = snapshot.unit_component_address
                self._state.task_component_address = snapshot.task_component_address
            if not snapshot.scene_address:
                raise RuntimeError("未定位到 GameScene，请确认角色已进入地图")
            player = read_rendered_player_binding(
                pm, bridge, layout, scene_address=snapshot.scene_address
            )
            rows: list[dict[str, Any]] = []
            dead_monsters = 0
            for row in snapshot.entities:
                fields = json.loads(str(row["fields"]))
                if fields.get("config_type") != 3:
                    continue
                if fields.get("is_dead"):
                    dead_monsters += 1
                    continue
                position = fields.get("position")
                if not position or len(position) < 3:
                    continue
                distance = math.hypot(
                    float(position[0]) - player.position[0],
                    float(position[2]) - player.position[2],
                )
                rows.append({"row": row, "distance": round(distance, 2)})
            rows.sort(key=lambda item: item["distance"])
            return {
                "player": player,
                "rows": rows,
                "total_units": len(snapshot.entities),
                "dead_monsters": dead_monsters,
            }

        self._run("附近怪", frozenset({"scan"}), action)

    def attack_nearest_monster(self) -> None:
        """选中最近的怪物并发送一次空格普攻。

        客户端选中走 ``SelectTargetEffectComponentSystem.SetSelectTarget``，
        服务器锁定走 ``BattleMessage.SelectLockUnit``（H_C2M_SelectLockUnit）。

        @author by zb
        """
        def action() -> dict[str, Any]:
            from tools.live_movement import read_player_binding
            from tools.mail_object_reader import _read_ptr
            from tools.task_live_reader import (
                layout_from_reflection,
                read_bound_task_state,
                read_live_task_state,
            )

            pm, bridge = self._require()
            layout = self._state.task_layout
            snapshot = None
            if layout is not None:
                snapshot = read_bound_task_state(
                    pm,
                    layout,
                    scene=self._state.scene_address,
                    unit_component=self._state.unit_component_address,
                    task_component=self._state.task_component_address,
                )
            if snapshot is None:
                if layout is None:
                    layout = layout_from_reflection(bridge.task_reflect())
                    self._state.task_layout = layout
                snapshot = read_live_task_state(pm, layout)
                self._state.scene_address = snapshot.scene_address
                self._state.unit_component_address = snapshot.unit_component_address
                self._state.task_component_address = snapshot.task_component_address
            if not snapshot.scene_address:
                raise RuntimeError("未定位到 GameScene，请确认角色已进入地图")

            player = read_player_binding(pm, layout, scene_address=snapshot.scene_address)
            tiers = self._name_filter_tiers()
            alive_total = 0
            candidates: list[tuple[int, float, dict[str, Any], dict[str, Any]]] = []
            for row in snapshot.entities:
                fields = json.loads(str(row["fields"]))
                if fields.get("config_type") != 3:
                    continue
                if fields.get("is_dead"):
                    continue
                alive_total += 1
                tier = self._name_tier(row["name"], tiers)
                if tier is None:
                    continue
                position = fields.get("position")
                unit_address = str(fields.get("unit_address") or "")
                if not position or len(position) < 3 or not unit_address:
                    continue
                distance = math.hypot(
                    float(position[0]) - player.position[0],
                    float(position[2]) - player.position[2],
                )
                candidates.append((tier, distance, row, fields))
            if not candidates:
                if tiers and alive_total:
                    raise RuntimeError(
                        f"没有匹配名称「{self.auto_name_filter_var.get().strip()}」的存活怪物"
                        f"（存活 {alive_total} 个），未执行选中"
                    )
                raise RuntimeError(
                    f"当前地图没有存活怪物（已加载单位 {len(snapshot.entities)} 个），未执行选中"
                )
            candidates.sort(key=lambda item: (item[0], item[1]))
            _tier, distance, row, fields = candidates[0]
            return self._engage_target(
                pm, bridge, snapshot.scene_address, row, fields, player, distance,
                mode="attack", force_attack=True,
            )

        self._run("选中最近怪并普攻", frozenset({"scan", "select"}), action)

    def _find_martial_component(self, pm: Any, scene_address: int, hero: int) -> int:
        """查找英雄当前使用的 MartialComponent（含 CurrentSkill）。"""
        from tools.mail_object_reader import _read_ptr
        from tools.task_live_reader import (
            _dictionary_entries,
            find_scene_component,
            il2cpp_class_name,
        )

        try:
            for _key, address in _dictionary_entries(pm, _read_ptr(pm, hero + 64)):
                if il2cpp_class_name(pm, _read_ptr(pm, address)) == "Sining.MartialComponent":
                    return address
        except Exception:  # noqa: BLE001
            pass
        return find_scene_component(pm, scene_address, "Sining.MartialComponent")

    def _attack_range(
        self, pm: Any, bridge: Any, scene_address: int, hero: int
    ) -> tuple[float, str]:
        """返回 (普攻范围米, 近战/远程)。优先读当前技能 Distance，其次问客户端。"""
        from tools.mail_object_reader import _read, _read_i32, _read_ptr

        try:
            component = self._find_martial_component(pm, scene_address, hero)
            if component:
                current = _read_ptr(pm, component + 112)
                if current:
                    config = _read_ptr(pm, current + 96)
                    if config:
                        distance = _read_i32(pm, config + 92) or 0
                        if distance > 0:
                            value = max(1.0, distance * 0.0001 - 1.0)
                            remote = _read(pm, config + 280, 1) == b"\x01"
                            label = "远程" if remote or value >= 5.0 else "近战"
                            return value, label
        except Exception:  # noqa: BLE001
            pass
        try:
            data = json.loads(bridge.combat_mode(scene_address=scene_address))
            melee = bool(data.get("melee"))
            return (2.0 if melee else 7.0), ("近战" if melee else "远程")
        except Exception:  # noqa: BLE001
            return 2.0, "近战(默认)"

    def _name_filter_tiers(self) -> list[list[str]]:
        """「只打名称」输入：``~`` 分隔优先级分组，逗号/分号/空格分隔同级名称。

        例：``青龙帮众~鹰喙龟`` 表示优先青龙帮众，没有时再考虑鹰喙龟。
        """
        raw = self.auto_name_filter_var.get().replace("～", "~")
        tiers: list[list[str]] = []
        for group in raw.split("~"):
            for separator in ("，", ";", "；", "、", " "):
                group = group.replace(separator, ",")
            tokens = [token.strip().lower() for token in group.split(",") if token.strip()]
            if tokens:
                tiers.append(tokens)
        return tiers

    @staticmethod
    def _name_tier(name: str, tiers: list[list[str]]) -> int | None:
        """返回怪物命中的最低优先级分组；未命中返回 None。"""
        if not tiers:
            return 0
        text = str(name).lower()
        for index, tokens in enumerate(tiers):
            if any(token in text for token in tokens):
                return index
        return None

    def _engage_target(
        self,
        pm: Any,
        bridge: Any,
        scene_address: int,
        row: dict[str, Any],
        fields: dict[str, Any],
        player: Any,
        distance: float,
        mode: str = "attack",
        force_attack: bool = False,
        attack_range: float | None = None,
        range_label: str | None = None,
    ) -> dict[str, Any]:
        """先选中；mode=attack 只攻击，mode=path 超出范围时 A* 寻路交给服务器。"""
        from tools.mail_object_reader import _read, _read_ptr

        position = fields["position"]
        unit_address = int(str(fields["unit_address"]), 0)
        if _read(pm, unit_address + 127, 1) == b"\x01":
            raise RuntimeError("最近的怪物已死亡，未执行选中")
        if attack_range is None or range_label is None:
            attack_range, range_label = self._attack_range(
                pm, bridge, scene_address, player.hero
            )
        component = self._ensure_select_component(pm, scene_address)
        # 先选中并锁定目标，再决定寻路还是站桩。
        select_response = bridge.select_unit(
            component_address=component,
            unit_address=unit_address,
            attack=False,
        )
        read_back = _read_ptr(pm, component + 88)
        if force_attack or distance <= attack_range:
            dodge = self._skill_dodge
            if dodge is not None and (dodge.active or dodge.casting):
                # 选中过程中红圈刚出现：这一下不能普攻，攻击动作会锁住走位。
                return {
                    "action": "dodged",
                    "unit_id": int(fields.get("unit_id") or 0),
                    "distance": distance,
                    "range": attack_range,
                    "range_label": range_label,
                }
            attack_response = bridge.select_unit(
                component_address=component,
                unit_address=unit_address,
                attack=True,
            )
            return {
                "action": "attack",
                "name": row["name"],
                "distance": round(distance, 2),
                "range": round(attack_range, 2),
                "range_label": range_label,
                "forced": bool(force_attack and distance > attack_range),
                "unit_id": fields.get("unit_id"),
                "unit_address": unit_address,
                "component": component,
                "read_back": read_back,
                "select_response": select_response,
                "response": attack_response,
            }
        if mode == "path":
            dx = float(position[0]) - player.position[0]
            dz = float(position[2]) - player.position[2]
            length = math.hypot(dx, dz) or 1.0
            # 远距离先走到 30 米内的中间点，避免一次下发过长的服务器路径。
            step = 30.0 if length > 40.0 else length - 1.5
            step = max(2.0, min(step, length - 1.0))
            endpoint = (
                player.position[0] + dx / length * step,
                float(position[1]),
                player.position[2] + dz / length * step,
            )
            path_error = ""
            raw_count = 0
            floyd_count = 0
            navigated = False
            try:
                # 统一走共享寻路（A* + StartMoveByPoint，按渲染坐标分段）。
                from tools.live_movement import resolve_hero_move_binding
                from tools.live_pathing import step_move_toward

                binding = resolve_hero_move_binding(pm, bridge)
                result = step_move_toward(
                    pm,
                    bridge,
                    scene_address,
                    player.hero,
                    tuple(binding.position),
                    (endpoint[0], endpoint[2]),
                    stop_distance=1.5,
                )
                raw_count = int(result.get("count") or 0)
                floyd_count = int(result.get("floyd") or 0)
                navigated = bool(result.get("moved"))
            except Exception as exc:  # noqa: BLE001
                path_error = str(exc)
            return {
                "action": "navigate",
                "name": row["name"],
                "distance": round(distance, 2),
                "range": round(attack_range, 2),
                "range_label": range_label,
                "unit_id": fields.get("unit_id"),
                "unit_address": unit_address,
                "component": component,
                "read_back": read_back,
                "select_response": select_response,
                "endpoint": endpoint,
                "path_raw_count": raw_count,
                "path_floyd_count": floyd_count,
                "navigated": navigated,
                "path_error": path_error,
            }
        return {
            "action": "selected",
            "name": row["name"],
            "distance": round(distance, 2),
            "range": round(attack_range, 2),
            "range_label": range_label,
            "unit_id": fields.get("unit_id"),
            "unit_address": unit_address,
            "component": component,
            "read_back": read_back,
            "select_response": select_response,
        }

    def _ensure_select_component(self, pm: Any, scene_address: int) -> int:
        """返回当前 GameScene 持有的 SelectTargetComponent 地址（按场景缓存）。

        直接读 ``Scene.SceneEntitiesDict``，不再做全堆类扫描。
        """
        state = self._state
        cached = state.select_component_address
        if cached and state.select_component_scene == scene_address:
            return cached
        from tools.task_live_reader import find_scene_component

        address = find_scene_component(pm, scene_address, "Sining.SelectTargetComponent")
        if not address:
            raise RuntimeError("未找到当前场景的 SelectTargetComponent")
        state.select_component_scene = scene_address
        state.select_component_address = address
        return address

    def _toggle_auto_path(self) -> None:
        """自动寻路打怪开关：超出范围先 A* 寻路，再攻击。"""
        if self._auto_path_var.get():
            self._start_auto_attack(path_mode=True)
        else:
            self._stop_auto_attack()

    def _start_auto_attack(self, *, path_mode: bool = True) -> None:
        thread = self._auto_attack_thread
        if thread is not None and thread.is_alive():
            return
        if self._state.bridge is None or not self._state.bridge.ready or self._state.pm is None:
            self._auto_path_var.set(False)
            self._log("自动寻路打怪：请先连接游戏")
            return
        from tools.elite_guard import EliteGuard

        if self._elite_guard is None:
            self._elite_guard = EliteGuard(self._guard_log)
        else:
            self._elite_guard.reset()
        stop = threading.Event()
        self._auto_attack_stop = stop
        thread = threading.Thread(
            target=self._auto_attack_loop,
            args=(stop, True),
            name="xyjz-auto-path-attack",
            daemon=True,
        )
        self._auto_attack_thread = thread
        thread.start()
        self._log("自动寻路打怪已开启：超距先 A* 寻路，沿路点走到射程内再普攻；再点一次关闭")

    def _stop_auto_attack(self) -> None:
        stop = self._auto_attack_stop
        thread = self._auto_attack_thread
        if stop is not None:
            stop.set()
        self._auto_attack_stop = None
        self._auto_attack_thread = None
        if self._elite_guard is not None:
            self._elite_guard.reset()
        if self._skill_dodge is not None:
            self._skill_dodge.stop()
            self._skill_dodge.reset()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        if self._auto_path_var.get():
            self._auto_path_var.set(False)
        if thread is not None:
            self._log("自动寻路打怪已关闭")

    def _guard_log(self, message: str) -> None:
        """精英内核日志：转成界面 notice，避免后台线程直接碰 Tk。"""
        self._events.put(("notice", f"精英：{message}"))

    def _dodge_log(self, message: str) -> None:
        """技能范围躲避日志：界面 notice + 落盘，方便复盘是否躲晚了。"""
        self._events.put(("notice", f"躲避：{message}"))
        try:
            path = local_root(ROOT) / "runtime" / "reports" / "skill_dodge.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}"
            with path.open("a", encoding="utf-8") as handle:
                handle.write(f"[{stamp}] {message}\n")
        except OSError:
            pass

    def _current_elite_mode(self) -> str:
        from tools.elite_guard import normalize_mode

        return normalize_mode(self._elite_mode_var.get())

    def _elite_hate_radius(self) -> float:
        from tools.elite_guard import clamp_hate

        return clamp_hate(self.hate_radius_var.get(), default=12.0)

    def _auto_attack_loop(self, stop: threading.Event, path_mode: bool = True) -> None:
        """后台循环：最近存活怪 -> 攻击；path_mode 时先 A* 寻路再沿路点移动。"""
        from tools.live_movement import read_rendered_player_binding
        from tools.task_live_reader import (
            layout_from_reflection,
            read_bound_task_state,
            read_live_task_state,
        )

        interval = 0.9
        last_target = 0
        dodge_hold_target = 0
        dodge_hold_logged = False
        last_elite_mode = ""
        tick = 0
        idle_notified = False
        dead_notified = False
        dodge = self._skill_dodge
        if dodge is None:
            try:
                from tools.skill_catalog import SkillCatalog
                from tools.skill_dodge import SkillDodge

                self._skill_catalog = self._skill_catalog or SkillCatalog.load()
                dodge = SkillDodge(self._skill_catalog, self._dodge_log)
                self._skill_dodge = dodge
            except Exception as exc:  # noqa: BLE001
                dodge = None
                self._events.put(("notice", f"技能躲避初始化失败：{exc}"))
        try:
            if dodge is not None:
                # 独立高频看门线程：红圈一出现就停手走位，不等主循环。
                dodge.start(stop)
            while not stop.is_set():
                wait_seconds = interval
                try:
                    pm, bridge = self._require()
                    if dodge is not None and dodge.active:
                        if last_target:
                            dodge_hold_target = last_target
                        # 看门线程正在躲技能：不再选怪/攻击，也不做全量单位扫描。
                        if self._current_elite_mode() != "fight":
                            dodge.set_enabled(False)
                            dodge.reset()
                            continue
                        dodge.update_player(pm, bridge)
                        stop.wait(0.15)
                        continue
                    if dodge is not None and dodge.casting:
                        # BOSS 正在放危险技能：这期间不出手（攻击动作会锁住走位），
                        # 也不做全量单位扫描，单位由看门线程自己刷新。
                        dodge.update_player(pm, bridge)
                        stop.wait(0.1)
                        continue
                    layout = self._state.task_layout
                    snapshot = None
                    if layout is not None:
                        snapshot = read_bound_task_state(
                            pm,
                            layout,
                            scene=self._state.scene_address,
                            unit_component=self._state.unit_component_address,
                            task_component=self._state.task_component_address,
                        )
                    if snapshot is None:
                        if layout is None:
                            layout = layout_from_reflection(bridge.task_reflect())
                            self._state.task_layout = layout
                        if not self._claim_full_scene_scan():
                            # 场景/组件缓存还没恢复：等冷却，禁止在 0.9s 循环里
                            # 反复触发全进程扫描（单次最多 1 GiB，会拖死游戏）。
                            stop.wait(0.5)
                            continue
                        snapshot = read_live_task_state(pm, layout)
                        self._state.scene_address = snapshot.scene_address
                        self._state.unit_component_address = snapshot.unit_component_address
                        self._state.task_component_address = snapshot.task_component_address
                    if not snapshot.scene_address:
                        raise RuntimeError("未定位到 GameScene")
                    player = read_rendered_player_binding(
                        pm, bridge, layout, scene_address=snapshot.scene_address
                    )
                    from tools.mail_object_reader import _read as _read_byte

                    if _read_byte(pm, player.hero + 127, 1) == b"\x01":
                        # 角色死亡时选怪/攻击/走位都没有意义，等复活再继续。
                        if not dead_notified:
                            dead_notified = True
                            self._events.put((
                                "notice",
                                "自动打怪：角色已死亡，等待复活…",
                            ))
                        stop.wait(1.0)
                        continue
                    dead_notified = False
                    guard = self._elite_guard
                    elite_mode = self._current_elite_mode()
                    if guard is not None and elite_mode != last_elite_mode:
                        # 运行中切换模式时清掉旧锚点/预警，避免沿用上一模式状态。
                        guard.reset()
                        if dodge is not None:
                            dodge.reset()
                            dodge.set_enabled(elite_mode == "fight")
                        last_elite_mode = elite_mode
                    if guard is not None and elite_mode == "avoid":
                        # 「攻击+躲技能」统一由 SkillDodge 处理（含地面红圈），
                        # 只在这里保留精英避让，避免两套逻辑同时指挥走位。
                        try:
                            guarded = guard.tick(
                                pm,
                                bridge,
                                player.hero,
                                tuple(player.position),
                                snapshot.entities,
                                mode=elite_mode,
                                hate_radius=self._elite_hate_radius(),
                            )
                        except Exception as exc:  # noqa: BLE001
                            guarded = {"handled": False}
                            now = time.monotonic()
                            if now - self._elite_error_at >= 10.0:
                                self._elite_error_at = now
                                self._events.put((
                                    "notice",
                                    f"精英处理异常：{exc}",
                                ))
                        if guarded.get("handled"):
                            stop.wait(0.4)
                            continue
                    if dodge is not None and elite_mode == "fight":
                        # 把玩家/BOSS 地址喂给看门线程；它在红圈出现后立即走位。
                        try:
                            dodge.update_context(
                                pm,
                                bridge,
                                tuple(player.position),
                                snapshot.entities,
                                scene_address=snapshot.scene_address,
                                hero=player.hero,
                                layout=layout,
                                unit_component=snapshot.unit_component_address,
                                task_component=snapshot.task_component_address,
                            )
                        except Exception as exc:  # noqa: BLE001
                            now = time.monotonic()
                            if now - self._elite_error_at >= 10.0:
                                self._elite_error_at = now
                                self._events.put((
                                    "notice",
                                    f"技能躲避异常：{exc}",
                                ))
                        if dodge.active:
                            stop.wait(0.15)
                            continue
                    tiers = self._name_filter_tiers()
                    alive_total = 0
                    candidates: list[tuple[int, float, dict[str, Any], dict[str, Any]]] = []
                    for row in snapshot.entities:
                        fields = json.loads(str(row["fields"]))
                        if fields.get("config_type") != 3 or fields.get("is_dead"):
                            continue
                        alive_total += 1
                        tier = self._name_tier(row["name"], tiers)
                        if tier is None:
                            continue
                        position = fields.get("position")
                        unit_address = str(fields.get("unit_address") or "")
                        if not position or len(position) < 3 or not unit_address:
                            continue
                        distance = math.hypot(
                            float(position[0]) - player.position[0],
                            float(position[2]) - player.position[2],
                        )
                        candidates.append((tier, distance, row, fields))
                    if not candidates:
                        if not idle_notified:
                            if tiers and alive_total:
                                message = (
                                    f"自动打怪：没有匹配名称「{self.auto_name_filter_var.get().strip()}」"
                                    f"的存活怪物（存活 {alive_total} 个），等待刷新…"
                                )
                            else:
                                message = (
                                    "自动打怪：当前地图没有存活怪物"
                                    f"（已加载单位 {len(snapshot.entities)} 个），等待刷新…"
                                )
                            self._events.put(("notice", message))
                            idle_notified = True
                        stop.wait(1.0)
                        continue
                    idle_notified = False
                    attack_range, range_label = self._attack_range(
                        pm, bridge, snapshot.scene_address, player.hero
                    )
                    candidates.sort(
                        key=lambda item: (
                            item[0],
                            0 if item[1] <= attack_range else 1,
                            item[1],
                        )
                    )
                    chosen = candidates[0]
                    if last_target:
                        current = next(
                            (
                                item for item in candidates
                                if int(item[2].get("unit_id") or 0) == last_target
                            ),
                            None,
                        )
                        if (
                            current
                            and current[0] == chosen[0]
                            and (current[1] <= attack_range + 2.0 or last_target == dodge_hold_target)
                        ):
                            chosen = current
                    _tier, distance, row, fields = chosen
                    chosen_id = int(fields.get("unit_id") or row.get("unit_id") or 0)
                    if dodge_hold_target and chosen_id != dodge_hold_target:
                        dodge_hold_target = 0
                        dodge_hold_logged = False
                    if (path_mode and dodge_hold_target and chosen_id == dodge_hold_target
                            and attack_range < distance):
                        if not dodge_hold_logged:
                            self._events.put(("notice", f"躲避后尝试攻击：{row['name']} 距离 {distance:.1f}m，不主动寻路回追；是否能命中由游戏决定"))
                            dodge_hold_logged = True
                        hold_after_dodge = True
                    else:
                        hold_after_dodge = False
                    if distance <= attack_range:
                        dodge_hold_target = 0
                        dodge_hold_logged = False
                    if dodge is not None and (dodge.active or dodge.casting):
                        # 看门线程刚发现红圈，或 BOSS 正在放危险技能：
                        # 这一 tick 不出手，避免攻击动作锁住移动、错过走位窗口。
                        stop.wait(0.08)
                        continue
                    # 与躲避走位互斥：拿不到锁说明看门线程正在走位，这一轮不出手，
                    # 避免寻路/攻击指令覆盖走位（表现就是走一下停一下）。
                    move_lock = getattr(dodge, "move_lock", None)
                    locked = False
                    if move_lock is not None:
                        locked = move_lock.acquire(timeout=0.2)
                        if not locked or dodge.active:
                            if locked:
                                move_lock.release()
                            stop.wait(0.1)
                            continue
                    try:
                        result = self._engage_target(
                            pm, bridge, snapshot.scene_address, row, fields, player, distance,
                            mode="path" if path_mode else "attack",
                            force_attack=not path_mode or hold_after_dodge,
                            attack_range=attack_range,
                            range_label=range_label,
                        )
                    finally:
                        if locked:
                            move_lock.release()
                    tick += 1
                    unit_id = int(result.get("unit_id") or 0)
                    if result["action"] == "selected":
                        wait_seconds = 1.0
                        if unit_id != last_target or tick % 10 == 0:
                            self._events.put((
                                "notice",
                                f"自动打怪：已选中 {row['name']}（距离 {distance:.1f}m > "
                                f"范围 {result.get('range')}m，{result.get('range_label')}，站桩等待）",
                            ))
                    elif result["action"] == "navigate":
                        wait_seconds = 1.2
                        if result.get("path_error"):
                            self._events.put((
                                "notice",
                                f"自动寻路打怪：A* 寻路失败（{result.get('path_error')}）",
                            ))
                        elif unit_id != last_target or tick % 3 == 0:
                            self._events.put((
                                "notice",
                                f"自动寻路打怪：{row['name']} 距离 {distance:.1f}m > "
                                f"范围 {result.get('range')}m（{result.get('range_label')}），"
                                f"A* 原始 {result.get('path_raw_count')} 点 / 平滑 "
                                f"{result.get('path_floyd_count')} 点，"
                                f"移动={result.get('navigated')}",
                            ))
                    elif result["action"] == "dodged":
                        # 选中后红圈出现：这一轮放弃出手，交给躲避走位。
                        wait_seconds = 0.1
                    else:
                        wait_seconds = interval
                        if unit_id != last_target:
                            prefix = "已选中并尝试攻击" if result.get("forced") else "目标"
                            self._events.put((
                                "notice",
                                f"自动{'寻路' if path_mode else ''}打怪：{prefix} {row['name']}"
                                f"（距离 {distance:.1f}m，范围 {result.get('range')}m "
                                f"{result.get('range_label')}，unit_id={unit_id}）",
                            ))
                        elif tick % 20 == 0:
                            self._events.put((
                                "notice",
                                f"自动{'寻路' if path_mode else ''}打怪：持续攻击 {row['name']}"
                                f"（距离 {distance:.1f}m，范围 {result.get('range')}m "
                                f"{result.get('range_label')}）",
                            ))
                    last_target = unit_id
                except Exception as exc:  # noqa: BLE001
                    message = str(exc)
                    if "正在处理" in message or "超时" in message:
                        stop.wait(0.3)
                        continue
                    if "已死亡" in message:
                        # 选怪瞬间目标被击杀：跳过这一只，继续找下一只。
                        last_target = 0
                        stop.wait(0.2)
                        continue
                    self._events.put(("notice", f"自动打怪已停止：{message}"))
                    break
                stop.wait(wait_seconds)
        finally:
            if dodge is not None:
                dodge.stop()
            self._events.put(("auto_attack_stopped", None))

    def open_scene_window(self) -> None:
        """打开强制切场景实验窗口（仅 dev 研究用，不保证服务端同步）。"""
        window = self._scene_window
        if window is not None and window.winfo_exists():
            window.deiconify()
            window.lift()
            return

        window = tk.Toplevel(self)
        window.title("侠义九州 · 切场景实验")
        window.geometry("880x440")
        window.minsize(760, 360)
        window.columnconfigure(0, weight=1)
        window.rowconfigure(3, weight=1)
        self._scene_window = window

        controls = ttk.Frame(window, padding=10)
        controls.grid(row=0, column=0, sticky="ew")
        ttk.Label(controls, text="目标地图").pack(side="left")
        combo = ttk.Combobox(controls, state="readonly", width=34)
        combo.pack(side="left", padx=(4, 12))
        self._scene_map_combo = combo
        self._scene_map_choices = {}
        try:
            table = json.loads(
                (local_root(ROOT) / "runtime" / "reports" / "map_names.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            table = {}
        def map_sort_key(pair: tuple[str, Any]) -> int:
            try:
                return int(pair[0])
            except (TypeError, ValueError):
                return 0

        for key, item in sorted(table.items(), key=map_sort_key):
            if not isinstance(item, dict):
                continue
            try:
                map_id = int(key)
            except (TypeError, ValueError):
                continue
            label = f"{key} {item.get('name') or ''} | {item.get('scene') or '-'}"
            self._scene_map_choices[label] = {
                "map_id": map_id,
                "scene": str(item.get("scene") or ""),
                "resource": str(item.get("resource") or ""),
            }
        self._scene_all_labels = list(self._scene_map_choices)
        combo["values"] = self._scene_all_labels
        if self._scene_map_choices:
            first = next(iter(self._scene_map_choices))
            combo.set(first)
            self._scene_apply_choice(first)
        ttk.Label(controls, text="筛选").pack(side="left")
        ttk.Entry(controls, textvariable=self._scene_filter_var, width=14).pack(side="left", padx=(4, 12))
        ttk.Label(controls, text="建议先点“重载当前地图”验证调用链").pack(side="left")
        combo.bind("<<ComboboxSelected>>", lambda _event: self._scene_apply_choice(combo.get()))
        self._scene_filter_var.trace_add("write", lambda *_: self._scene_filter_maps())

        fields = ttk.Frame(window, padding=(10, 0))
        fields.grid(row=1, column=0, sticky="ew")
        ttk.Label(fields, text="地图 ID").pack(side="left")
        ttk.Entry(fields, textvariable=self._scene_map_id_var, width=8).pack(side="left", padx=(4, 12))
        ttk.Label(fields, text="场景名").pack(side="left")
        ttk.Entry(fields, textvariable=self._scene_scene_var, width=24).pack(side="left", padx=(4, 12))
        ttk.Label(fields, text="资源名").pack(side="left")
        ttk.Entry(fields, textvariable=self._scene_resource_var, width=20).pack(side="left", padx=(4, 12))

        actions = ttk.Frame(window, padding=10)
        actions.grid(row=2, column=0, sticky="ew")
        self._button(
            actions, "重载当前地图", lambda: self._scene_dispatch(True), style="Accent.TButton"
        ).pack(side="left")
        self._button(
            actions, "执行切场景", lambda: self._scene_dispatch(False), style="Accent.TButton"
        ).pack(side="left", padx=(8, 0))
        self._button(actions, "清空日志", self._scene_clear_log).pack(side="left", padx=(8, 0))
        ttk.Label(
            actions,
            text="仅客户端切场景；跨图后服务端状态可能不同步，必要时重新登录",
        ).pack(side="left", padx=12)

        log = scrolledtext.ScrolledText(window, height=12, state="disabled", font=("Consolas", 9))
        log.grid(row=3, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self._scene_log = log

        def close_window() -> None:
            self._scene_window = None
            self._scene_log = None
            window.destroy()

        window.protocol("WM_DELETE_WINDOW", close_window)

    def _scene_filter_maps(self) -> None:
        combo = self._scene_map_combo
        if combo is None or not combo.winfo_exists():
            return
        text = self._scene_filter_var.get().strip().lower()
        values = [
            label for label in self._scene_all_labels if not text or text in label.lower()
        ] or self._scene_all_labels
        combo["values"] = values
        if values and combo.get() not in values:
            combo.set(values[0])
            self._scene_apply_choice(values[0])

    def _scene_apply_choice(self, label: str) -> None:
        choice = self._scene_map_choices.get(label)
        if not choice:
            return
        self._scene_map_id_var.set(str(choice["map_id"]))
        self._scene_scene_var.set(choice["scene"])
        self._scene_resource_var.set(choice["resource"])

    def _scene_append(self, message: str) -> None:
        log = self._scene_log
        if log is None or not log.winfo_exists():
            return
        log.configure(state="normal")
        log.insert("end", message.rstrip() + "\n")
        log.see("end")
        log.configure(state="disabled")

    def _scene_clear_log(self) -> None:
        log = self._scene_log
        if log is None or not log.winfo_exists():
            return
        log.configure(state="normal")
        log.delete("1.0", "end")
        log.configure(state="disabled")

    def _scene_dispatch(self, reload_current: bool) -> None:
        window = self._scene_window
        if window is None or not window.winfo_exists():
            return
        if self._scene_busy:
            self._scene_append("已有切场景任务在运行，请等待结束")
            return
        # Tk variables belong to the UI thread; capture the chosen target here.
        target_scene = self._scene_scene_var.get().strip()
        target_resource = self._scene_resource_var.get().strip()
        target_map_id = self._scene_map_id_var.get().strip()
        self._scene_busy = True
        messages: queue.Queue[str] = queue.Queue()
        thread_ref: dict[str, threading.Thread] = {}

        def poll() -> None:
            if not window.winfo_exists():
                thread = thread_ref.get("thread")
                if thread is not None and thread.is_alive():
                    self.after(120, poll)
                else:
                    self._scene_busy = False
                return
            while True:
                try:
                    message = messages.get_nowait()
                except queue.Empty:
                    break
                self._scene_append(message)
            thread = thread_ref.get("thread")
            if (thread is not None and thread.is_alive()) or not messages.empty():
                window.after(120, poll)
            else:
                self._scene_busy = False

        def worker() -> None:
            from memory.xyjz_bridge import CAP_LOAD_SCENE
            from tools.map_init_capture import read_current_map_context

            try:
                pm, bridge = self._require()
                info = bridge.ping()
                if not (int(info.capabilities) & CAP_LOAD_SCENE):
                    messages.put(
                        "当前 bridge 不支持切场景：请完全重启游戏后重新连接"
                        "（bridge build 2026111402）。"
                    )
                    return
                current = read_current_map_context(
                    pm,
                    bridge.task_reflect(),
                    scene_address=self._state.scene_address,
                ) or {}
                messages.put(
                    f"当前地图：{current.get('map_id')} {current.get('map_name') or ''} "
                    f"scene={current.get('scene_name') or '-'} "
                    f"resource={current.get('resource_name') or '-'}"
                )
                if reload_current:
                    if not current:
                        raise RuntimeError("无法读取当前地图，不能重载；请等待游戏场景加载后重试")
                    scene = str(current.get("scene_name") or "")
                    resource = str(current.get("resource_name") or "")
                    map_id = int(current.get("map_id") or 0)
                else:
                    scene = target_scene
                    resource = target_resource
                    map_id = int(target_map_id or 0)
                if not scene:
                    raise RuntimeError("场景名为空，无法切场景")
                messages.put(f"调用 LoadScene：map_id={map_id} scene={scene} resource={resource}")
                raw = bridge.load_scene(scene, resource, map_id, timeout=35.0)
                messages.put(raw)
                try:
                    result = json.loads(raw)
                except (TypeError, ValueError):
                    result = {}
                if isinstance(result, dict):
                    if result.get("dispatched") is False:
                        messages.put("LoadScene 未成功派发，停止观察。")
                        return
                    if result.get("params") == (
                        "System.String,System.Action<YooAsset.SceneOperationHandle>,"
                        "System.Action<System.Int32>"
                    ):
                        messages.put("该 LoadScene 方法只接收场景字符串；资源名和地图 ID 未作为参数传入。派发成功不代表切图完成。")
                self._state.scene_address = 0
                changed = False
                deadline = time.monotonic() + 12.0
                while time.monotonic() < deadline:
                    time.sleep(2.0)
                    try:
                        after = read_current_map_context(pm, bridge.task_reflect()) or {}
                    except Exception as exc:
                        messages.put(f"读取地图失败：{exc}")
                        continue
                    if after and current and after.get("map_id") and (
                        after.get("map_id") != current.get("map_id")
                        or (after.get("scene_name") and current.get("scene_name")
                            and after.get("scene_name") != current.get("scene_name"))
                    ):
                        messages.put(
                            f"检测到地图变化：{after.get('map_id')} "
                            f"{after.get('map_name') or ''} scene={after.get('scene_name')}"
                        )
                        changed = True
                        break
                if not changed:
                    messages.put("观察结束：未确认业务地图变化；该结果不能判断场景资源是否加载或服务端是否拒绝。")
            except Exception as exc:
                messages.put(f"失败：{exc}")

        thread = threading.Thread(target=worker, name="xyjz-scene-switch", daemon=True)
        thread_ref["thread"] = thread
        thread.start()
        window.after(120, poll)

    def open_resource_window(self) -> None:
        """打开当前地图动态刷新出来的资源点（采集物/矿点）。

        数据来自当前场景已加载的采集物单位（``kind == 采集物``），不是离线
        点位表；每次刷新都重新读取，能看到动态刷新的矿点。
        """
        window = self._resource_window
        if window is not None and window.winfo_exists():
            window.deiconify()
            window.lift()
            self._refresh_resource_points()
            return

        window = tk.Toplevel(self)
        window.title("侠义九州 · 当前地图资源")
        window.geometry("900x520")
        window.minsize(760, 420)
        window.columnconfigure(0, weight=1)
        window.rowconfigure(1, weight=1)
        self._resource_window = window

        controls = ttk.Frame(window, padding=10)
        controls.grid(row=0, column=0, columnspan=2, sticky="ew")
        self._button(controls, "刷新当前地图资源", self._refresh_resource_points,
                     style="Accent.TButton").pack(side="left")
        ttk.Label(controls, textvariable=self._resource_summary_var).pack(side="left", padx=12)
        ttk.Label(controls, text="列表为当前场景已加载的采集物；双击瞬移").pack(side="right")

        columns = ("kind", "name", "config_id", "position", "dist", "unit_id")
        tree = ttk.Treeview(window, columns=columns, show="headings", selectmode="browse")
        for key, label, width in (
            ("kind", "类型", 70), ("name", "名称", 170), ("config_id", "配置 ID", 110),
            ("position", "坐标 (x, y, z)", 210), ("dist", "距离", 70),
            ("unit_id", "运行时 unit_id", 180),
        ):
            tree.heading(key, text=label)
            tree.column(key, width=width, anchor="w")
        scrollbar = ttk.Scrollbar(window, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.grid(row=1, column=0, sticky="nsew", padx=(10, 0), pady=(0, 10))
        scrollbar.grid(row=1, column=1, sticky="ns", padx=(0, 10), pady=(0, 10))
        tree.bind("<Double-1>", self._resource_double_click)
        self._resource_tree = tree
        self._refresh_resource_points()

    def open_npc_dialog_window(self) -> None:
        """打开 NPC 对话 / 远程任务实验窗口。

        列表来自共享扫描内核读取的当前场景单位；接取/提交通过 bridge 调用
        热更 ``Sining.TaskMessage``，NPC 参数使用运行时 unit_id。
        """
        window = self._dialog_window
        if window is not None and window.winfo_exists():
            window.deiconify()
            window.lift()
            return

        window = tk.Toplevel(self)
        window.title("侠义九州 · NPC 对话 / 远程任务")
        window.geometry("980x620")
        window.minsize(820, 500)
        window.columnconfigure(0, weight=1)
        window.rowconfigure(1, weight=1)
        window.rowconfigure(3, weight=1)
        self._dialog_window = window

        controls = ttk.Frame(window, padding=10)
        controls.grid(row=0, column=0, sticky="ew")
        ttk.Label(controls, text="地图").pack(side="left")
        self._dialog_map_combo = ttk.Combobox(
            controls, textvariable=self._dialog_map_var, state="readonly", width=18
        )
        self._dialog_map_combo.pack(side="left", padx=(4, 8))
        self._dialog_map_combo.bind("<<ComboboxSelected>>", self._dialog_map_selected)
        self._button(controls, "读取当前地图 NPC", self._refresh_dialog_npcs, style="Accent.TButton").pack(
            side="left"
        )
        ttk.Label(controls, textvariable=self._dialog_npc_var).pack(side="left", padx=12)
        ttk.Label(controls, text="NPC 点位固定，列表来自本地配置；执行任务时才解析 unit_id").pack(side="right")

        body = ttk.PanedWindow(window, orient="horizontal")
        body.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=10, pady=(0, 8))

        left = ttk.Frame(body)
        body.add(left, weight=3)
        left.rowconfigure(1, weight=1)
        left.columnconfigure(0, weight=1)
        ttk.Label(left, text="NPC 点位（本地配置）").grid(row=0, column=0, sticky="w", pady=(0, 4))
        columns = ("name", "task", "config_id", "point_id", "position")
        tree = ttk.Treeview(left, columns=columns, show="headings", selectmode="browse")
        for key, label, width in (
            ("name", "NPC 名称", 180),
            ("task", "任务", 56),
            ("config_id", "配置 ID", 90),
            ("point_id", "点位 ID", 90),
            ("position", "坐标 (x, y, z)", 180),
        ):
            tree.heading(key, text=label)
            tree.column(key, width=width, anchor="w")
        scrollbar = ttk.Scrollbar(left, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.grid(row=1, column=0, sticky="nsew")
        scrollbar.grid(row=1, column=1, sticky="ns")
        tree.bind("<<TreeviewSelect>>", self._select_dialog_npc)
        self._dialog_tree = tree

        right = ttk.Frame(body)
        body.add(right, weight=2)
        right.rowconfigure(1, weight=1)
        right.columnconfigure(0, weight=1)
        right_header = ttk.Frame(right)
        right_header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Label(right_header, text="我的当前任务").pack(side="left")
        self._button(right_header, "刷新", self._refresh_my_tasks).pack(side="right")
        self._button(right_header, "任务字段诊断", self._dump_task_fields).pack(
            side="right", padx=(0, 6)
        )
        self._button(right_header, "走到任务怪", self._goto_task_monster).pack(
            side="right", padx=(0, 6)
        )
        task_columns = ("name", "objective", "config_id", "server_task_id", "state")
        task_tree = ttk.Treeview(right, columns=task_columns, show="headings", selectmode="browse")
        for key, label, width in (
            ("name", "任务", 130),
            ("objective", "当前目标", 210),
            ("config_id", "配置ID", 80),
            ("server_task_id", "服务端ID", 110),
            ("state", "状态", 60),
        ):
            task_tree.heading(key, text=label)
            task_tree.column(key, width=width, anchor="w")
        task_scrollbar = ttk.Scrollbar(right, orient="vertical", command=task_tree.yview)
        task_tree.configure(yscrollcommand=task_scrollbar.set)
        task_tree.grid(row=1, column=0, sticky="nsew")
        task_scrollbar.grid(row=1, column=1, sticky="ns")
        task_tree.bind("<<TreeviewSelect>>", self._select_my_task)
        self._dialog_task_tree = task_tree

        actions = ttk.Frame(window, padding=(10, 0))
        actions.grid(row=2, column=0, columnspan=2, sticky="ew")
        actions.columnconfigure(7, weight=1)
        ttk.Label(actions, text="该NPC任务").grid(row=0, column=0, sticky="w", pady=3)
        self._dialog_task_combo = ttk.Combobox(actions, state="readonly", width=30)
        self._dialog_task_combo.grid(row=0, column=1, columnspan=2, sticky="w", padx=(4, 12))
        self._dialog_task_combo.bind("<<ComboboxSelected>>", self._dialog_task_selected)
        ttk.Label(actions, text="任务配置ID").grid(row=0, column=3, sticky="e", padx=(0, 4))
        ttk.Entry(actions, textvariable=self.dialog_task_var, width=9).grid(row=0, column=4, sticky="w")
        self._button(actions, "探测任务接口", lambda: self._task_action("probe")).grid(
            row=0, column=5, padx=(12, 0)
        )
        self._button(actions, "导航到该NPC", self._navigate_to_npc).grid(
            row=0, column=6, padx=(6, 0)
        )
        ttk.Checkbutton(
            actions, text="自动主线", variable=self.dialog_auto_loop_var
        ).grid(row=0, column=7, padx=(12, 0), sticky="w")
        self._auto_task_button = self._button(actions, "开启自动任务", self.toggle_auto_tasks)
        self._auto_task_button.grid(row=0, column=8, padx=(6, 0), sticky="w")

        ttk.Label(actions, text="服务端任务ID").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Entry(actions, textvariable=self.dialog_server_task_var, width=18).grid(
            row=1, column=1, columnspan=2, sticky="w", padx=(4, 12)
        )
        ttk.Label(actions, text="奖励物品ID").grid(row=1, column=3, sticky="e", padx=(0, 4))
        ttk.Entry(actions, textvariable=self.dialog_reward_var, width=9).grid(row=1, column=4, sticky="w")
        self._button(actions, "接取任务", lambda: self._task_action("accept"), style="Accent.TButton").grid(
            row=1, column=5, padx=(12, 0)
        )
        self._button(actions, "提交任务", lambda: self._task_action("submit"), style="Accent.TButton").grid(
            row=1, column=6, padx=(6, 0)
        )
        ttk.Checkbutton(
            actions, text="距离远时自动寻路靠近", variable=self.dialog_auto_approach_var
        ).grid(row=1, column=7, padx=(12, 0), sticky="w")
        ttk.Checkbutton(
            actions, text="完成后返回", variable=self.dialog_return_var
        ).grid(row=1, column=8, padx=(10, 0), sticky="w")
        ttk.Checkbutton(
            actions,
            text="自动攻击任务怪（走到后自动选中并普攻）",
            variable=self.dialog_auto_attack_var,
        ).grid(row=2, column=0, columnspan=5, sticky="w", pady=(2, 4))

        dialog_log = scrolledtext.ScrolledText(window, height=10, wrap="word", state="disabled")
        dialog_log.grid(row=3, column=0, columnspan=2, sticky="nsew", padx=10, pady=10)
        self._dialog_log = dialog_log
        self._load_dialog_npc_catalog()
        self._load_task_catalog()
        self._dialog_write("NPC 不会移动，列表直接来自本地点位表；选地图即可，无需实时扫描。")

    def _dialog_write(self, message: str) -> None:
        log = self._dialog_log
        if log is None or not log.winfo_exists():
            self._log(message)
            return
        log.configure(state="normal")
        log.insert("end", message + "\n")
        log.see("end")
        log.configure(state="disabled")

    def _load_dialog_npc_catalog(self) -> None:
        """加载本地 NPC 点位目录（NPC 固定不动，无需实时读取场景）。"""
        path = local_root(ROOT) / "runtime" / "reports" / "all_map_npcs.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self._dialog_write(f"NPC 点位数据读取失败：{exc}")
            return
        points = [point for point in data.get("points") or [] if isinstance(point, dict)]
        self._dialog_npc_points = points
        names: dict[int, str] = {}
        for point in points:
            map_id = int(point.get("map_id") or 0)
            if map_id:
                names.setdefault(map_id, str(point.get("map_name") or f"地图{map_id}"))
        self._dialog_map_names = names
        self._dialog_map_choices = {f"{map_id} {name}": map_id for map_id, name in sorted(names.items())}
        if self._dialog_map_combo is not None:
            self._dialog_map_combo["values"] = list(self._dialog_map_choices)
        self._dialog_write(f"本地 NPC 点位目录：{len(points)} 个，覆盖 {len(names)} 张地图")

    def _load_task_catalog(self) -> None:
        """加载本地任务配置，用于按 NPC 预填任务 ID。"""
        from tools.npc_dialog_config import load_npc_tasks

        try:
            data = load_npc_tasks()
        except Exception as exc:  # noqa: BLE001
            self._dialog_write(f"任务配置读取失败：{exc}")
            return
        self._npc_task_catalog = dict(data["by_npc"])
        self._task_by_id = dict(data["by_id"])
        self._unit_names = dict(data.get("npc_names") or {})
        self._unit_types = dict(data.get("unit_types") or {})
        self._dialog_write(
            f"任务配置：{len(data['by_id'])} 个任务，覆盖 {len(self._npc_task_catalog)} 个 NPC"
        )

    def _dialog_map_selected(self, _event: Any = None) -> None:
        self._refresh_dialog_npcs()

    def _static_npc_rows(self, map_id: int) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for point in self._dialog_npc_points:
            if int(point.get("map_id") or 0) != int(map_id):
                continue
            position = tuple(float(value) for value in point.get("position") or ())
            if len(position) != 3:
                continue
            rows.append(
                {
                    "name": str(point.get("name") or "(无名)"),
                    "config_id": int(point.get("config_id") or 0),
                    "point_id": int(point.get("point_id") or 0),
                    "position": position,
                    "has_task": int(point.get("config_id") or 0) in self._npc_task_catalog,
                }
            )
        rows.sort(key=lambda item: (str(item["name"]), item["config_id"]))
        return rows

    def _refresh_dialog_npcs(self) -> None:
        """按地图列出静态 NPC 点位；未选地图时才读取一次当前地图 ID。"""
        choice = self._dialog_map_var.get().strip()
        selected_map = int(self._dialog_map_choices.get(choice, 0))
        if selected_map:
            self._show_dialog_npcs(
                {
                    "rows": self._static_npc_rows(selected_map),
                    "map_id": selected_map,
                    "map_name": self._dialog_map_names.get(selected_map, choice),
                }
            )
            return

        def action() -> dict[str, Any]:
            from tools.map_init_capture import read_current_map_context

            pm, bridge = self._require()
            if not self._state.scene_address:
                raise RuntimeError("请先「实时扫描」一次以确定当前地图，或在上方选择地图")
            current = read_current_map_context(
                pm,
                bridge.task_reflect(),
                scene_address=self._state.scene_address,
            )
            if not current:
                raise RuntimeError("未能读取当前地图")
            map_id = int(current["map_id"])
            map_name = str(current.get("map_name") or f"地图{map_id}")
            return {
                "rows": self._static_npc_rows(map_id),
                "map_id": map_id,
                "map_name": map_name,
            }

        self._run("读取NPC列表", frozenset({"scan"}), action)

    def _show_dialog_npcs(self, result: dict[str, Any]) -> None:
        tree = self._dialog_tree
        if tree is None or not tree.winfo_exists():
            return
        rows = list(result.get("rows") or [])
        self._dialog_rows = rows
        map_id = int(result.get("map_id") or 0)
        map_name = str(result.get("map_name") or f"地图{map_id}")
        self._dialog_map_id = map_id
        label = f"{map_id} {map_name}"
        if label in self._dialog_map_choices and self._dialog_map_var.get() != label:
            self._dialog_map_var.set(label)
        tree.delete(*tree.get_children())
        for index, row in enumerate(rows):
            tree.insert(
                "",
                "end",
                iid=str(index),
                values=(
                    row["name"],
                    "[任务]" if row.get("has_task") else "",
                    row["config_id"],
                    row["point_id"],
                    self._display_value(row.get("position")),
                ),
            )
        self._dialog_write(f"地图 {map_id}（{map_name}）：本地 NPC 点位 {len(rows)} 个")
        with_tasks = sum(1 for row in rows if int(row["config_id"]) in self._npc_task_catalog)
        self._dialog_write(f"其中 {with_tasks} 个 NPC 在本地任务配置里挂了任务，点选可查看详情")

    def _select_dialog_npc(self, _event: Any = None) -> None:
        tree = self._dialog_tree
        if tree is None or not tree.selection():
            return
        index = int(tree.selection()[0])
        if not 0 <= index < len(self._dialog_rows):
            return
        self._dialog_npc = self._dialog_rows[index]
        self._dialog_npc_var.set(
            f"{self._dialog_npc['name']}（配置 {self._dialog_npc['config_id']}）"
        )
        tasks = self._npc_task_catalog.get(int(self._dialog_npc["config_id"]), [])
        self._dialog_task_choices = {f"{task['task_id']} {task['name']}": task for task in tasks}
        self._fill_npc_tasks()
        accepted = {int(row.get("config_id") or 0) for row in self._dialog_tasks_rows}
        name = self._dialog_npc["name"]
        config_id = self._dialog_npc["config_id"]
        if tasks:
            self._dialog_write(f"{name}（配置 {config_id}）挂了 {len(tasks)} 个任务：")
            for task in tasks:
                task_id = int(task["task_id"])
                if task_id in accepted:
                    mark = "已接取"
                elif task_id in self._can_get_tasks:
                    mark = "可接取"
                else:
                    mark = "未解锁/已完成"
                self._dialog_write(
                    f"  [{mark}] {task['task_id']} {task['name']} - {task['describe']}"
                    + (f"；目标：{task['objective']}" if task.get("objective") else "")
                )
        else:
            self._dialog_write(f"{name}（配置 {config_id}）在本地任务配置里没有任务")
        if self._state.bridge is not None and not self._dialog_tasks_rows:
            self._refresh_my_tasks()

    def _fill_npc_tasks(self) -> None:
        """按服务端可接列表和我的任务标记状态，并自动选下一个可做任务。"""
        combo = self._dialog_task_combo
        if combo is None or self._dialog_npc is None:
            return
        accepted = {int(row.get("config_id") or 0) for row in self._dialog_tasks_rows}
        can_get = self._can_get_tasks
        tasks = self._npc_task_catalog.get(int(self._dialog_npc["config_id"]), [])
        # 顺序：已接取 > 可接取 > 其他（已完成/未解锁），保持任务 ID 顺序
        ordered = sorted(
            tasks,
            key=lambda task: (
                0 if int(task["task_id"]) in accepted else 1 if int(task["task_id"]) in can_get else 2,
                int(task["task_id"]),
            ),
        )
        choices: dict[str, dict[str, Any]] = {}
        for task in ordered:
            task_id = int(task["task_id"])
            label = f"{task['task_id']} {task['name']}"
            if task_id in accepted:
                label += "（已接取）"
            elif task_id in can_get:
                label += "（可接取）"
            choices[label] = task
        self._dialog_task_choices = choices
        combo["values"] = list(choices)

        chosen = None
        if self._preferred_task_config:
            chosen = next(
                (task for task in tasks if int(task["task_id"]) == self._preferred_task_config),
                None,
            )
            self._preferred_task_config = 0
        if chosen is None:
            chosen = next((task for task in tasks if int(task["task_id"]) in accepted), None)
        if chosen is None:
            chosen = next((task for task in tasks if int(task["task_id"]) in can_get), None)
        if chosen is None and tasks:
            chosen = tasks[0]

        if chosen is not None:
            label = next((text for text, task in choices.items() if task is chosen), None)
            if label:
                combo.set(label)
            self.dialog_task_var.set(str(chosen["task_id"]))
            self._fill_server_task_id(chosen["task_id"])
        else:
            combo.set("")
            self.dialog_task_var.set("")
            self.dialog_server_task_var.set("0")

    def _next_npc_task_config(self, config_id: int) -> int:
        """当前 NPC 任务列表里，指定任务的下一个任务配置 ID。"""
        if self._dialog_npc is None:
            return 0
        tasks = self._npc_task_catalog.get(int(self._dialog_npc["config_id"]), [])
        ids = [int(task["task_id"]) for task in tasks]
        if int(config_id) in ids:
            index = ids.index(int(config_id))
            if index + 1 < len(ids):
                return ids[index + 1]
        return 0

    def _current_task(self, config_id: int) -> dict[str, Any] | None:
        for row in self._dialog_tasks_rows:
            if int(row.get("config_id") or 0) == int(config_id):
                return row
        return None

    def _fill_server_task_id(self, config_id: int) -> None:
        """已接取的任务自动填服务端任务ID；未接取则清零。"""
        row = self._current_task(config_id)
        self.dialog_server_task_var.set(str(row["server_task_id"]) if row else "0")

    def _dialog_task_selected(self, _event: Any = None) -> None:
        combo = self._dialog_task_combo
        if combo is None:
            return
        task = self._dialog_task_choices.get(combo.get())
        if task is None:
            return
        self.dialog_task_var.set(str(task["task_id"]))
        self._fill_server_task_id(task["task_id"])
        self._dialog_write(f"已选任务：{task['task_id']} {task['name']} - {task['describe']}")

    def _select_my_task(self, _event: Any = None) -> None:
        """选中「我的当前任务」时自动填配置 ID 与服务端任务 ID。"""
        tree = self._dialog_task_tree
        if tree is None or not tree.selection():
            return
        index = int(tree.selection()[0])
        if not 0 <= index < len(self._dialog_tasks_rows):
            return
        row = self._dialog_tasks_rows[index]
        self.dialog_task_var.set(str(row.get("config_id") or 0))
        self.dialog_server_task_var.set(str(row.get("server_task_id") or 0))
        state = "已完成" if row.get("finished") else "进行中"
        meta = self._task_by_id.get(int(row.get("config_id") or 0), {})
        self._dialog_write(
            f"已选我的任务：{row.get('name') or '(未知)'}"
            f"（配置 {row.get('config_id')}，服务端 {row.get('server_task_id')}，{state}）"
        )
        if meta:
            # 交任务 NPC：优先最后一步的 NPC 目标（如“与老里正对话”就是老里正），
            # 没有 NPC 步骤时才回退到任务发布 NPC。
            submit_npc = self._task_submit_npc(int(row.get("config_id") or 0)) or int(
                meta.get("npc_id") or 0
            )
            self._dialog_write(
                f"  当前目标：{meta.get('objective') or '(无步骤信息)'}；"
                f"交任务NPC：{self._unit_names.get(submit_npc, submit_npc)}"
            )
            self._write_task_targets(int(row.get("config_id") or 0))

    def _task_kill_targets(self, task_id: int) -> list[dict[str, Any]]:
        """任务里需要击杀的怪物步骤（UnitConfig 类型 3=怪物）。"""
        task = self._task_by_id.get(int(task_id)) or {}
        targets: list[dict[str, Any]] = []
        for step in task.get("steps") or []:
            config_id = int(step.get("target_config_id") or 0)
            if not config_id or self._unit_types.get(config_id) != 3:
                continue
            targets.append(
                {
                    "config_id": config_id,
                    "name": self._unit_names.get(config_id, str(config_id)),
                    "count": int(step.get("count") or 0),
                    "desc": step.get("desc") or "",
                }
            )
        return targets

    def _task_submit_npc(self, task_id: int) -> int:
        """交任务的 NPC：优先最后一步的 NPC 目标，其次任务发布 NPC。"""
        task = self._task_by_id.get(int(task_id)) or {}
        for step in reversed(task.get("steps") or []):
            config_id = int(step.get("target_config_id") or 0)
            if config_id and self._unit_types.get(config_id) == 2:
                return config_id
        return int(task.get("npc_id") or 0)

    def _write_task_targets(self, task_id: int) -> None:
        """打印任务击杀目标与可用寻路线索（刷怪点/已加载活怪）。"""
        targets = self._task_kill_targets(task_id)
        if not targets:
            return
        try:
            from tools.monster_points import points_for
        except Exception as exc:  # noqa: BLE001
            self._dialog_write(f"  刷怪点表读取失败：{exc}")
            return
        player = self._last_player_position
        map_id = int(self._dialog_map_id or 0)
        for target in targets:
            line = (
                f"  击杀目标：{target['name']}（配置 {target['config_id']}，"
                f"需 {target['count']} 只）"
            )
            all_points = points_for(target["config_id"])
            points = points_for(target["config_id"], map_id) if map_id else all_points
            if points:
                if player is not None:
                    nearest = min(
                        points,
                        key=lambda item: math.dist(
                            (item["position"][0], item["position"][2]),
                            (player[0], player[2]),
                        ),
                    )
                    nearest_distance = math.dist(
                        (nearest["position"][0], nearest["position"][2]),
                        (player[0], player[2]),
                    )
                    line += (
                        f"；当前地图 {len(points)} 个刷怪点，"
                        f"最近 {nearest_distance:.1f} 米（带上 X/Z 用「走到任务怪」）"
                    )
                else:
                    line += f"；当前地图 {len(points)} 个刷怪点"
            elif all_points:
                maps = sorted({int(point["map_id"]) for point in all_points if point["map_id"]})
                line += f"；当前地图没有刷怪点，其它地图：{maps[:6]}"
            else:
                line += "；没有静态刷怪点（副本/动态刷新）"
            self._dialog_write(line)

    @staticmethod
    def _nearest_live_monster(
        snapshot: Any, config_id: int, current: tuple[float, float]
    ) -> tuple[float, tuple[float, float, float]] | None:
        """当前已加载单位里，指定怪物配置的最近一只。"""
        best: tuple[float, tuple[float, float, float]] | None = None
        for entity in snapshot.entities:
            try:
                fields = json.loads(str(entity["fields"]))
            except (TypeError, ValueError):
                continue
            if fields.get("kind") != "怪物" or fields.get("is_dead"):
                continue
            if int(fields.get("config_id") or 0) != int(config_id):
                continue
            position = fields.get("position") or ()
            if len(position) < 3:
                continue
            distance = math.dist((float(position[0]), float(position[2])), current)
            if best is None or distance < best[0]:
                best = (distance, tuple(float(value) for value in position[:3]))
        return best

    @staticmethod
    def _live_monster_count(snapshot: Any) -> int:
        """快照里已加载的存活怪物数量（用于判断客户端是否读到了怪物）。"""
        count = 0
        for entity in snapshot.entities:
            try:
                fields = json.loads(str(entity["fields"]))
            except (TypeError, ValueError):
                continue
            if fields.get("kind") == "怪物" and not fields.get("is_dead"):
                count += 1
        return count

    def _walk_to_monster(
        self, pm: Any, bridge: Any, snapshot: Any, target: dict[str, Any]
    ) -> dict[str, Any]:
        """走到指定怪物附近：优先活怪；静态刷怪点没怪时自动换下一个点。

        静态刷怪点只是“可能刷怪”的位置，刚被清掉或还没刷新时那里没有怪，
        所以到达后必须再扫一次活怪，确认真的到了怪旁边。
        """
        from tools.live_movement import resolve_hero_move_binding
        from tools.monster_points import points_for

        config_id = int(target["config_id"])
        player = resolve_hero_move_binding(pm, bridge)
        current = (player.position[0], player.position[2])
        live = self._nearest_live_monster(snapshot, config_id, current)
        point_id = 0
        if live is not None:
            point = live[1]
            source = f"已加载的活怪（{live[0]:.1f} 米）"
        else:
            map_id = self._live_map_id() or int(self._dialog_map_id or 0)
            points = points_for(config_id) if not map_id else points_for(config_id, map_id)
            if not points:
                all_points = points_for(config_id)
                if all_points:
                    maps = sorted({int(item["map_id"]) for item in all_points if item["map_id"]})
                    raise RuntimeError(
                        f"当前地图没有 {target['name']} 的静态刷怪点，其它地图：{maps[:6]}"
                    )
                raise RuntimeError(
                    f"没有 {target['name']} 的静态刷怪点"
                    "（可能是副本/动态刷新，先在游戏里遇到一次或改用范围挂机）"
                )
            visited = self._monster_point_visited.setdefault(config_id, set())
            candidates = [item for item in points if int(item["point_id"]) not in visited]
            if not candidates:
                visited.clear()
                candidates = points
            nearest = min(
                candidates,
                key=lambda item: math.dist(
                    (item["position"][0], item["position"][2]), current
                ),
            )
            point = nearest["position"]
            point_id = int(nearest["point_id"])
            source = (
                f"静态刷怪点 {point_id}，"
                f"距离 {math.dist((point[0], point[2]), current):.1f} 米"
            )
        arrive_distance = 8.0
        distance = math.dist((point[0], point[2]), current)
        # 静态刷怪点要真正走进去（停在边缘会打不到）；活怪留 3 米攻击距离。
        stop = 1.5 if point_id else 3.0
        if distance > stop + 1.0:
            self._events.put(("notice", f"走向 {target['name']}：{source}，开始寻路…"))
        timeout = max(30.0, min(180.0, distance / 2.0 + 20.0))
        remaining = self._navigate_and_wait(
            pm, bridge, snapshot, point, stop_distance=stop, timeout=timeout
        )
        refreshed = self._load_scene_snapshot(pm, bridge)
        refreshed_player = resolve_hero_move_binding(pm, bridge)
        position = (refreshed_player.position[0], refreshed_player.position[2])
        live_after = self._nearest_live_monster(refreshed, config_id, position)
        if live_after is not None and live_after[0] > arrive_distance:
            # 静态刷怪点只是理论位置，活怪可能站在别的点/正在走动：
            # 按活怪的真实位置再走一段，直到真的靠近它。
            point = live_after[1]
            source = f"活怪实际位置（{live_after[0]:.1f} 米）"
            distance = math.dist((point[0], point[2]), position)
            if distance > 4.0:
                self._events.put(("notice", f"走向 {target['name']}：{source}，开始寻路…"))
            timeout = max(30.0, min(180.0, distance / 2.0 + 20.0))
            remaining = self._navigate_and_wait(
                pm, bridge, refreshed, point, stop_distance=3.0, timeout=timeout
            )
            refreshed = self._load_scene_snapshot(pm, bridge)
            refreshed_player = resolve_hero_move_binding(pm, bridge)
            live_after = self._nearest_live_monster(
                refreshed,
                config_id,
                (refreshed_player.position[0], refreshed_player.position[2]),
            )
        found = live_after is not None and live_after[0] <= arrive_distance
        if (
            not found
            and live_after is None
            and self._live_monster_count(refreshed) == 0
        ):
            # 客户端一个怪物都没读到（可能未同步/在遮挡区），无法用活怪校验：
            # 按“已到达刷怪点”处理，否则会在各个点之间无限来回。
            found = remaining <= 5.0
            if found:
                source = f"{source}（未读到怪物，按点位到达）"
        if not found and point_id:
            visited = self._monster_point_visited.setdefault(config_id, set())
            visited.add(point_id)
            self._events.put((
                "notice",
                f"{target['name']} 的刷怪点 {point_id} 没有活的怪"
                "（可能刚被清/未刷新），记下并换下一个点",
            ))
        elif found:
            self._monster_point_visited.pop(config_id, None)
        return {
            "name": target["name"],
            "source": source,
            "remaining": round(remaining, 1),
            "found": found,
            "point_id": point_id,
        }

    def _attack_task_monsters(
        self,
        pm: Any,
        bridge: Any,
        stop: threading.Event,
        task_config_id: int,
        monster_config_id: int,
        *,
        required: int = 0,
        seconds: float = 180.0,
    ) -> dict[str, Any]:
        """自动选中并普攻任务怪，直到任务状态显示完成/打够数量/附近没怪/超时。

        完成与否以「当前任务状态」（``TaskBaseInfo``）为准；本次击杀数只作为
        备用兜底（状态没刷新时也能收手）。

        返回 ``{"attacks": n, "kills": k, "reason": ...}``，reason 为：
        ``finished``（任务状态已完成）、``gone``（任务已不在任务栏）、
        ``killed``（达到所需数量）、``empty``（附近没有活怪）、``timeout``、
        ``stopped``。
        """
        from tools.live_combat import (
            current_attack_range,
            read_unit_health,
            select_and_attack,
        )
        from tools.live_movement import resolve_hero_move_binding
        from tools.mail_object_reader import _read_ptr
        from tools.task_live_reader import read_player_tasks

        snapshot = self._load_scene_snapshot(pm, bridge)
        scene = int(snapshot.scene_address)
        hero = _read_ptr(pm, scene + 104)
        range_value, range_label = current_attack_range(pm, bridge, scene, hero)
        deadline = time.monotonic() + seconds
        last_task_check = 0.0
        attacks = 0
        idle_rounds = 0
        killed_units: set[int] = set()
        reason = "timeout"
        while not stop.is_set() and time.monotonic() < deadline:
            now = time.monotonic()
            if now - last_task_check >= 2.0:
                last_task_check = now
                try:
                    rows = read_player_tasks(pm, scene, self._task_by_id)
                except Exception:  # noqa: BLE001
                    rows = []
                row = next(
                    (
                        item
                        for item in rows
                        if int(item.get("config_id") or 0) == int(task_config_id)
                    ),
                    None,
                )
                if row is None:
                    reason = "gone"
                    break
                if row.get("finished"):
                    reason = "finished"
                    break
            snapshot = self._load_scene_snapshot(pm, bridge)
            player = resolve_hero_move_binding(pm, bridge)
            current = (player.position[0], player.position[2])
            target = None
            for entity in snapshot.entities:
                try:
                    fields = json.loads(str(entity["fields"]))
                except (TypeError, ValueError):
                    continue
                if fields.get("kind") != "怪物" or fields.get("is_dead"):
                    continue
                if int(fields.get("config_id") or 0) != int(monster_config_id):
                    continue
                position = fields.get("position") or ()
                if len(position) < 3:
                    continue
                unit_id = int(fields.get("unit_id") or 0)
                if unit_id in killed_units:
                    continue
                distance = math.dist((float(position[0]), float(position[2])), current)
                if distance > 25.0:
                    continue
                if target is None or distance < target[0]:
                    target = (
                        distance,
                        int(str(fields.get("unit_address") or "0"), 0),
                        unit_id,
                        tuple(float(value) for value in position[:3]),
                        str(fields.get("name") or monster_config_id),
                    )
            if target is None:
                reason = "empty"
                break
            distance, unit_address, unit_id, position, name = target
            if distance > range_value:
                # 在攻击范围外：先走过去再出手。
                try:
                    self._navigate_and_wait(
                        pm,
                        bridge,
                        snapshot,
                        position,
                        stop_distance=max(1.5, range_value - 1.0),
                        timeout=max(15.0, distance / 2.0 + 10.0),
                    )
                except Exception as exc:  # noqa: BLE001
                    self._events.put(("notice", f"自动攻击：接近 {name} 失败（{exc}）"))
                continue
            try:
                # 已经确认在射程内，直接按攻击下发；范围判断交给这里的 distance，
                # 避免“范围外 1 米内”的灰区既不走过去也不出手。
                result = select_and_attack(
                    pm,
                    bridge,
                    scene,
                    hero,
                    unit_address,
                    distance=distance,
                    range_value=range_value,
                    range_label=range_label,
                    force_attack=True,
                )
            except Exception as exc:  # noqa: BLE001
                self._events.put(("notice", f"自动攻击：{name} 失败（{exc}）"))
                stop.wait(1.0)
                continue
            if not result.get("attacked"):
                idle_rounds += 1
                if idle_rounds % 10 == 1:
                    self._events.put((
                        "notice",
                        f"自动攻击：{name} 距离 {distance:.1f} 米"
                        f"（{range_label} 范围 {range_value:.1f} 米）未出手，"
                        f"目标锁定={result.get('target_ok')}",
                    ))
                stop.wait(0.8)
                continue
            attacks += 1
            idle_rounds = 0
            stop.wait(1.4)
            health = read_unit_health(pm, unit_address)
            # 只有明确读到 0 血才算击杀；读不到属性（None）不能当成死亡，
            # 否则会在 4/5 时就误判打满。
            if health is not None and health[0] <= 0:
                killed_units.add(unit_id)
                if required > 0 and len(killed_units) >= required:
                    reason = "killed"
                    self._events.put((
                        "notice",
                        f"自动攻击：{name} 已击杀 {len(killed_units)}/{required}，目标达成",
                    ))
                    break
            if attacks % 5 == 1:
                self._events.put((
                    "notice",
                    f"自动攻击：{name} 距离 {distance:.1f} 米"
                    f"（{range_label} 范围 {range_value:.1f} 米），"
                    f"已击杀 {len(killed_units)}/{required or '?'}，出手 {attacks} 次",
                ))
        if stop.is_set():
            reason = "stopped"
        return {"attacks": attacks, "kills": len(killed_units), "reason": reason}

    def _goto_task_monster(self) -> None:
        """走到「我的当前任务」里选中任务的击杀目标附近。"""
        tree = self._dialog_task_tree
        selection = tree.selection() if tree is not None else ()
        if not selection:
            self._dialog_write("请先在「我的当前任务」里选中一个打怪任务")
            return
        index = int(selection[0])
        if not 0 <= index < len(self._dialog_tasks_rows):
            return
        row = self._dialog_tasks_rows[index]
        targets = self._task_kill_targets(int(row.get("config_id") or 0))
        if not targets:
            self._dialog_write("该任务没有击杀目标（不是打怪任务）")
            return
        target = targets[0]

        def action() -> dict[str, Any]:
            pm, bridge = self._require()
            snapshot = self._load_scene_snapshot(pm, bridge)
            return self._walk_to_monster(pm, bridge, snapshot, target)

        self._run("走到任务怪", frozenset({"task"}), action)

    def _claim_full_scene_scan(self, cooldown: float = 5.0) -> bool:
        """全进程场景解析限速：同一时间窗口只允许一次，避免循环内反复重扫。"""
        now = time.monotonic()
        if now - self._full_scene_scan_at < cooldown:
            return False
        self._full_scene_scan_at = now
        return True

    def _load_scene_snapshot(self, pm: Any, bridge: Any) -> Any:
        """读取当前场景单位快照（优先用已验证的缓存地址）。"""
        from tools.task_live_reader import (
            layout_from_reflection,
            read_bound_task_state,
            read_live_task_state,
        )

        layout = self._state.task_layout
        snapshot = None
        if layout is not None:
            snapshot = read_bound_task_state(
                pm,
                layout,
                scene=self._state.scene_address,
                unit_component=self._state.unit_component_address,
                task_component=self._state.task_component_address,
            )
        if snapshot is None:
            if layout is None:
                layout = layout_from_reflection(bridge.task_reflect())
                self._state.task_layout = layout
            if not self._claim_full_scene_scan():
                raise RuntimeError("场景地址缓存失效，等待几秒后重试全进程扫描")
            snapshot = read_live_task_state(pm, layout)
            self._state.scene_address = snapshot.scene_address
            self._state.unit_component_address = snapshot.unit_component_address
            self._state.task_component_address = snapshot.task_component_address
        if not snapshot.scene_address:
            raise RuntimeError("未定位到 GameScene，请确认角色已进入地图")
        return snapshot

    def _unit_cache_path(self) -> Path:
        return local_root(ROOT) / "runtime" / "reports" / "npc_unit_ids.json"

    def _load_unit_cache(self) -> dict[str, int]:
        try:
            data = json.loads(self._unit_cache_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, dict):
            return {}
        return {str(key): int(value) for key, value in entries.items() if isinstance(value, int)}

    def _remember_unit_id(self, config_id: int, unit_id: int) -> None:
        """记住 NPC 配置 ID 对应的运行时 unit_id，远程时复用。"""
        key = f"{self._dialog_map_id}:{int(config_id)}"
        if self._npc_unit_cache.get(key) == int(unit_id):
            return
        self._npc_unit_cache[key] = int(unit_id)
        path = self._unit_cache_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"version": 1, "entries": self._npc_unit_cache},
                           ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
        except OSError:
            pass

    @staticmethod
    def _find_live_npc_unit(snapshot: Any, config_id: int) -> tuple[int, tuple[float, float, float] | None]:
        for row in snapshot.entities:
            fields = json.loads(str(row["fields"]))
            if fields.get("kind") != "NPC":
                continue
            if int(fields.get("config_id") or 0) != int(config_id):
                continue
            position = fields.get("position")
            coords = tuple(float(value) for value in position) if position else None
            return int(fields.get("unit_id") or 0), coords
        return 0, None

    def _plan_walk_path(
        self,
        pm: Any,
        bridge: Any,
        scene: int,
        hero: int,
        start_xz: tuple[float, float],
        end_xz: tuple[float, float],
    ) -> list[tuple[float, float]]:
        """请求一次客户端 A*，返回从起点到终点的路点列表（按行进顺序）。"""
        from tools.live_pathing import find_path

        def request(end: tuple[float, float]) -> list[tuple[float, float]]:
            data = find_path(pm, bridge, scene, hero, start_xz, end)
            raw = [
                (float(point[0]), float(point[1]))
                for point in data.get("points") or []
                if isinstance(point, (list, tuple)) and len(point) >= 2
            ]
            floyd = [
                (float(point[0]), float(point[1]))
                for point in data.get("floyd") or []
                if isinstance(point, (list, tuple)) and len(point) >= 2
            ]
            if len(floyd) >= 2:
                # Floyd 列表可能反序（终点→起点），只接受起点在前的版本。
                if math.dist(floyd[0], start_xz) <= math.dist(floyd[-1], start_xz):
                    return floyd
            return raw

        path = request(end_xz)
        if path:
            return path
        # 换图后 A* 可能还没就绪或缓存指向旧地图：清缓存重试一次。
        from tools.live_pathing import describe_path, reset_scene_cache

        reset_scene_cache(pm, scene)
        path = request(end_xz)
        if path:
            return path
        # 目标点可能落在不可走格子（NPC 站在建筑/传送点里）：退化为朝目标
        # 方向的近点，分段逼近，避免整条导航直接失败。
        dx = float(end_xz[0]) - float(start_xz[0])
        dz = float(end_xz[1]) - float(start_xz[1])
        length = math.hypot(dx, dz)
        if length < 0.1:
            return []
        for chunk_limit in (40.0, 20.0, 10.0):
            chunk = min(length - 1.0, chunk_limit)
            if chunk <= 1.0:
                continue
            end = (
                float(start_xz[0]) + dx / length * chunk,
                float(start_xz[1]) + dz / length * chunk,
            )
            path = request(end)
            if path:
                return path
        # A* 完全不可用：退化为直线分段，交给游戏自身的 StartMoveByPoint。
        info = describe_path(pm, bridge, scene)
        self._events.put((
            "notice",
            f"A* 无路径（{start_xz} → {end_xz}），网格信息：{info}，改用直线分段靠近",
        ))
        chunk = min(length, 12.0)
        return [
            (
                float(start_xz[0]) + dx / length * chunk,
                float(start_xz[1]) + dz / length * chunk,
            )
        ]

    def _navigate_and_wait(
        self,
        pm: Any,
        bridge: Any,
        snapshot: Any,
        target: tuple[float, float, float],
        *,
        stop_distance: float = 6.0,
        timeout: float = 90.0,
    ) -> float:
        """沿一条 A* 路径按顺序走完，返回剩余距离。

        关键点：**规划一次后只向前推进路点索引**。之前每个 tick 重新对目标
        规划一次，端点会随当前位置漂移，在障碍/拐角附近会交替选出两个相反
        方向的路点，表现成原地来回走（217.8,247.6 ↔ 225.8,255.6）。

        导航期间占用 ``common.nav_lock``，正式面板的挂机会暂停移动/攻击；
        若仍被外部拉回，连续 3 次后中止并报错。
        """
        from common.nav_lock import acquire, refresh, release
        from tools.live_movement import resolve_hero_move_binding
        from tools.live_pathing import resolve_move_manager
        from tools.mail_object_reader import _read_ptr

        scene = int(snapshot.scene_address)
        hero = _read_ptr(pm, scene + 104)
        target_xz = (float(target[0]), float(target[2]))
        deadline = time.monotonic() + timeout
        path: list[tuple[float, float]] = []
        index = 0
        issued_index = -1
        last_issue_at = time.monotonic()
        last_progress_at = time.monotonic()
        last_position: tuple[float, float] | None = None
        last_log = 0.0
        best = float("inf")
        pulled_back = 0
        blocked = 0
        exhausted = 0
        stall_counted = False
        detour: tuple[float, float] | None = None
        detour_until = 0.0
        acquire("npc_navigation", ttl=30.0)
        try:
            while time.monotonic() < deadline:
                refresh("npc_navigation", ttl=30.0)
                now = time.monotonic()
                binding = resolve_hero_move_binding(pm, bridge)
                position = tuple(float(value) for value in binding.position)
                current = (position[0], position[2])
                remaining = math.dist(current, target_xz)
                if remaining <= stop_distance:
                    return remaining
                if last_position is None:
                    last_position = current
                    last_progress_at = now
                elif math.dist(current, last_position) >= 0.4:
                    last_position = current
                    last_progress_at = now
                    stall_counted = False
                if remaining < best - 0.3:
                    best = remaining
                    exhausted = 0
                elif remaining > best + 3.0:
                    pulled_back += 1
                    best = remaining
                    if pulled_back >= 3:
                        raise RuntimeError(
                            "检测到角色被反复拉回（挂机或其他移动源仍在生效），已停止导航"
                        )
                stalled = now - last_progress_at >= 2.5
                if stalled and now - last_issue_at >= 1.0:
                    if not stall_counted:
                        blocked += 1
                        stall_counted = True
                        if blocked > 8:
                            raise RuntimeError(
                                f"自动寻路受阻：角色一直没有移动（剩余 {remaining:.1f} 米）"
                            )
                        # 前方被栅栏/建筑挡住：先沿垂直方向侧移一段绕开，
                        # 再重新规划到目标，避免一直顶着同一个点原地卡住。
                        dx = target_xz[0] - current[0]
                        dz = target_xz[1] - current[1]
                        length = math.hypot(dx, dz) or 1.0
                        side = 9.0 if blocked % 2 else -9.0
                        detour = (
                            current[0] - dz / length * side,
                            current[1] + dx / length * side,
                        )
                        detour_until = now + 8.0
                        exhausted = 0
                        self._events.put((
                            "notice",
                            f"前方受阻（剩余 {remaining:.1f} 米），沿侧面绕行…",
                        ))
                    path = []
                goal = target_xz
                if detour is not None:
                    if now >= detour_until or math.dist(current, detour) <= 2.5:
                        detour = None
                    else:
                        goal = detour
                if not path or index >= len(path):
                    if path:
                        exhausted += 1
                        if exhausted > 6:
                            raise RuntimeError(
                                f"自动寻路没有进展（剩余 {remaining:.1f} 米），目标可能不可达"
                            )
                    path = self._plan_walk_path(pm, bridge, scene, hero, current, goal)
                    index = 0
                    issued_index = -1
                    last_progress_at = now
                while index < len(path) and math.dist(path[index], current) <= 2.5:
                    index += 1
                if index >= len(path):
                    continue
                waypoint = path[index]
                if index != issued_index or stalled:
                    manager = resolve_move_manager(pm, bridge, scene)
                    bridge.hero_start_move_by_point(
                        manager_address=manager,
                        target=(waypoint[0], position[1], waypoint[1]),
                        timeout=8.0,
                    )
                    issued_index = index
                    last_issue_at = now
                    if now - last_log >= 2.0:
                        last_log = now
                        self._events.put((
                            "notice",
                            f"分段走路：路点 ({waypoint[0]:.1f}, {position[1]:.2f}, "
                            f"{waypoint[1]:.1f})，剩余 {remaining:.1f} 米",
                        ))
                time.sleep(0.3)
        finally:
            release("npc_navigation")
        raise RuntimeError(f"自动寻路未到达目标（最近 {best:.1f} 米）")

    def _task_action(self, mode: str) -> None:
        if mode != "probe" and self._dialog_npc is None:
            self._dialog_write("请先读取 NPC 列表并选中目标 NPC")
            return
        try:
            task_config_id = int(self.dialog_task_var.get() or 0)
            server_task_id = int(self.dialog_server_task_var.get() or 0)
            reward_item_id = int(self.dialog_reward_var.get() or 0)
        except ValueError:
            self._dialog_write("任务/奖励 ID 必须是整数")
            return
        if mode == "accept" and task_config_id <= 0:
            self._dialog_write("接取任务需要任务配置ID")
            return
        if mode == "submit" and server_task_id <= 0:
            self._dialog_write("提交任务需要服务端任务ID：请先在右侧「我的当前任务」里选中该任务")
            return
        if (
            mode == "accept"
            and self._can_get_tasks
            and task_config_id not in self._can_get_tasks
        ):
            self._dialog_write(
                f"提示：任务 {task_config_id} 不在服务端可接列表里"
                "（可能已完成或前置未满足），仍会尝试发送"
            )
        npc_config_id = int(self._dialog_npc["config_id"]) if self._dialog_npc else 0
        npc_static_position = None
        if self._dialog_npc and self._dialog_npc.get("position"):
            npc_static_position = tuple(float(value) for value in self._dialog_npc["position"])
        auto_approach = bool(self.dialog_auto_approach_var.get())
        return_after = bool(self.dialog_return_var.get())
        title = {"probe": "任务探测", "accept": "接取任务", "submit": "提交任务"}[mode]

        def action() -> dict[str, Any]:
            from tools.live_movement import read_player_binding

            pm, bridge = self._require()
            npc_unit_id = 0
            navigated = False
            origin: tuple[float, float, float] | None = None
            if mode != "probe":
                if not self._npc_unit_cache:
                    self._npc_unit_cache = self._load_unit_cache()
                snapshot = self._load_scene_snapshot(pm, bridge)
                npc_unit_id, npc_position = self._find_live_npc_unit(snapshot, npc_config_id)
                player = read_player_binding(
                    pm, self._state.task_layout, scene_address=snapshot.scene_address
                )
                distance = (
                    math.dist(
                        (npc_position[0], npc_position[2]),
                        (player.position[0], player.position[2]),
                    )
                    if npc_position
                    else None
                )
                need_approach = npc_unit_id == 0 or (distance is not None and distance > 8)
                if not need_approach:
                    self._remember_unit_id(npc_config_id, npc_unit_id)
                elif auto_approach and npc_static_position is not None:
                    origin = tuple(float(value) for value in player.position)
                    static_distance = math.dist(
                        (npc_static_position[0], npc_static_position[2]),
                        (player.position[0], player.position[2]),
                    )
                    timeout = max(20.0, min(120.0, static_distance / 2.0 + 15.0))
                    if distance is None:
                        self._events.put((
                            "notice",
                            f"NPC 未加载；按固定点位计算距离 {static_distance:.1f} 米，"
                            "开始自动寻路靠近…",
                        ))
                    else:
                        self._events.put((
                            "notice",
                            f"目标距离 {distance:.1f} 米（固定点位 {static_distance:.1f} 米），"
                            "开始自动寻路靠近…",
                        ))
                    remaining = self._navigate_and_wait(
                        pm, bridge, snapshot, npc_static_position, timeout=timeout
                    )
                    self._events.put((
                        "notice", f"已到达 NPC 附近（剩余 {remaining:.1f} 米），重新解析 unit_id",
                    ))
                    snapshot = self._load_scene_snapshot(pm, bridge)
                    npc_unit_id, _ = self._find_live_npc_unit(snapshot, npc_config_id)
                    navigated = True
                    if not npc_unit_id:
                        raise RuntimeError("靠近后仍未解析到 NPC unit_id")
                    self._remember_unit_id(npc_config_id, npc_unit_id)
                else:
                    cached = self._npc_unit_cache.get(f"{self._dialog_map_id}:{int(npc_config_id)}")
                    if cached:
                        npc_unit_id = int(cached)
                        self._events.put((
                            "notice",
                            f"使用缓存 unit_id={npc_unit_id}（距离未靠近，服务器可能拒绝）",
                        ))
                    elif not npc_unit_id:
                        raise RuntimeError(
                            f"NPC 未加载（配置 {npc_config_id}），请先靠近一次或勾选自动寻路靠近"
                        )
            raw = bridge.task_action(
                scene_address=int(self._state.scene_address or 0),
                npc_unit_id=npc_unit_id,
                mode=mode,
                task_config_id=task_config_id,
                server_task_id=server_task_id,
                reward_item_id=reward_item_id,
            )
            result = json.loads(raw) if raw.startswith("{") else {"raw": raw}
            if navigated and return_after and origin is not None:
                try:
                    snapshot = self._load_scene_snapshot(pm, bridge)
                    self._navigate_and_wait(pm, bridge, snapshot, origin, stop_distance=3.0)
                    self._events.put(("notice", "已自动返回原位置"))
                except Exception as exc:  # noqa: BLE001
                    self._events.put(("notice", f"自动返回失败：{exc}"))
            return result

        self._run(title, frozenset({"task"}), action)

    def _navigate_to_npc(self) -> None:
        """只做导航测试，不发送任务请求。"""
        if self._dialog_npc is None or not self._dialog_npc.get("position"):
            self._dialog_write("请先选中一个带坐标的 NPC")
            return
        target = tuple(float(value) for value in self._dialog_npc["position"])

        def action() -> dict[str, Any]:
            from tools.live_movement import read_player_binding

            pm, bridge = self._require()
            snapshot = self._load_scene_snapshot(pm, bridge)
            player = read_player_binding(
                pm, self._state.task_layout, scene_address=snapshot.scene_address
            )
            distance = math.dist(
                (target[0], target[2]), (player.position[0], player.position[2])
            )
            timeout = max(20.0, min(120.0, distance / 2.0 + 15.0))
            remaining = self._navigate_and_wait(pm, bridge, snapshot, target, timeout=timeout)
            return {"distance": round(distance, 1), "remaining": round(remaining, 1)}

        self._run("导航到NPC", frozenset({"task"}), action)

    def toggle_auto_tasks(self) -> None:
        """开启/停止自动主线：交完成的任务 → 接下一个任务 → 继续。"""
        if self._auto_task_thread is not None and self._auto_task_thread.is_alive():
            if self._auto_task_stop is not None:
                self._auto_task_stop.set()
            if self._auto_task_button is not None:
                self._auto_task_button.configure(text="停止中…")
            self._dialog_write("自动任务：正在停止…")
            return
        if not self.dialog_auto_loop_var.get():
            self._dialog_write("请先勾选「自动主线」再点开启自动任务")
            return
        pm, bridge = self._state.pm, self._state.bridge
        if pm is None or bridge is None or self._dialog_map_id <= 0:
            self._dialog_write("自动任务：请先连接游戏并读取当前地图 NPC")
            return
        stop = threading.Event()
        self._auto_task_stop = stop
        thread = threading.Thread(
            target=self._auto_task_loop, args=(pm, bridge, stop), name="xyjz-auto-task", daemon=True
        )
        self._auto_task_thread = thread
        thread.start()
        if self._auto_task_button is not None:
            self._auto_task_button.configure(text="停止自动任务")
        self._dialog_write("自动任务：已开启（提交已完成任务 → 接下一个可接任务）")

    @staticmethod
    def _task_npc_id(by_id: dict[int, dict[str, Any]], config_id: int) -> int:
        task = by_id.get(int(config_id)) or {}
        return int(task.get("npc_id") or 0)

    def _live_map_id(self) -> int:
        """实时读取当前地图 ID（5 秒缓存），换图后自动跟随，避免用旧图点位。

        自动任务/导航都在后台线程调用；正式面板的地图初始化与本逻辑无关，
        这里只是自己读一次 ``MapComponent``。
        """
        now = time.monotonic()
        if self._live_map_cache and now - self._live_map_cache_at < 5.0:
            return self._live_map_cache
        pm = self._state.pm
        bridge = self._state.bridge
        if pm is None or bridge is None:
            return self._live_map_cache
        try:
            from tools.map_init_capture import read_current_map_context

            current = read_current_map_context(
                pm,
                bridge.task_reflect(),
                scene_address=self._state.scene_address,
            ) or {}
        except Exception:  # noqa: BLE001
            return self._live_map_cache
        map_id = int(current.get("map_id") or 0)
        if not map_id:
            return self._live_map_cache
        if self._live_map_cache and map_id != self._live_map_cache:
            self._events.put(("notice", f"自动任务：地图切换到 {map_id}，按新地图点位重新规划"))
            self._monster_point_visited.clear()
        self._live_map_cache = map_id
        self._live_map_cache_at = now
        self._dialog_map_id = map_id
        return map_id

    def _npc_point_on_current_map(self, npc_config_id: int) -> dict[str, Any] | None:
        map_id = self._live_map_id() or int(self._dialog_map_id or 0)
        for point in self._dialog_npc_points:
            if (
                int(point.get("map_id") or 0) == int(map_id)
                and int(point.get("config_id") or 0) == int(npc_config_id)
            ):
                return point
        return None

    def _ensure_npc_nearby(
        self, pm: Any, bridge: Any, snapshot: Any, config_id: int, point: dict[str, Any]
    ) -> int:
        """保证 NPC 已加载且足够近（服务器要求 ≤6 米才允许交互/提交）。"""
        from tools.live_movement import resolve_hero_move_binding

        unit_id, npc_position = self._find_live_npc_unit(snapshot, config_id)
        if unit_id and npc_position:
            player = resolve_hero_move_binding(pm, bridge)
            distance = math.dist(
                (npc_position[0], npc_position[2]),
                (player.position[0], player.position[2]),
            )
            if distance <= 6.0:
                return unit_id
        target = tuple(float(value) for value in point.get("position") or ())
        if len(target) != 3:
            return 0
        self._events.put(("notice", f"自动任务：走向 NPC（配置 {config_id}）"))
        self._navigate_and_wait(pm, bridge, snapshot, target, stop_distance=2.0)
        for _ in range(3):
            refreshed = self._load_scene_snapshot(pm, bridge)
            unit_id, npc_position = self._find_live_npc_unit(refreshed, config_id)
            if not unit_id or not npc_position:
                return 0
            player = resolve_hero_move_binding(pm, bridge)
            distance = math.dist(
                (npc_position[0], npc_position[2]),
                (player.position[0], player.position[2]),
            )
            if distance <= 5.0:
                return unit_id
            self._navigate_and_wait(
                pm,
                bridge,
                refreshed,
                npc_position,
                stop_distance=4.0,
                timeout=max(20.0, distance / 2.0 + 10.0),
            )
        refreshed = self._load_scene_snapshot(pm, bridge)
        unit_id, npc_position = self._find_live_npc_unit(refreshed, config_id)
        if not unit_id or not npc_position:
            return 0
        player = resolve_hero_move_binding(pm, bridge)
        distance = math.dist(
            (npc_position[0], npc_position[2]),
            (player.position[0], player.position[2]),
        )
        if distance > 6.0:
            self._events.put((
                "notice",
                f"自动任务：NPC（配置 {config_id}）仍有 {distance:.1f} 米，距离过远暂不交互",
            ))
            return 0
        return unit_id

    def _dump_task_snapshot(
        self, pm: Any, scene: int, by_id: dict[int, dict[str, Any]], can_get: set[int]
    ) -> None:
        """自动保存任务对象结构快照（含 GuideTarget/TaskTargetDic 对象）。"""
        try:
            from tools.task_live_reader import read_player_tasks

            rows = read_player_tasks(pm, scene, by_id, diagnose=True)
            payload = {
                "scene": scene,
                "map_id": self._live_map_id(),
                "can_get": sorted(can_get),
                "tasks": rows,
            }
            stamp = time.strftime("%Y%m%d_%H%M%S")
            path = local_root(ROOT) / "runtime" / "reports" / f"task_auto_dump_{stamp}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            self._events.put(("notice", f"自动任务：已保存任务结构快照 {path.name}"))
        except Exception as exc:  # noqa: BLE001
            self._events.put(("notice", f"自动任务：快照保存失败（{exc}）"))

    def _auto_task_loop(self, pm: Any, bridge: Any, stop: threading.Event) -> None:
        from tools.npc_dialog_config import load_npc_tasks
        from tools.task_live_reader import read_player_tasks, read_task_can_get

        try:
            catalog = load_npc_tasks()
            by_id = catalog["by_id"]
            if not self._unit_types:
                self._unit_types = dict(catalog.get("unit_types") or {})
        except Exception as exc:  # noqa: BLE001
            self._events.put(("notice", f"自动任务：任务配置读取失败（{exc}）"))
            self._events.put(("auto_done", None))
            return
        attempted: set[tuple[int, str]] = set()
        skipped_logged: set[tuple[Any, Any]] = set()
        # 打怪任务是否已经打够（不能信 TaskFinishState，用它实测会误判）。
        kill_done: dict[int, bool] = {}
        tasks_logged = False
        task_dumped = False
        # 不在整个自动任务循环期间占锁：只有真正走路时（_navigate_and_wait）
        # 才占 npc_navigation，避免挂机被长期误暂停。
        while not stop.is_set() and self._state.pm is pm:
            try:
                snapshot = self._load_scene_snapshot(pm, bridge)
                scene = int(snapshot.scene_address)
                tasks = read_player_tasks(pm, scene, by_id)
                can_get = set(read_task_can_get(pm, scene))
                if not task_dumped and tasks:
                    # 自动任务第一次看到任务时保存结构快照（不用人工点诊断）。
                    task_dumped = True
                    self._dump_task_snapshot(pm, scene, by_id, can_get)
                self._events.put((
                    "done",
                    ("我的任务", {"rows": tasks, "can_get": sorted(can_get)}),
                ))
                if not tasks_logged:
                    tasks_logged = True
                    self._events.put((
                        "notice",
                        f"自动任务：已接任务 {len(tasks)} 个，服务端可接 {len(can_get)} 个",
                    ))
                if not tasks and (0, "empty") not in skipped_logged:
                    skipped_logged.add((0, "empty"))
                    self._events.put((
                        "notice",
                        "自动任务：没有读到已接任务（TaskDataComponent 为空或场景未定位）",
                    ))
                handled = False
                for task in tasks:
                    config_id = int(task.get("config_id") or 0)
                    meta = by_id.get(config_id, {})
                    target_ids = [int(value) for value in (meta.get("target_ids") or [])]
                    last_target = target_ids[-1] if target_ids else int(meta.get("npc_id") or 0)
                    if not last_target:
                        continue
                    target_key = (config_id, "target")
                    kill_targets = self._task_kill_targets(config_id)
                    if kill_targets and task.get("finished"):
                        kill_done[config_id] = True
                        mark = f"state-done:{config_id}"
                        if mark not in skipped_logged:
                            skipped_logged.add(mark)
                            self._events.put((
                                "notice",
                                f"自动任务：{config_id} 任务状态=已完成，去交任务",
                            ))
                    if kill_targets and not kill_done.get(config_id):
                        # 打怪任务先无条件走到任务怪附近：TaskFinishState 不可靠，
                        # 不能用它决定“先去打”还是“先去交”。
                        if target_key in attempted:
                            continue
                        walked = self._walk_to_monster(pm, bridge, snapshot, kill_targets[0])
                        if walked.get("found"):
                            attempted.add(target_key)
                            self._events.put((
                                "notice",
                                f"自动任务：{task.get('name') or config_id} 击杀目标 "
                                f"{walked['name']} → 已到附近（剩余 {walked['remaining']} 米）",
                            ))
                            if self.dialog_auto_attack_var.get():
                                required = int(kill_targets[0].get("count") or 0)
                                outcome = self._attack_task_monsters(
                                    pm,
                                    bridge,
                                    stop,
                                    config_id,
                                    kill_targets[0]["config_id"],
                                    required=required,
                                )
                                kills = int(outcome.get("kills") or 0)
                                reason = str(outcome.get("reason") or "")
                                if reason in {"finished", "killed"}:
                                    kill_done[config_id] = True
                                    detail = (
                                        "任务状态=已完成"
                                        if reason == "finished"
                                        else f"已击杀 {kills}/{required}"
                                    )
                                    self._events.put((
                                        "notice",
                                        f"自动攻击：{walked['name']} {detail}，去交任务",
                                    ))
                                elif reason == "gone":
                                    kill_done[config_id] = True
                                    self._events.put((
                                        "notice",
                                        f"自动任务：{config_id} 已不在任务栏，跳过",
                                    ))
                                else:
                                    self._events.put((
                                        "notice",
                                        f"自动攻击：{walked['name']} 本轮击杀 "
                                        f"{kills}/{required or '?'}"
                                        f"（{reason}），继续找怪…",
                                    ))
                                    # 允许下一轮重新找怪/换刷怪点继续打。
                                    attempted.discard(target_key)
                            else:
                                self._events.put(("notice", "请在游戏内击杀（未勾选自动攻击）"))
                        else:
                            self._events.put((
                                "notice",
                                f"自动任务：{walked['name']} 的刷怪点 "
                                f"{walked.get('point_id')} 没有活的怪，继续换下一个点…",
                            ))
                        handled = True
                        break
                    if not kill_targets and not task.get("finished"):
                        if target_key in attempted:
                            continue
                        point = self._npc_point_on_current_map(last_target)
                        if point is None:
                            if ("skip", config_id) not in skipped_logged:
                                skipped_logged.add(("skip", config_id))
                                self._events.put((
                                    "notice",
                                    f"自动任务：{config_id} 目标 "
                                    f"{self._unit_names.get(last_target, last_target)}"
                                    " 不在本地点位表里，跳过",
                                ))
                            handled = True
                            continue
                        unit_id = self._ensure_npc_nearby(
                            pm, bridge, snapshot, last_target, point
                        )
                        if not unit_id:
                            handled = True
                            break
                        attempted.add(target_key)
                        self._events.put((
                            "notice",
                            f"自动任务：{task.get('name') or config_id} 已到 "
                            f"{self._unit_names.get(last_target, last_target)} 身边，"
                            "尝试对话/提交",
                        ))
                        bridge.task_action(
                            scene_address=scene,
                            npc_unit_id=unit_id,
                            mode="submit",
                            task_config_id=config_id,
                            server_task_id=int(task.get("server_task_id") or 0),
                            reward_item_id=0,
                        )
                        handled = True
                        break
                    point = self._npc_point_on_current_map(last_target)
                    submit_npc = last_target
                    if point is None:
                        # 打怪任务的最后一步是怪物，交任务要回到 NPC（通常是发布人）。
                        submit_npc = self._task_submit_npc(config_id)
                        point = self._npc_point_on_current_map(submit_npc)
                    if point is None:
                        handled = True
                        continue
                    target_name = self._unit_names.get(submit_npc, submit_npc)
                    key = (config_id, "submit")
                    if key in attempted:
                        mark = f"submit-fail:{config_id}"
                        if mark not in skipped_logged:
                            skipped_logged.add(mark)
                            self._events.put((
                                "notice",
                                f"自动任务：{config_id} 提交未生效"
                                "（可能目标未完成/交任务NPC不对），跳过",
                            ))
                        handled = True
                        break
                    unit_id = self._ensure_npc_nearby(pm, bridge, snapshot, submit_npc, point)
                    if not unit_id:
                        continue
                    attempted.add(key)
                    self._events.put((
                        "notice",
                        f"自动任务：提交 {config_id} {task.get('name') or ''}（{target_name}）",
                    ))
                    bridge.task_action(
                        scene_address=scene,
                        npc_unit_id=unit_id,
                        mode="submit",
                        task_config_id=config_id,
                        server_task_id=int(task.get("server_task_id") or 0),
                        reward_item_id=0,
                    )
                    handled = True
                    break
                if handled:
                    stop.wait(2.0)
                    continue
                candidates: list[tuple[int, dict[str, Any]]] = []
                for config_id in can_get:
                    npc_id = self._task_npc_id(by_id, config_id)
                    point = self._npc_point_on_current_map(npc_id)
                    if point is not None:
                        candidates.append((config_id, point))
                candidates.sort(key=lambda item: item[0])
                accepted = False
                for config_id, point in candidates:
                    if (config_id, "accept") in attempted:
                        continue
                    npc_id = int(point.get("config_id") or 0)
                    unit_id = self._ensure_npc_nearby(pm, bridge, snapshot, npc_id, point)
                    if not unit_id:
                        continue
                    attempted.add((config_id, "accept"))
                    self._events.put(("notice", f"自动任务：接取 {config_id}"))
                    bridge.task_action(
                        scene_address=scene,
                        npc_unit_id=unit_id,
                        mode="accept",
                        task_config_id=config_id,
                        server_task_id=0,
                        reward_item_id=0,
                    )
                    accepted = True
                    break
                if accepted:
                    stop.wait(2.0)
                    continue
                stop.wait(3.0)
            except Exception as exc:  # noqa: BLE001
                message = str(exc)
                # 同一错误（例如场景缓存恢复中的限速提示）只提示一次，避免刷屏。
                if message not in skipped_logged:
                    skipped_logged.add(message)
                    self._events.put(("notice", f"自动任务：{message}"))
                stop.wait(3.0)
        self._events.put(("auto_done", None))

    @staticmethod
    def _format_task_probe(result: dict[str, Any]) -> str:
        if not result.get("found"):
            return "探测失败：没有找到 Sining.TaskMessage"
        parts = []
        for method in result.get("methods") or []:
            params = ", ".join(
                f"{param.get('name')}:{str(param.get('type') or '').split('.')[-1]}"
                for param in method.get("params") or []
            )
            parts.append(f"{method.get('name')}({params})")
        return "探测成功，可调用：" + "；".join(parts)

    @staticmethod
    def _format_task_action(mode: str, result: dict[str, Any]) -> str:
        if "dispatched" in result:
            if result.get("dispatched"):
                action = "接取" if mode == "accept" else "提交"
                return (
                    f"已发送{action}请求（NPC unit_id={result.get('npc_unit_id')}，"
                    f"任务配置={result.get('task_config_id')}，"
                    f"服务端任务={result.get('server_task_id')}）；"
                    "等待服务器回包，请观察游戏内提示/任务栏"
                )
            return f"发送失败：{result.get('exception') or '未知异常'}"
        if "raw" in result:
            return str(result["raw"])
        return json.dumps(result, ensure_ascii=False)

    def _refresh_my_tasks(self) -> None:
        """读取玩家当前已接任务（Scene.TaskDataComponent）。"""

        def action() -> dict[str, Any]:
            from tools.npc_dialog_config import load_npc_tasks
            from tools.task_live_reader import read_player_tasks, read_task_can_get

            pm, bridge = self._require()
            snapshot = self._load_scene_snapshot(pm, bridge)
            catalog = load_npc_tasks()["by_id"]
            rows = read_player_tasks(
                pm, snapshot.scene_address, catalog, diagnose=True
            )
            can_get = read_task_can_get(pm, snapshot.scene_address)
            if rows:
                # 每次刷新都自动存一份含 GuideTarget/TaskTargetProgress 的快照，
                # 不再需要人工点「任务字段诊断」，也不会被空列表覆盖。
                payload = {
                    "scene": int(snapshot.scene_address),
                    "map_id": self._live_map_id(),
                    "can_get": sorted(can_get),
                    "tasks": rows,
                }
                stamp = time.strftime("%Y%m%d_%H%M%S")
                path = local_root(ROOT) / "runtime" / "reports" / f"task_auto_dump_{stamp}.json"
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(
                        json.dumps(payload, ensure_ascii=False, indent=1),
                        encoding="utf-8",
                    )
                    self._events.put((
                        "notice",
                        f"我的任务：已保存任务结构快照 {path.name}",
                    ))
                except OSError:
                    pass
            return {"rows": rows, "can_get": can_get, "scene_address": snapshot.scene_address}

        self._run("我的任务", frozenset({"scan"}), action)

    def _show_my_tasks(self, result: dict[str, Any]) -> None:
        tree = self._dialog_task_tree
        if tree is None or not tree.winfo_exists():
            return
        rows = list(result.get("rows") or [])
        self._dialog_tasks_rows = rows
        self._can_get_tasks = {int(value) for value in result.get("can_get") or []}
        tree.delete(*tree.get_children())
        for index, row in enumerate(rows):
            tree.insert(
                "",
                "end",
                iid=str(index),
                values=(
                    row.get("name") or "(未知任务)",
                    self._task_by_id.get(int(row.get("config_id") or 0), {}).get("objective") or "",
                    row.get("config_id"),
                    row.get("server_task_id"),
                    "已完成" if row.get("finished") else "进行中",
                ),
            )
        self._dialog_write(
            f"我的当前任务：{len(rows)} 个；服务端可接任务：{len(self._can_get_tasks)} 个"
        )
        if self._dialog_npc is not None:
            self._fill_npc_tasks()

    def _dump_task_fields(self) -> None:
        """反射 TaskBaseInfo 字段并转储每条任务的原始字段值（定位真实状态/进度）。

        结果写到 ``runtime/reports/task_base_info_fields.json``，同时把字段表
        打到对话日志里。任务进行中与完成时各点一次，就能对比出哪个字段是
        真正的完成状态/击杀进度。
        """

        def action() -> dict[str, Any]:
            from tools.mail_object_reader import _read
            from tools.task_live_reader import (
                dump_guide_target,
                dump_task_targets,
                read_player_tasks,
            )

            pm, bridge = self._require()
            snapshot = self._load_scene_snapshot(pm, bridge)
            scene = int(snapshot.scene_address)
            reflection = json.loads(bridge.reflect_class("Sining.TaskBaseInfo"))
            tasks: list[dict[str, Any]] = []
            for row in read_player_tasks(pm, scene, self._task_by_id):
                address = int(row.get("address") or 0)
                raw = _read(pm, address + 64, 136) or b""
                values = [
                    [64 + offset, int.from_bytes(raw[offset:offset + 4], "little", signed=True)]
                    for offset in range(0, len(raw) - 3, 4)
                ]
                tasks.append(
                    {
                        "config_id": row.get("config_id"),
                        "server_task_id": row.get("server_task_id"),
                        "group_key": row.get("group_key"),
                        "targets": row.get("targets"),
                        "target_dic": dump_task_targets(pm, address),
                        "guide": dump_guide_target(pm, address),
                        "hex_plus64": raw.hex(),
                        "int32": values,
                    }
                )
            payload = {
                "class": "Sining.TaskBaseInfo",
                "fields": reflection.get("fields") or [],
                "tasks": tasks,
            }
            path = local_root(ROOT) / "runtime" / "reports" / "task_base_info_fields.json"
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                text = json.dumps(payload, ensure_ascii=False, indent=1)
                path.write_text(text, encoding="utf-8")
                # 另存一份带时间戳的，避免后一次（任务栏为空）覆盖前一次数据。
                stamp = time.strftime("%Y%m%d_%H%M%S")
                (path.parent / f"task_base_info_fields_{stamp}.json").write_text(
                    text, encoding="utf-8"
                )
            except OSError:
                pass
            return payload

        self._run("任务字段诊断", frozenset({"task"}), action)

    def _refresh_resource_points(self) -> None:
        """读取当前场景已加载的采集物（动态刷新的矿点/资源）。

        复用共享扫描内核；只筛 ``kind == 采集物`` 的单位，按与玩家距离排序。
        """

        def action() -> dict[str, Any]:
            from tools.live_movement import read_player_binding

            pm, bridge = self._require()
            snapshot = self._load_scene_snapshot(pm, bridge)
            player = read_player_binding(pm, self._state.task_layout, scene_address=snapshot.scene_address)
            player_position = tuple(float(value) for value in player.position)
            rows: list[dict[str, Any]] = []
            kinds: dict[str, int] = {}
            for row in snapshot.entities:
                fields = json.loads(str(row["fields"]))
                kind = str(fields.get("kind") or "未知")
                kinds[kind] = kinds.get(kind, 0) + 1
                if kind != "采集物":
                    continue
                position = tuple(float(value) for value in fields.get("position") or ())
                if len(position) != 3:
                    continue
                distance = math.dist(position, player_position)
                rows.append(
                    {
                        "name": fields.get("unit_name") or fields.get("config_name") or "(未命名)",
                        "config_id": int(fields.get("config_id") or 0),
                        "unit_id": int(fields.get("unit_id") or 0),
                        "position": position,
                        "dist": round(distance, 2),
                    }
                )
            rows.sort(key=lambda item: item["dist"])
            return {
                "rows": rows,
                "scene_address": snapshot.scene_address,
                "unit_count": len(snapshot.entities),
                "kinds": kinds,
            }

        self._run("当前地图资源", frozenset({"scan"}), action)

    def _show_resource_points(self, result: dict[str, Any]) -> None:
        tree = self._resource_tree
        if tree is None or not tree.winfo_exists():
            return
        rows = list(result.get("rows") or [])
        self._resource_rows = rows
        tree.delete(*tree.get_children())
        for index, row in enumerate(rows):
            tree.insert(
                "",
                "end",
                iid=str(index),
                values=(
                    "采集物",
                    row["name"],
                    row["config_id"],
                    self._display_value(tuple(row["position"])),
                    row["dist"],
                    row["unit_id"],
                ),
            )
        unit_count = int(result.get("unit_count") or 0)
        kinds = result.get("kinds") or {}
        if rows:
            self._resource_summary_var.set(f"当前场景采集物 {len(rows)} 个（按距离排序）")
            self._log(f"当前地图资源：已加载采集物 {len(rows)} 个")
        else:
            detail = "，".join(f"{name} {count}" for name, count in sorted(kinds.items()))
            self._resource_summary_var.set(f"当前场景已加载 {unit_count} 个单位，没有采集物")
            self._log(
                f"当前地图资源：已加载 {unit_count} 个单位（{detail or '无'}），没有采集物。"
                "矿点只有靠近时才会被客户端加载，请跑到矿点附近再点刷新"
            )

    def _resource_double_click(self, _event: Any = None) -> None:
        tree = self._resource_tree
        if tree is None or not tree.winfo_exists():
            return
        selection = tree.selection()
        if not selection:
            return
        index = int(selection[0])
        if not 0 <= index < len(self._resource_rows):
            return
        point = self._resource_rows[index]
        target = tuple(float(value) for value in point["position"])
        self.x_var.set(str(target[0]))
        self.y_var.set(str(target[1]))
        self.z_var.set(str(target[2]))
        self._log(f"资源点：{point['name']}（配置 {point['config_id']}）坐标={self._display_value(target)}")
        self._teleport("瞬移到资源点", target)

    def _on_entity_double_click(self, _event: Any = None) -> None:
        if self.entity_tree.selection():
            self.fly_selected()

    def apply_speed(self) -> None:
        try:
            target = float(self.speed_var.get())
        except ValueError:
            self._log("速度必须是数字")
            return
        if not math.isfinite(target) or not 0 < target <= 1_000:
            self._log("速度必须在 0 到 1000 之间")
            return
        self._stop_speed_hold()

        def action() -> dict[str, Any]:
            from tools.live_movement import set_hero_move_speed
            from tools.wsp_adapter import set_wsp_move_speed

            pm, bridge = self._require()
            reflected_error: Exception | None = None
            try:
                return set_hero_move_speed(pm, bridge, target)
            except Exception as exc:  # 反射路径优先；失败再回退旧的 WSP 链
                reflected_error = exc
            try:
                return set_wsp_move_speed(pm, self._state.game_assembly_base, target)
            except Exception as exc:
                raise RuntimeError(
                    f"加速失败：反射路径不可用（{reflected_error}）；"
                    f"WSP 链也不可用（{exc}）。请先「实时扫描」后再试，或重启游戏重连。"
                ) from exc

        self._run("应用加速", frozenset({"speed"}), action)

    def reset_speed(self) -> None:
        self._stop_speed_hold()

        def action() -> dict[str, Any]:
            from tools.live_movement import set_hero_move_speed
            from tools.wsp_adapter import reset_wsp_move_speed

            pm, bridge = self._require()
            target = self._restore_target()
            if target is None:
                raise RuntimeError("本会话未学到任何原生移速基线；请断开后重新连接")
            try:
                return set_hero_move_speed(pm, bridge, target)
            except Exception:
                return reset_wsp_move_speed(
                    pm,
                    self._state.game_assembly_base,
                    target,
                )

        self._run("重置默认移速", frozenset({"speed"}), action)

    def _camera_runtime_reflection(self, bridge: Any) -> str:
        if self._state.camera_reflection is None:
            self._state.camera_reflection = bridge.flight_reflect()
        return self._state.camera_reflection

    def read_camera_view(self) -> None:
        def action() -> dict[str, Any]:
            from tools.live_camera import read_camera_view

            pm, bridge = self._require()
            return read_camera_view(pm, self._camera_runtime_reflection(bridge))

        self._run("读取视距高度", frozenset({"camera"}), action)

    def apply_camera_view(self) -> None:
        try:
            distance = float(self.camera_distance_var.get())
            height = float(self.camera_height_var.get())
        except ValueError:
            self._log("视距和高度必须是数字")
            return

        def action() -> dict[str, Any]:
            from tools.live_camera import read_camera_view, set_camera_view

            pm, bridge = self._require()
            reflection = self._camera_runtime_reflection(bridge)
            before = read_camera_view(pm, reflection)
            result = set_camera_view(pm, reflection, distance, height)
            result["default"] = {"distance": before["distance"], "height": before["height"]}
            return result

        self._run("应用镜头", frozenset({"camera"}), action)

    def reset_camera_view(self) -> None:
        if self._state.default_camera_view is None:
            self._log("请先读取视距高度以保存游戏原始值")
            return
        distance, height = self._state.default_camera_view

        def action() -> dict[str, Any]:
            from tools.live_camera import set_camera_view

            pm, bridge = self._require()
            return set_camera_view(pm, self._camera_runtime_reflection(bridge), distance, height)

        self._run("重置镜头", frozenset({"camera"}), action)

    def fly_selected(self) -> None:
        selected = self.entity_tree.selection()
        if not selected:
            self._log("请先在实时扫描结果中选择 NPC 或怪物")
            return
        row = self._rows[int(selected[0])]
        fields = json.loads(str(row["fields"]))
        target = tuple(float(value) for value in fields["position"])
        self._teleport("瞬移到选中实体", target)

    def teleport_coordinates(self) -> None:
        """调用游戏的 Sining.Unit.SetPosition(Vector3) 瞬移。"""
        try:
            target = (float(self.x_var.get()), float(self.y_var.get()), float(self.z_var.get()))
        except ValueError:
            self._log("坐标必须是数字")
            return
        if not all((math.isfinite(v) and abs(v) <= 100_000) for v in target):
            self._log("坐标数值超出合理范围 (请检查是否输入了过大数值)")
            return
        self._teleport("瞬移到坐标", target)

    def fill_current_coordinates(self) -> None:
        """把角色当前渲染坐标填回 X/Y/Z，便于手动改 Y 后重新瞬移验证高程。"""
        def action() -> dict[str, Any]:
            from tools.live_movement import resolve_hero_move_binding

            pm, bridge = self._require()
            binding = resolve_hero_move_binding(pm, bridge)
            return {"position": [round(float(value), 4) for value in binding.position]}

        self._run("读取当前坐标", frozenset({"position"}), action)

    def create_obstacle(self) -> None:
        """在 X/Y/Z 处生成带碰撞的圆柱障碍物（Y 为脚下地面高度）。"""
        try:
            x = float(self.x_var.get())
            y = float(self.y_var.get())
            z = float(self.z_var.get())
            radius = float(self.obstacle_radius_var.get())
            height = float(self.obstacle_height_var.get())
        except ValueError:
            self._log("障碍物坐标/半径/高度必须是数字")
            return
        self._log(
            f"生成障碍：位置 X={x:.3f} Y={y:.3f} Z={z:.3f}"
            f" 半径={radius:.2f} 高度={height:.2f}"
        )
        if abs(y) < 0.001:
            self._log("提示：Y=0 可能埋在地下；建议先点「当前（回到正常坐标）」再生成")

        def action() -> dict[str, Any]:
            from tools.live_movement import resolve_hero_move_binding

            pm, bridge = self._require()
            binding = resolve_hero_move_binding(pm, bridge)
            return {
                "response": bridge.set_obstacles(
                    [(x, y, z, radius, height)],
                    hero_transform=binding.transform,
                ),
                "hero_position": [round(float(value), 4) for value in binding.position],
            }

        self._run("生成障碍物", frozenset({"obstacles"}), action)

    def clear_obstacles(self) -> None:
        """清除本进程创建的测试障碍物。"""
        def action() -> dict[str, Any]:
            pm, bridge = self._require()
            del pm
            return {"response": bridge.clear_obstacles()}

        self._run("清除障碍物", frozenset({"obstacles"}), action)

    def _movement_layout(self, bridge: Any) -> Any:
        """Return the cached task layout, reflecting it on first use only.

        Teleport/drift reuse the layout captured by a previous scan instead of
        re-running the expensive IL2CPP reflection on every invocation.

        @author by zb
        """
        layout = self._state.task_layout
        if layout is not None:
            return layout
        from tools.task_live_reader import layout_from_reflection
        layout = layout_from_reflection(bridge.task_reflect())
        self._state.task_layout = layout
        return layout

    def _teleport(self, title: str, target: tuple[float, float, float]) -> None:
        """调用经过运行时验证的游戏 SetPosition 路径。"""
        def action() -> dict[str, Any]:
            from tools.live_movement import teleport_to_coordinates
            pm, bridge = self._require()
            layout = self._movement_layout(bridge)
            return teleport_to_coordinates(
                pm, bridge, layout, target, scene_address=self._state.scene_address
            )
        self._run(title, frozenset({"position"}), action)

    def restore_position(self) -> None:
        """复原：每点一次回退到最近一次瞬移/向前移动的起点。

        每次成功的瞬移/向前移动都会把操作前的起点压入回退栈；点一次"复原"
        弹出最近一格并瞬移过去，记录同时被清除（回一次清理一次）。栈有上限，
        不会无限增长；"复原"本身不再压入新记录。

        @author by zb
        """
        if not self._restore_points:
            self._log("还没有可复原的起点；请先执行一次瞬移或向前移动")
            return
        target = self._restore_points.pop()
        self._log(f"复原到：{self._display_value(target)}（剩余可回退 {len(self._restore_points)} 步）")
        self._teleport("复原", target)

    def drift_forward(self) -> None:
        try:
            value = float(self.drift_var.get())
        except ValueError:
            self._log("向前距离必须是数字")
            return
        if not math.isfinite(value) or not 0 < value <= 1_000:
            self._log("向前距离必须在 0 到 1000 之间")
            return

        def action() -> dict[str, Any]:
            from tools.live_movement import drift_forward

            pm, bridge = self._require()
            layout = self._movement_layout(bridge)
            return drift_forward(pm, bridge, layout, value, scene_address=self._state.scene_address)

        self._run("向前移动", frozenset({"position"}), action)

    def _parse_world_input(self) -> tuple[int, tuple[float, float, float]]:
        """解析面板上的 世界坐标 + 地图ID 输入。"""
        try:
            map_id = int(float(self.world_map_var.get()))
        except (TypeError, ValueError):
            raise ValueError("地图ID必须是整数")
        try:
            world = (float(self.world_x_var.get()), float(self.world_y_var.get()), float(self.world_z_var.get()))
        except (TypeError, ValueError):
            raise ValueError("世界坐标 X/Y/Z 必须是数字")
        if not all(math.isfinite(v) and abs(v) <= 10_000_000 for v in world):
            raise ValueError("世界坐标数值超出合理范围")
        return map_id, world

    def world_to_local_fill(self) -> None:
        """把世界坐标按偏移表换算成地图本地坐标并填入 X/Y/Z（纯表格换算，无需连接）。"""
        try:
            from tools.wsp_adapter import map_offset, world_to_local

            map_id, world = self._parse_world_input()
            local, offset = world_to_local(map_id, world)
        except Exception as exc:
            self._log(f"世界→本地换算失败：{exc}")
            return
        self.x_var.set(str(local[0]))
        self.y_var.set(str(local[1]))
        self.z_var.set(str(local[2]))
        name, _off = map_offset(map_id)
        self._log(
            f"地图 {map_id}（{name or '未知名'}）：世界 {self._display_value(world)} → "
            f"本地 {self._display_value(local)}（偏移 {self._display_value(offset)}）"
        )

    def teleport_world(self) -> None:
        """世界坐标 -> 本地坐标 -> 直接瞬移。"""
        try:
            from tools.wsp_adapter import map_offset, world_to_local

            map_id, world = self._parse_world_input()
            local, offset = world_to_local(map_id, world)
        except Exception as exc:
            self._log(f"世界坐标换算失败：{exc}")
            return
        name, _off = map_offset(map_id)
        self._log(
            f"瞬移（世界坐标）：地图 {map_id}（{name or '未知名'}）世界 {self._display_value(world)} "
            f"→ 本地 {self._display_value(local)}"
        )
        self._teleport("瞬移到坐标(世界坐标)", local)

    def calibrate_world_offset(self) -> None:
        """校准当前地图偏移：输入“你当前所在位置”的世界坐标。

        工具会读取玩家本地坐标，偏移 = 世界坐标 - 本地坐标，写入 world_offsets.json。
        用法：站在朋友表格里能查到世界坐标的点（如阿牛），把那个世界坐标填进来再点校准。
        """
        try:
            map_id, world = self._parse_world_input()
        except Exception as exc:
            self._log(f"校准输入不合法：{exc}")
            return
        if self._state.scene_address == 0 or self._state.task_layout is None:
            self._log("校准偏移：请先点一次「实时扫描」缓存当前地图的本地坐标")
            return

        def action() -> dict[str, Any]:
            from tools.live_movement import read_player_binding
            from tools.wsp_adapter import save_world_offset

            pm, bridge = self._require()
            layout = self._movement_layout(bridge)
            player = read_player_binding(pm, layout, scene_address=self._state.scene_address)
            local = tuple(float(v) for v in player.position)
            offset = tuple(round(w - l, 2) for w, l in zip(world, local))
            payload = save_world_offset(
                map_id,
                "",
                offset,
                source="panel-calibrate",
                anchor={"world": world, "local": local},
            )
            return {"map_id": map_id, "local": local, "world": world, "offset": offset}

        self._run("校准偏移", frozenset({"scan", "position"}), action)

    def _select_entity(self, _event: Any = None) -> None:
        selected = self.entity_tree.selection()
        if not selected:
            return
        fields = json.loads(str(self._rows[int(selected[0])]["fields"]))
        x, y, z = fields["position"]
        self.x_var.set(str(x))
        self.y_var.set(str(y))
        self.z_var.set(str(z))

    def _show_entity_context_menu(self, event: tk.Event) -> None:
        """Show deletion only for rows originating from the extension JSON."""
        item = self.entity_tree.identify_row(event.y)
        if not item:
            return
        self.entity_tree.selection_set(item)
        try:
            row = self._rows[int(item)]
            fields = json.loads(str(row["fields"]))
        except (IndexError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            return
        if fields.get("kind") != "飞行点" or not fields.get("point_id"):
            return
        menu = tk.Menu(self, tearoff=False)
        menu.add_command(
            label=f"删除飞行点“{row.get('name') or ''}”",
            command=self.delete_selected_flight_point,
        )
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def delete_selected_flight_point(self) -> None:
        selected = self.entity_tree.selection()
        if not selected:
            return
        try:
            row = self._rows[int(selected[0])]
            fields = json.loads(str(row["fields"]))
        except (IndexError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            return
        if fields.get("kind") != "飞行点" or not fields.get("point_id"):
            self._log("只有自定义飞行点可以删除；原始 NPC 点位保持只读")
            return
        name = str(row.get("name") or "")
        if not messagebox.askyesno(
            "删除飞行点",
            f"确定删除当前地图的飞行点“{name}”吗？",
            parent=self,
        ):
            return

        def action() -> dict[str, Any]:
            from tools.custom_flight_points import delete_flight_point

            return delete_flight_point(
                str(fields["point_id"]),
                map_id=int(fields.get("map_id") or 0),
            )

        self._run("删除飞行点", frozenset({"points_file"}), action)

    def _select_wsp_map(self, _event: Any = None) -> None:
        points = self._wsp_points.get(self.wsp_map_var.get(), [])
        self.wsp_point_combo["values"] = [str(point["name"]) for point in points]
        self.wsp_point_var.set(str(points[0]["name"]) if points else "")
        if points:
            self._select_wsp_point()

    def _select_wsp_point(self, _event: Any = None) -> None:
        points = self._wsp_points.get(self.wsp_map_var.get(), [])
        point = next((item for item in points if item["name"] == self.wsp_point_var.get()), None)
        if point is None:
            return
        x, y, z = point["position"]
        self.x_var.set(str(x))
        self.y_var.set(str(y))
        self.z_var.set(str(z))

    def _drain_events(self) -> None:
        try:
            while True:
                event, payload = self._events.get_nowait()
                if event == "done":
                    title, result = payload
                    self._active.pop(title, None)
                    self.status_var.set(
                        f"运行中：{', '.join(sorted(self._active))}"
                        if self._active else ("已连接" if self._state.pid else "完成")
                    )
                    if title == "连接游戏":
                        self.pid_var.set(str(result))
                        self.refresh_instances(quiet=True)
                    elif title == "实时扫描":
                        self._show_scan(result)
                    elif title == "附近怪":
                        self._show_nearby(result)
                    elif title == "选中最近怪并普攻":
                        ok = int(result.get("read_back") or 0) == int(result.get("unit_address") or 0)
                        if result.get("action") == "selected":
                            self._log(
                                f"已选中 {result.get('name')}：距离 {result.get('distance')}m > "
                                f"范围 {result.get('range')}m（{result.get('range_label')}），站桩等待"
                            )
                        else:
                            self._log(
                                f"选中并攻击：{result.get('name')} 距离 {result.get('distance')}m"
                                f"（范围 {result.get('range')}m {result.get('range_label')}）"
                                f"；unit_id={result.get('unit_id')}；"
                                f"TargetUnit 回读{'成功' if ok else '失败'}"
                                f"（0x{int(result.get('read_back') or 0):X}）"
                            )
                        self._log(f"bridge：{result.get('response') or result.get('select_response')}")
                        if not ok:
                            self._log("TargetUnit 回读不一致，请检查选中链路")
                    elif title == "地图点位":
                        self._show_map_points(result)
                    elif title == "读取NPC列表":
                        self._show_dialog_npcs(result)
                    elif title == "当前地图资源":
                        self._show_resource_points(result)
                    elif title == "我的任务":
                        self._show_my_tasks(result)
                    elif title == "任务字段诊断":
                        fields = "；".join(
                            f"{field.get('name')}@+{field.get('offset')}"
                            for field in result.get("fields") or []
                        )
                        self._dialog_write(f"TaskBaseInfo 字段：{fields}")
                        for task in result.get("tasks") or []:
                            values = [
                                (offset, value)
                                for offset, value in task.get("int32") or []
                                if value not in (0, 1)
                            ]
                            self._dialog_write(
                                f"  配置 {task.get('config_id')}"
                                f"（服务端 {task.get('server_task_id')}，"
                                f"组 {task.get('group_key')}）非0/1：{values}"
                            )
                    elif title == "导航到NPC":
                        self._dialog_write(
                            f"导航完成：初始 {result.get('distance')} 米，"
                            f"剩余 {result.get('remaining')} 米"
                        )
                    elif title == "走到任务怪":
                        found = bool(result.get("found"))
                        note = (
                            "附近有活怪，可以开打"
                            if found
                            else f"刷怪点 {result.get('point_id')} 没有活的怪，已记下；"
                            "再点一次会换下一个刷怪点"
                        )
                        self._dialog_write(
                            f"走到任务怪：{result.get('name')}（{result.get('source')}），"
                            f"剩余 {result.get('remaining')} 米；{note}"
                        )
                    elif title in {"任务探测", "接取任务", "提交任务"}:
                        mode = {"任务探测": "probe", "接取任务": "accept", "提交任务": "submit"}[title]
                        text = (
                            self._format_task_probe(result)
                            if mode == "probe"
                            else self._format_task_action(mode, result)
                        )
                        self._dialog_write(f"{title}：{text}")
                        if mode != "probe" and result.get("dispatched"):
                            if mode == "submit":
                                next_config = self._next_npc_task_config(
                                    int(result.get("task_config_id") or 0)
                                )
                                if next_config:
                                    self._preferred_task_config = next_config
                                    self._dialog_write(
                                        f"已提交 {result.get('task_config_id')}，"
                                        f"刷新后自动切到下一个任务 {next_config}"
                                    )
                            self.after(1500, self._refresh_my_tasks)
                    elif title in {"生成障碍物", "清除障碍物"}:
                        try:
                            detail = json.loads(str(result.get("response") or "{}"))
                        except (TypeError, ValueError):
                            detail = result.get("response")
                        self._log(
                            f"{title}：{json.dumps(self._display_value(detail), ensure_ascii=False)}"
                        )
                        if isinstance(detail, dict):
                            if title == "生成障碍物":
                                created = int(detail.get("created") or 0)
                                if created <= 0:
                                    self._log("障碍物一个都没创建成功，请检查坐标/半径/高度")
                                else:
                                    hero = result.get("hero_position") or []
                                    if len(hero) == 3:
                                        dx = float(hero[0]) - x
                                        dz = float(hero[2]) - z
                                        distance = math.hypot(dx, dz)
                                        if distance > 10:
                                            self._log(
                                                f"注意：生成点距角色 {distance:.1f}m，"
                                                f"角色实际在 {hero}；先点「当前」再生成"
                                            )
                                    self._log(
                                        "障碍诊断："
                                        f"renderer_enabled={detail.get('renderer_enabled')} "
                                        f"active_self={detail.get('active_self')} "
                                        f"bounds_center={detail.get('bounds_center')} "
                                        f"bounds_extents={detail.get('bounds_extents')} "
                                        f"hero_layer={detail.get('hero_layer')} "
                                        f"shader_present={detail.get('shader_present')} "
                                        f"shader_index={detail.get('shader_index')} "
                                        f"material_from_hero={detail.get('material_from_hero')}"
                                    )
                                    if int(detail.get("material_ready") or 0) <= 0:
                                        self._log("障碍物已创建但材质设置失败，可能不可见")
                                    if int(detail.get("material_from_hero") or 0) <= 0:
                                        self._log("未能复制角色材质，已退回内置着色器")
                                    if int(detail.get("layer_copied") or 0) <= 0:
                                        self._log(
                                            "未能复制角色 Layer（hero_layer="
                                            f"{detail.get('hero_layer')}），可能被相机剔除"
                                        )
                                    actual = detail.get("actual_position")
                                    target = detail.get("position")
                                    if (
                                        actual
                                        and target
                                        and math.dist(
                                            (float(actual[0]), float(actual[2])),
                                            (float(target[0]), float(target[2])),
                                        ) > 0.5
                                    ):
                                        self._log(
                                            f"对象实际位置 {actual} 与目标 {target} 不一致，"
                                            "说明 Transform 写入未生效"
                                        )
                            elif int(detail.get("cleared") or 0) <= 0:
                                self._log("当前没有由本面板创建的障碍物可清除")
                    elif title == "读取当前坐标":
                        x, y, z = (float(value) for value in result["position"])
                        self.x_var.set(f"{x:.4f}")
                        self.y_var.set(f"{y:.4f}")
                        self.z_var.set(f"{z:.4f}")
                        self._log(
                            f"已填入当前渲染坐标：X={x:.4f} Y={y:.4f} Z={z:.4f}"
                            "（可修改 Y 后点「瞬移到坐标」验证高程）"
                        )
                    elif title == "读取视距高度":
                        distance = float(result["distance"])
                        height = float(result["height"])
                        self._state.default_camera_view = (distance, height)
                        self.camera_distance_var.set(str(self._display_value(distance)))
                        self.camera_height_var.set(str(self._display_value(height)))
                        self._log(f"{title}：{json.dumps(self._display_value(result), ensure_ascii=False)}")
                    elif title in {"读取邮件", "领取邮件"}:
                        self._show_mails(result)
                        self._log(f"{title}：来源={result['source']}，邮件 {len(result['mails'])} 封")
                    elif title == "校准偏移":
                        self._log(
                            f"校准偏移完成：地图 {result['map_id']} 本地 {self._display_value(result['local'])} "
                            f"+ 世界 {self._display_value(result['world'])} "
                            f"→ 偏移 {self._display_value(result['offset'])}（已写入 world_offsets.json）"
                        )
                    elif title == "初始化地图":
                        name = result.get("map_name") or "(未知)"
                        self._log(
                            f"{title}：{result.get('action')} MapId={result.get('map_id')} "
                            f"名称={name} 来源={result.get('name_source')} "
                            f"场景={result.get('scene_name') or '-'} "
                            f"资源={result.get('resource_name') or '-'} 线路={result.get('line', 0)} "
                            f"坐标={self._display_value(result.get('position'))} "
                            f"已更新占位名点位 {result.get('updated_point_names', 0)} 个"
                        )
                        self._log(
                            "地图基础坐标："
                            f"UI {self._display_value(result.get('ui_map_position_start'))} → "
                            f"{self._display_value(result.get('ui_map_position_end'))}；"
                            f"Scene {self._display_value(result.get('scene_position_start'))} → "
                            f"{self._display_value(result.get('scene_position_end'))}"
                        )
                        self.world_map_var.set(str(result.get("map_id") or ""))
                        if result.get("map_name"):
                            self.map_name_var.set(str(result.get("map_name")))
                            self.map_var.set(f"地图 {result.get('map_id')} = {result.get('map_name')}（已持久化）")
                        else:
                            self._log(f"提示：地图名留空。请在“地图名”输入框填写后再次点击，即可补全该地图名称")
                    elif title == "操作初始化":
                        self._log(
                            f"操作初始化完成：MapId={result.get('map', {}).get('map_id')} "
                            f"{result.get('map_name_offline') or result.get('map', {}).get('map_name') or ''} "
                            f"资源={result.get('map', {}).get('resource_name') or '-'} "
                            f"线路={result.get('map', {}).get('line', 0)}"
                        )
                        self._log(
                            f"  玩家坐标={self._display_value(result.get('player', {}).get('position'))} "
                            f"存活单位 {len(result.get('units') or [])} 个，"
                            f"Boss 点位 {len(result.get('bosses') or [])} 个，"
                            f"仇恨半径 {self._display_value(result.get('hate_radius'))} 米"
                        )
                        collision = result.get("collision") or {}
                        if collision.get("width"):
                            self._log(
                                f"  碰撞网格 {collision.get('resource')} "
                                f"{collision.get('width')}x{collision.get('height')} "
                                f"origin={self._display_value(collision.get('origin'))} "
                                f"可走格子 {collision.get('walkable_cells')}"
                            )
                        else:
                            self._log(f"  碰撞网格：{collision.get('error') or '无'}")
                        if result.get("output_png"):
                            self._log(f"  可移动区域图：{result.get('output_png')}")
                        self._log(f"  数据文件：{result.get('output_json')}")
                        self.map_var.set(
                            f"地图 {result.get('map', {}).get('map_id')} = "
                            f"{result.get('map_name_offline') or result.get('map', {}).get('map_name') or ''}（已操作初始化）"
                        )
                    elif title == "添加飞行点":
                        position = result.get("position") or []
                        self._log(
                            f"添加飞行点：{result.get('action')} 地图 "
                            f"{result.get('map_id')}（{result.get('map_name')}） "
                            f"名称={result.get('name')} 坐标={self._display_value(position)}；"
                            f"当前地图共 {result.get('map_point_count')} 个自定义点"
                        )
                        self._log(
                            f"坐标来源：{result.get('position_source')} "
                            f"Transform={result.get('transform_address')}"
                        )
                        self._log(f"扩展文件：{result.get('output')}")
                        if len(position) == 3:
                            self.x_var.set(str(position[0]))
                            self.y_var.set(str(position[1]))
                            self.z_var.set(str(position[2]))
                        self.world_map_var.set(str(result.get("map_id") or ""))
                        self.map_name_var.set(str(result.get("map_name") or ""))
                        self.map_var.set(
                            f"地图 {result.get('map_id')} = {result.get('map_name')}；"
                            f"飞行点 {result.get('name')} 已保存"
                        )
                        self.flight_point_name_var.set("")
                    elif title == "删除飞行点":
                        self._log(
                            f"已删除飞行点：地图 {result.get('map_id')}（{result.get('map_name')}） "
                            f"名称={result.get('name')}；当前地图剩余 "
                            f"{result.get('map_point_count')} 个自定义点"
                        )
                        self.list_map_npcs()
                    else:
                        self._log(f"{title}：{json.dumps(self._display_value(result), ensure_ascii=False)}")
                        if title in {"瞬移到坐标", "瞬移到选中实体", "瞬移到资源点", "向前移动"}:
                            start = result.get("before")
                            if start:
                                point = tuple(float(value) for value in start)
                                self._restore_points.append(point)
                                self._log(f"已记录复原起点：{self._display_value(point)}（共 {len(self._restore_points)} 步）")
                        if title == "应用加速":
                            self._start_speed_hold(float(result["after"]))
                        elif title == "应用镜头":
                            default = result["default"]
                            if self._state.default_camera_view is None:
                                self._state.default_camera_view = (
                                    float(default["distance"]),
                                    float(default["height"]),
                                )
                            after = result["after"]
                            self.camera_distance_var.set(str(self._display_value(after["distance"])))
                            self.camera_height_var.set(str(self._display_value(after["height"])))
                elif event == "auto_done":
                    self._auto_task_thread = None
                    if self._auto_task_button is not None:
                        self._auto_task_button.configure(text="开启自动任务")
                    self._dialog_write("自动任务：已停止")
                elif event == "notice":
                    self._log(str(payload))
                    if self._auto_task_thread is not None and self._auto_task_thread.is_alive():
                        self._dialog_write(str(payload))
                elif event == "auto_attack_stopped":
                    self._auto_attack_thread = None
                    self._auto_attack_stop = None
                    if self._auto_path_var.get():
                        self._auto_path_var.set(False)
                elif event == "skill_probe_log":
                    message = str(payload)
                    if "输出目录" in message:
                        candidate = Path(message.split("输出目录", 1)[1].strip())
                        if candidate.is_dir():
                            self._skill_out_dir = candidate
                    self._skill_write(message)
                elif event == "skill_probe_exit":
                    self._skill_proc = None
                    self._skill_thread = None
                    self._skill_status_var.set(f"已停止（返回码 {payload}）")
                    if self._skill_start_btn is not None:
                        self._skill_start_btn.configure(state="normal")
                    if self._skill_stop_btn is not None:
                        self._skill_stop_btn.configure(state="disabled")
                    self._skill_write(f"采集进程已结束（返回码 {payload}）")
                else:
                    title, details = payload
                    self._active.pop(title, None)
                    self.status_var.set(
                        f"运行中：{', '.join(sorted(self._active))}"
                        if self._active else "操作失败"
                    )
                    self._log(f"{title} 失败：{details.splitlines()[-1]}")
        except queue.Empty:
            pass
        self.after(100, self._drain_events)

    def _show_map_points(self, result: dict[str, Any]) -> None:
        rows = list(result.get("rows") or [])
        self._rows = rows
        self.entity_tree.delete(*self.entity_tree.get_children())
        for index, row in enumerate(rows):
            fields = json.loads(str(row["fields"]))
            self.entity_tree.insert("", "end", iid=str(index), values=(
                fields.get("kind", "点位"),
                row["name"],
                row["id"],
                self._display_value(fields.get("position")),
                "",
                row["address"],
            ))
        map_id = int(result.get("map_id") or 0)
        map_name = str(result.get("map_name") or f"地图{map_id}")
        npc_count = int(result.get("npc_count") or 0)
        custom_count = int(result.get("custom_count") or 0)
        self.map_var.set(
            f"当前地图 {map_id} = {map_name}：NPC {npc_count} + 飞行点 {custom_count}"
        )
        self.player_var.set(
            f"{result.get('line', 0)}线；仅显示当前地图本地点位，选中后可直接瞬移"
        )
        self.world_map_var.set(str(map_id))
        self.map_name_var.set(map_name)
        self._log(
            f"地图点位：当前地图 {map_id}（{map_name}），"
            f"NPC {npc_count} 个，自定义飞行点 {custom_count} 个"
        )

    def _show_scan(self, result: dict[str, Any]) -> None:
        snapshot = result["snapshot"]
        player = result["player"]
        self._rows = snapshot.entities
        self.entity_tree.delete(*self.entity_tree.get_children())
        for index, row in enumerate(self._rows):
            fields = json.loads(str(row["fields"]))
            self.entity_tree.insert("", "end", iid=str(index), values=(
                fields.get("kind", "单位"), row["name"], row["id"],
                self._display_value(fields.get("position")), "", row["address"],
            ))
        kinds = [json.loads(str(row["fields"])).get("kind") for row in self._rows]
        self.map_var.set(
            f"当前地图已加载：NPC {kinds.count('NPC')}，怪物 {kinds.count('怪物')}，"
            f"采集物 {kinds.count('采集物')}，单位 {len(self._rows)}"
        )
        self._last_player_position = tuple(float(v) for v in player.position)
        from tools.mail_object_reader import _read_ptr, read_utf16_string

        try:
            hero_name = read_utf16_string(
                self._state.pm, _read_ptr(self._state.pm, player.hero + 112)
            )
        except Exception:  # noqa: BLE001
            hero_name = ""
        if hero_name and hero_name != self._state.player_name:
            self._state.player_name = hero_name
            if self._state.pid:
                self._pid_names[int(self._state.pid)] = hero_name
            self.refresh_instances(quiet=True)
        self.player_var.set(
            f"角色：{hero_name or '?'}（0x{player.hero:X}），坐标 {self._display_value(player.position)}，"
            f"朝向 {self._display_value(player.angle_y)}"
        )
        self._wsp_points = dict(result["wsp_points"])
        maps = sorted(self._wsp_points)
        self.wsp_map_combo["values"] = maps
        if maps:
            self.wsp_map_var.set(maps[0])
            self._select_wsp_map()
        speed = result["wsp"]["move_speed"]
        field_view = result["wsp"]["field_view"]
        reflected = result.get("reflected_speed")
        reflected_error = result.get("reflected_error") or ""
        if self._state.speed_override is None and reflected:
            # 反射读到的就是游戏当前真实移速；只在未记录时记作原始基线。
            self._learn_speed_baseline(float(reflected["move_speed"]))
        speed_value = reflected["move_speed"] if reflected else speed["value"]
        speed_note = (
            f"反射验证（HeroMoveControlManager+{reflected['move_speed_offset']}）"
            if reflected else f"反射读取失败：{reflected_error or '未知原因'}"
        )
        self._log(
            f"实时扫描完成：UnitComponent=0x{snapshot.unit_component_address:X}，"
            f"TaskComponent=0x{snapshot.task_component_address:X}；"
            f"移速={self._display_value(speed_value)}（{speed_note}）；"
            f"WSP 镜头高度={self._display_value(field_view['value'])} ({'已验证' if field_view['verified'] else '未验证，旧版链已失效'})"
        )

    def _show_nearby(self, result: dict[str, Any]) -> None:
        rows = list(result.get("rows") or [])
        self._rows = [item["row"] for item in rows]
        self.entity_tree.delete(*self.entity_tree.get_children())
        for index, item in enumerate(rows):
            row = item["row"]
            fields = json.loads(str(row["fields"]))
            self.entity_tree.insert("", "end", iid=str(index), values=(
                fields.get("kind", "怪物"), row["name"], row["id"],
                self._display_value(fields.get("position")),
                f"{item['distance']:.1f}", row["address"],
            ))
        player = result["player"]
        self._last_player_position = tuple(float(v) for v in player.position)
        self.player_var.set(f"角色坐标 {self._display_value(player.position)}")
        self.map_var.set(f"附近怪物 {len(rows)} 个（按距离升序）")
        if rows:
            nearest = "；".join(
                f"{item['row']['name']} {item['distance']:.1f}m" for item in rows[:3]
            )
            self._log(f"附近怪（最近 3 个）：{nearest}")
        else:
            self._log(
                f"附近怪：当前地图没有存活怪物（已加载单位 {result.get('total_units', 0)} 个，"
                f"死亡怪物 {result.get('dead_monsters', 0)} 个）"
            )

    def _show_mails(self, result: dict[str, Any]) -> None:
        self._mail_items = list(result["mails"])
        self._mail_scene_address = int(result["scene"])
        if self.mail_tree is None:
            return
        self.mail_tree.delete(*self.mail_tree.get_children())
        for index, item in enumerate(self._mail_items):
            self.mail_tree.insert("", "end", iid=str(index), values=(
                item.mail_id, item.title, item.state, item.attachments,
            ))

    def _log(self, message: str) -> None:
        if not hasattr(self, "log_text"):
            return
        self.log_text.configure(state="normal")
        self.log_text.insert(tk.END, f"[{time.strftime('%H:%M:%S')}] {message}\n")
        self._trim_log_widget()
        self.log_text.see(tk.END)
        self.log_text.configure(state="disabled")

    def _trim_log_widget(self) -> None:
        """日志只保留最近 800 行，避免挂机数小时后 Text 控件持续膨胀。"""
        try:
            lines = int(str(self.log_text.index("end-1c")).split(".")[0])
        except (ValueError, tk.TclError):
            return
        if lines > 800:
            self.log_text.delete("1.0", f"{lines - 800}.0")

    def destroy(self) -> None:
        self.skill_probe_stop()
        self.disconnect_game()
        super().destroy()


def main() -> None:
    parser = argparse.ArgumentParser(description="侠义九州实验研究面板")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        import py_compile

        py_compile.compile(str(Path(__file__).resolve()), doraise=True)
        print("dev_panel.py syntax: OK")
        return
    DevPanel().mainloop()


if __name__ == "__main__":
    main()
