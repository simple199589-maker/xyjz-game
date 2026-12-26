# -*- coding: utf-8 -*-
"""正式功能面板：坐标/预设点位/自定义飞行点/视距/速度/标记。

- 每个游戏 PID 一个功能窗；X 只隐藏，会话继续运行。
- “预设点位”合并当前地图 NPC 与用户自定义飞行点；选择后填入坐标。
- 自定义飞行点支持记录当前位置、同名更新、删除与列表刷新。
- 保留大地图双击飞行、游戏内标记、操作日志与 Shift+W/T 快捷操作。
"""
from __future__ import annotations

import logging
import json
import math
import os
import queue
import subprocess
import sys
import textwrap
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from collections import deque
from pathlib import Path
from tkinter import messagebox, ttk
from types import SimpleNamespace
from typing import Any, Callable

from app.core.build_profile import verbose_diagnostics
from app.core.logging import disk_log, disk_log_exception, disk_operation_log
from app.core.local_fashion import (
    FASHION_PRESETS,
    MOUNT_PRESETS,
    WEAPON_PRESETS,
    load_settings as load_local_fashion_settings,
    normalize_settings as normalize_local_fashion_settings,
    save_settings as save_local_fashion_settings,
)
from app.core.npc_data import NpcCatalog, load_npc_catalog
from app.core.preset_points import PresetPoint, find_preset, load_preset_points
from app.core.session import (
    FARM_HEAL_DEFAULT_THRESHOLD,
    HEIGHT_MAX,
    HEIGHT_MIN,
    SPEED_MAX,
    SPEED_MIN,
    FeatureSession,
    SessionPhase,
)
from app.ui.theme import ERROR, apply_theme, phase_color, phase_text
from app.ui.dungeon_panel import DungeonPanelMixin
from app.ui.mining_panel import MiningPanelMixin
from tools.custom_flight_points import delete_flight_point, iter_flight_points
from tools.daily_tasks import TASKS, GUILD_TYPES, load_settings as load_daily_settings, save_settings as save_daily_settings
from tools.item_quality import QUALITY_NAMES
from tools.line_switch import DEFAULT_LINE_MAX
from common.paths import local_root

PANEL_WIDTH = 760
PANEL_HEIGHT = 500
TAB_MIN_WIDTH = 90
FORWARD_DEFAULT = 5.0
SPEED_DEFAULT = 10.0
HEIGHT_DEFAULT = 50
FARM_SETTINGS_PATH = local_root(Path(__file__).resolve().parents[2]) / "runtime" / "reports" / "farm_settings.json"
MAINTENANCE_SETTINGS_PATH = local_root(Path(__file__).resolve().parents[2]) / "runtime" / "reports" / "farm_maintenance.json"
BIGMAP_ANNOTATION_CHOICES = (
    ("all", "全部"),
    None,
    ("monster", "怪物族"),
    ("mineral", "矿点"),
    None,
    ("gates", "全部门点"),
    ("green_gate", "绿门"),
    ("blue_gate", "蓝门"),
    ("other_gate", "其他门"),
)


def _wrap_operation_log(text: str) -> list[str]:
    """Listbox 不支持自动换行，将长日志拆成可见行。"""
    lines = []
    for line in text.splitlines() or [""]:
        lines.extend(textwrap.wrap(line, width=45, break_long_words=True,
                                   break_on_hyphens=False, replace_whitespace=False) or [""])
    return lines


def _wrap_label(widget: ttk.Label, *, initial: int = 220, maximum: int = 340) -> ttk.Label:
    """给提示标签设置初始换行宽度，并按实际宽度自适应（上限防止把窗口撑宽）。"""
    widget.configure(wraplength=initial)

    def _on_configure(event: Any) -> None:
        width = min(maximum, max(80, int(event.width) - 2))
        if abs(int(getattr(widget, "_wrap_length", 0)) - width) > 2:
            widget._wrap_length = width  # type: ignore[attr-defined]
            widget.configure(wraplength=width)

    widget.bind("<Configure>", _on_configure)
    return widget


def _center_dialog(dialog: tk.Toplevel, parent: tk.Misc) -> None:
    """在父面板的当前屏幕位置居中弹窗。"""
    dialog.update_idletasks()
    parent.update_idletasks()
    min_width, min_height = dialog.minsize()
    width = max(dialog.winfo_reqwidth(), min_width)
    height = max(dialog.winfo_reqheight(), min_height)
    x = parent.winfo_rootx() + (parent.winfo_width() - width) // 2
    y = parent.winfo_rooty() + (parent.winfo_height() - height) // 2
    dialog.geometry(f"{width}x{height}{x:+d}{y:+d}")


FARM_ELITE_CHOICES = {
    "不处理": "ignore",
    "避让": "avoid",
    "攻击+躲技能": "fight",
}
FARM_ELITE_LABELS = {value: label for label, value in FARM_ELITE_CHOICES.items()}
# 只有这些任务会在微信指令开启时记录道具基线并统计新增。
_WECHAT_LOOT_LABELS = {
    "farm": "普通挂机",
    "range_farm": "范围挂机",
    "dungeon": "副本",
}
PRESENCE_CLOSE_METERS = 10.0
PRESENCE_LINGER_SECONDS = 1.0


def _load_maintenance_settings() -> dict[str, Any]:
    try:
        data = json.loads(MAINTENANCE_SETTINGS_PATH.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _load_farm_settings() -> dict[str, Any]:
    """读取上次的挂机设置；文件缺失或损坏时返回默认值。"""
    default = {
        "name_filter": "",
        "elite_mode": "ignore",
        "hate_radius": 20.0,
        "range_limit": 25.0,
        "remote_attack_range": 8.0,
        "auto_place": False,
        "auto_meditate": False,
        "encounter_mining": False,
        "last_hit": False,
        "meditation_threshold": 65.0,
        "auto_heal": False,
        "heal_threshold": FARM_HEAL_DEFAULT_THRESHOLD,
        "place_delay": 60.0,
        "place_keep": 0,
        "reuse_existing": True,
        "wander": False,
        "line_auto": False,
        "death_line_switch": True,
        "line_interval_min": 120.0,
        "line_max": DEFAULT_LINE_MAX,
        "counter_attack": False,
        "counter_hits": 2,
        "loot_drops": False,
    }
    try:
        data = json.loads(FARM_SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    if not isinstance(data, dict):
        return default
    mode = str(data.get("elite_mode") or "ignore").strip().lower()
    if mode not in FARM_ELITE_LABELS:
        mode = "ignore"
    try:
        hate = float(data.get("hate_radius") or 20.0)
    except (TypeError, ValueError):
        hate = 20.0
    try:
        radius = float(data.get("range_limit") or 25.0)
    except (TypeError, ValueError):
        radius = 25.0
    try:
        remote_range = float(data.get("remote_attack_range", 8.0))
        if not math.isfinite(remote_range) or not 1 <= remote_range <= 40:
            remote_range = 8.0
    except (TypeError, ValueError):
        remote_range = 8.0
    try:
        meditation_threshold = float(data.get("meditation_threshold", 65.0))
        if not math.isfinite(meditation_threshold) or not 1 <= meditation_threshold <= 99:
            meditation_threshold = 65.0
    except (TypeError, ValueError):
        meditation_threshold = 65.0
    try:
        place_delay = float(data.get("place_delay", 60.0))
    except (TypeError, ValueError):
        place_delay = 60.0
    try:
        place_keep = int(float(data.get("place_keep", 0)))
    except (TypeError, ValueError):
        place_keep = 0
    try:
        line_interval_min = float(data.get("line_interval_min", 120.0))
        if not math.isfinite(line_interval_min) or not 5 <= line_interval_min <= 720:
            line_interval_min = 120.0
    except (TypeError, ValueError):
        line_interval_min = 120.0
    try:
        heal_threshold = float(data.get("heal_threshold", FARM_HEAL_DEFAULT_THRESHOLD))
    except (ValueError, TypeError):
        heal_threshold = FARM_HEAL_DEFAULT_THRESHOLD
    if not math.isfinite(heal_threshold) or not 1 <= heal_threshold <= 99:
        heal_threshold = FARM_HEAL_DEFAULT_THRESHOLD
    try:
        line_max = int(float(data.get("line_max", DEFAULT_LINE_MAX)))
    except (TypeError, ValueError):
        line_max = DEFAULT_LINE_MAX
    if not 2 <= line_max <= 999:
        line_max = DEFAULT_LINE_MAX
    return {
        "name_filter": str(data.get("name_filter") or "").strip()[:200],
        "elite_mode": mode,
        "hate_radius": min(60.0, max(5.0, hate)),
        "range_limit": min(100.0, max(5.0, radius)),
        "remote_attack_range": remote_range,
        "auto_place": bool(data.get("auto_place")),
        "auto_meditate": bool(data.get("auto_meditate", False)),
        "encounter_mining": bool(data.get("encounter_mining", False)),
        "last_hit": bool(data.get("last_hit", False)),
        "meditation_threshold": meditation_threshold,
        "auto_heal": bool(data.get("auto_heal", False)),
        "heal_threshold": heal_threshold,
        "place_delay": min(300.0, max(0.0, place_delay)),
        "place_keep": min(10, max(0, place_keep)),
        "reuse_existing": bool(data.get("reuse_existing", True)),
        "wander": bool(data.get("wander", False)),
        "line_auto": bool(data.get("line_auto", False)),
        "death_line_switch": bool(data.get("death_line_switch", True)),
        "line_interval_min": line_interval_min,
        "line_max": line_max,
        "counter_attack": bool(data.get("counter_attack", False)),
        "counter_hits": min(5, max(1, int(float(data.get("counter_hits", 2) or 2)))),
        "loot_drops": bool(data.get("loot_drops", False)),
    }


def _save_farm_settings(
    name: str,
    elite_mode: str,
    hate_radius: float,
    range_limit: float,
    *,
    auto_place: bool = False,
    remote_attack_range: float = 8.0,
    auto_meditate: bool = False,
    encounter_mining: bool | None = None,
    last_hit: bool = False,
    meditation_threshold: float = 65.0,
    auto_heal: bool = False,
    heal_threshold: float = FARM_HEAL_DEFAULT_THRESHOLD,
    place_delay: float = 60.0,
    place_keep: int = 0,
    reuse_existing: bool = True,
    wander: bool = False,
    line_auto: bool = False,
    death_line_switch: bool | None = None,
    line_interval_min: float = 120.0,
    line_max: int | None = None,
    counter_attack: bool | None = None,
    counter_hits: int | None = None,
    loot_drops: bool | None = None,
) -> None:
    """原子写入挂机设置，避免进程退出后丢失。"""
    if (counter_attack is None or counter_hits is None or loot_drops is None
            or death_line_switch is None or line_max is None or encounter_mining is None):
        # 别的卡片保存时没带这些设置：保留文件里的值，别被重置。
        existing = _load_farm_settings()
        if encounter_mining is None:
            encounter_mining = existing["encounter_mining"]
        if counter_attack is None:
            counter_attack = existing["counter_attack"]
        if counter_hits is None:
            counter_hits = existing["counter_hits"]
        if loot_drops is None:
            loot_drops = existing["loot_drops"]
        if death_line_switch is None:
            death_line_switch = existing["death_line_switch"]
        if line_max is None:
            line_max = existing["line_max"]
    payload = {
        "name_filter": str(name or "").strip()[:200],
        "elite_mode": str(elite_mode or "ignore"),
        "hate_radius": round(float(hate_radius or 20.0), 1),
        "range_limit": round(float(range_limit or 25.0), 1),
        "auto_place": bool(auto_place),
        "remote_attack_range": float(remote_attack_range),
        "auto_meditate": bool(auto_meditate),
        "encounter_mining": bool(encounter_mining),
        "last_hit": bool(last_hit),
        "meditation_threshold": float(meditation_threshold),
        "auto_heal": bool(auto_heal),
        "heal_threshold": float(heal_threshold),
        "place_delay": round(float(place_delay or 0.0), 1),
        "place_keep": int(place_keep or 0),
        "reuse_existing": bool(reuse_existing),
        "wander": bool(wander),
        "line_auto": bool(line_auto),
        "death_line_switch": bool(death_line_switch),
        "line_interval_min": round(float(line_interval_min or 120.0), 1),
        "line_max": min(999, max(2, int(line_max or DEFAULT_LINE_MAX))),
        "counter_attack": bool(counter_attack),
        "counter_hits": min(5, max(1, int(counter_hits or 2))),
        "loot_drops": bool(loot_drops),
    }
    try:
        FARM_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = FARM_SETTINGS_PATH.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(FARM_SETTINGS_PATH)
    except OSError as exc:
        disk_log_exception("挂机设置", exc)


class FeaturePanel(MiningPanelMixin, DungeonPanelMixin, tk.Toplevel):
    """每个游戏 PID 一个功能窗；X 只隐藏，会话继续运行。"""

    def __init__(
        self,
        master: tk.Misc,
        session: FeatureSession,
        *,
        on_exit: Any,
        on_reinitialize: Any,
        on_bigmap_refresh: Any = None,
        on_bigmap_toggle: Any = None,
        hotkey_hook: Any = None,
        app_icon: str | None = None,
        host: Any = None,
        version_label: str = "",
        on_check_updates: Callable[[], None] | None = None,
        show: bool = True,
    ) -> None:
        super().__init__(master)
        if not show:
            self.withdraw()
        # 构造中途失败或单元测试使用轻量会话替身时，销毁流程也必须能安全退出。
        self._clawbot_command_host = None
        self._chat_listener = None
        self.session = session
        set_reapply_callback = getattr(session, "set_local_fashion_reapply_callback", None)
        if callable(set_reapply_callback):
            set_reapply_callback(self._on_real_mount_state_changed)
        self._host = host
        self._version_label = version_label
        self._on_check_updates = on_check_updates
        self._on_exit = on_exit
        self._on_reinitialize = on_reinitialize
        self._bigmap_refresh_cb = on_bigmap_refresh
        self._bigmap_toggle_cb = on_bigmap_toggle
        self._hotkey_hook = hotkey_hook
        self.title(f"侠义九州 · 功能面板 · PID {session.pid}")
        self.geometry(f"{PANEL_WIDTH}x{PANEL_HEIGHT}")
        self.resizable(False, False)
        if app_icon and Path(app_icon).is_file():
            try:
                self.iconbitmap(default=str(app_icon))
            except tk.TclError:
                pass
        apply_theme(self)

        self._records: deque[tuple[str, str, str]] = deque(maxlen=300)
        self._syncing = False
        self._dragging: str | None = None
        self._catalog: NpcCatalog | None = None
        self._preset_items: tuple[PresetPoint, ...] = ()
        self._preset_labels: dict[str, PresetPoint] = {}
        self._last_map_id: int | None = None
        self._current_map_id: int | None = None
        self._current_map_resource = ""
        self._coord_map_id: int | None = None
        self._flight_rows: dict[str, dict[str, Any]] = {}
        self._phase = SessionPhase.INJECTING
        self._line_busy = False
        self._state_events = 0
        self._state_event_warned = False
        self._created_at = time.monotonic()
        # 任务调度按 PID 分开存：多开时各号各有各的编排。
        try:
            from tools.task_schedule import DEFAULT_PATH, load as load_task_schedule
            self._task_schedule_file = DEFAULT_PATH.parent / f"task_schedule_{session.pid}.json"
            self._task_schedule = load_task_schedule(self._task_schedule_file)
            # 重启后只保留编排，不自动接着跑；要跑得发「继续调度」。
            if self._task_schedule.steps:
                self._task_schedule.stop()
        except Exception:
            self._task_schedule_file = None
            self._task_schedule = None
        self._local_fashion_settings = load_local_fashion_settings()
        self._local_fashion_applied_key: tuple[int, int, int] | None = None
        self._local_fashion_last_attempt = 0.0
        self._local_fashion_last_check = 0.0
        self._local_fashion_busy = False
        self._local_fashion_monitor_busy = False
        self._task_log_records: deque[str] = deque(maxlen=300)
        # 自然结束时事件已推过统计，调度停止再把最近一次补进消息里。
        self._clawbot_loot_last: dict[str, tuple[float, str]] = {}

        self._task_rows: list[dict[str, Any]] = []
        self._task_enabled = False
        self._task_selected_config = 0
        self._task_auto_mainline_var = tk.BooleanVar(value=False)
        self._task_auto_attack_var = tk.BooleanVar(value=True)
        self._task_status_var = tk.StringVar(value="自动任务：未开启")
        daily_settings = load_daily_settings()
        self._daily_battle_items = daily_settings["battle_items"]
        self._daily_privilege_items = daily_settings["privilege_items"]
        self._daily_selected = {key: tk.BooleanVar(value=daily_settings["selected"][key]) for key in TASKS}
        self._daily_guild_type = tk.StringVar(value=daily_settings["guild_type"])
        self._daily_states = {key: tk.StringVar(value="待执行") for key in TASKS}
        self._daily_enabled = False
        self._daily_run_id = 0

        self._pk_settings_path = local_root(Path(__file__).resolve().parents[2]) / "runtime" / "reports" / "pk_settings.json"
        try:
            pk_settings = json.loads(self._pk_settings_path.read_text(encoding="utf-8"))
            if not isinstance(pk_settings, dict):
                pk_settings = {}
        except (OSError, ValueError):
            pk_settings = {}
        self._pk_names_var = tk.StringVar(value=str(pk_settings.get("names", "")))
        self._pk_range_var = tk.StringVar(value=str(pk_settings.get("range", "30")))
        self._pk_lock_var = tk.BooleanVar(value=False)
        self._pk_status_var = tk.StringVar(value="锁人：未开启")
        self._bigmap_var = tk.BooleanVar(value=False)
        self._walk_click_var = tk.BooleanVar(value=False)
        self._bigmap_status_var = tk.StringVar(value="双击飞行：关")

        self._farm_enabled = False
        farm_settings = _load_farm_settings()
        self._farm_name_var = tk.StringVar(value=farm_settings["name_filter"])
        self._counter_attack_var = tk.BooleanVar(value=farm_settings["counter_attack"])
        self._counter_hits_var = tk.StringVar(value=str(farm_settings["counter_hits"]))
        setter = getattr(self.session, "set_counter_attack", None)
        if callable(setter):
            try:
                setter(farm_settings["counter_attack"], farm_settings["counter_hits"])
            except ValueError:
                pass
        self._loot_drops_var = tk.BooleanVar(value=farm_settings["loot_drops"])
        loot_setter = getattr(self.session, "set_farm_loot_drops", None)
        if callable(loot_setter):
            loot_setter(farm_settings["loot_drops"])
        from tools import auto_deal_settings

        deal_settings = auto_deal_settings.load_settings()
        self._auto_deal_var = tk.BooleanVar(value=deal_settings["enabled"])
        self._auto_deal_prices: dict[str, float] = dict(deal_settings["prices"])
        deal_setter = getattr(self.session, "set_auto_deal", None)
        if callable(deal_setter):
            deal_setter(deal_settings["enabled"], self._auto_deal_prices)
        self._farm_status_var = tk.StringVar(value="未开启")
        self._farm_elite_var = tk.StringVar(
            value=FARM_ELITE_LABELS[farm_settings["elite_mode"]]
        )
        self._farm_remote_range_var = tk.StringVar(value=f"{farm_settings['remote_attack_range']:g}")
        setter = getattr(self.session, "set_farm_remote_attack_range", None)
        if callable(setter):
            setter(farm_settings["remote_attack_range"])
        self._farm_hate_var = tk.StringVar(value=f"{farm_settings['hate_radius']:g}")
        self._range_farm_var = tk.StringVar(value=f"{farm_settings['range_limit']:g}")
        self._range_farm_status_var = tk.StringVar(value="未开启")
        self._range_farm_button_var = tk.StringVar(value="开启范围挂机")
        self._range_farm_enabled = False
        self._range_farm_auto_pending = False
        self._wander_var = tk.BooleanVar(value=bool(farm_settings["wander"]))
        self._line_auto_var = tk.BooleanVar(value=bool(farm_settings["line_auto"]))
        self._farm_death_line_switch_var = tk.BooleanVar(value=farm_settings["death_line_switch"])
        self.session.set_farm_death_line_switch(self._farm_death_line_switch_var.get())
        self._line_interval_var = tk.StringVar(
            value=f"{farm_settings['line_interval_min']:g}")
        self._line_max_var = tk.StringVar(value=str(farm_settings["line_max"]))
        self._farm_meditate_var = tk.BooleanVar(value=bool(farm_settings["auto_meditate"]))
        self._farm_encounter_mining_var = tk.BooleanVar(value=farm_settings["encounter_mining"])
        self.session.set_farm_encounter_mining(self._farm_encounter_mining_var.get())
        setter = getattr(self.session, "set_farm_meditation", None)
        if callable(setter):
            setter(self._farm_meditate_var.get())
        self._farm_last_hit_var = tk.BooleanVar(value=bool(farm_settings["last_hit"]))
        setter = getattr(self.session, "set_farm_last_hit", None)
        if callable(setter):
            setter(self._farm_last_hit_var.get())
        self._farm_meditation_threshold_var = tk.StringVar(value=f"{farm_settings['meditation_threshold']:g}")
        setter = getattr(self.session, "set_farm_meditation_threshold", None)
        if callable(setter):
            setter(farm_settings["meditation_threshold"])
        self._farm_heal_var = tk.BooleanVar(value=farm_settings["auto_heal"])
        self._farm_heal_threshold_var = tk.StringVar(value=f"{farm_settings['heal_threshold']:g}")
        self.session.set_farm_heal(farm_settings["auto_heal"], farm_settings["heal_threshold"])
        self._guaji_place_var = tk.BooleanVar(value=bool(farm_settings["auto_place"]))
        self._guaji_place_delay_var = tk.StringVar(
            value=f"{farm_settings['place_delay']:g}"
        )
        self._guaji_place_keep_var = tk.StringVar(value=str(farm_settings["place_keep"]))
        self._guaji_reuse_var = tk.BooleanVar(
            value=bool(farm_settings["reuse_existing"])
        )
        maintenance = _load_maintenance_settings()
        self._maintenance_revive = tk.BooleanVar(value=bool(maintenance.get('revive', False)))
        self._maintenance_repair = tk.BooleanVar(value=bool(maintenance.get('repair', False)))
        self._maintenance_lock = tk.BooleanVar(value=bool(maintenance.get('lock', False)))
        self._maintenance_sell = tk.BooleanVar(value=bool(maintenance.get('sell', False)) if maintenance.get('sale_mode') == 'acquisition' else False)
        self._maintenance_sell_free = tk.StringVar(value=str(maintenance.get('sell_free', 10)))
        self._maintenance_sell_target = tk.StringVar(value=str(maintenance.get('sell_target', 20)))
        self._maintenance_percent = tk.StringVar(value=str(maintenance.get('repair_percent', 20)))
        self._maintenance_interval = tk.StringVar(value=str(maintenance.get('interval', 30)))
        self._maintenance_keep = tk.StringVar(value=str(maintenance.get(
            'keep', '攻击,攻击百分比,吸血,疾风,防御,生命,生命百分比')))
        self._maintenance_keep_names = tk.StringVar(value=str(maintenance.get('keep_names', '')))
        self._maintenance_qualities = {i: tk.BooleanVar(value=i in maintenance.get('keep_qualities', [])) for i in range(1, 11)}
        self._maintenance_status = tk.StringVar(value='未应用')

        self._x_var = tk.StringVar(value="0")
        self._y_var = tk.StringVar(value="0")
        self._z_var = tk.StringVar(value="0")
        self._preset_var = tk.StringVar(value="当前地图暂无预设点位")
        self._preset_status_var = tk.StringVar(value="预设点位：等待地图识别")
        self._flight_name_var = tk.StringVar(value="")
        self._flight_status_var = tk.StringVar(value="自定义飞行点：等待地图识别")
        self._camera_target_var = tk.StringVar(value="视高：等待初始化")
        self._camera_base_text = "--"
        self._speed_base_text = "--"

        self._build_ui()
        self._fit_window()
        self._bind_shortcuts()
        self.protocol("WM_DELETE_WINDOW", self.hide)
        self._chat_listener: subprocess.Popen | None = None
        self._presence_seen: dict[str, float] = {}
        self._presence_last_push: dict[str, float] = {}
        self._presence_close_since: dict[str, float] = {}
        self._presence_linger_sent: set[str] = set()
        self._presence_next_at = 0.0
        # 监测避让：提问文件游标 + 来人消失的起始时刻（5 秒迟滞才解除站街）。
        self._watch_alert_seen = 0.0
        self._presence_guard_missing_at = 0.0
        # 出现/停留推送附带截图：30 秒节流，避免频繁抓窗口拖慢游戏。
        self._presence_shot_at = 0.0
        self._listener_check_at = 0.0
        # 微信指令开启挂机/副本时记下的道具基线（任务名 → {baseline, started}）。
        self._wechat_loot: dict[str, dict[str, Any]] = {}
        # 微信手动统计：发“开始统计”拍背包镜像，发“结束统计”回报变化和当前背包。
        self._wechat_manual_loot: dict[str, Any] | None = None
        self._clawbot_command_host = None
        self._start_clawbot_commands()
        self._start_chat_listener()
        self.after(100, self._poll_events)
        self.after(1000, self._poll_snapshot)

    # ── 显示/隐藏 ─────────────────────────────────────────────

    def _fit_window(self) -> None:
        """按当前 tab 的内容需求调整窗口，避免高 DPI 下底部卡片被裁切。

        高度只取当前选中页：ttk.Notebook 的请求高度是所有页面的最大值，
        直接用面板请求高度会让内容较少的「挂机」页被「设置」页撑出大片
        空白。宽度仍按所有页的最大值，避免切换 tab 时左右跳动。
        """
        width = PANEL_WIDTH
        height = PANEL_HEIGHT
        tabs = getattr(self, "_tabs", None)
        if tabs is not None:
            self.update_idletasks()
            width = max(width, self.winfo_reqwidth())
            pages = [tabs.nametowidget(tab) for tab in tabs.tabs()]
            tallest = max((page.winfo_reqheight() for page in pages), default=0)
            selected = tabs.nametowidget(tabs.select()) if tabs.select() else None
            page_height = selected.winfo_reqheight() if selected is not None else tallest
            task_tabs = getattr(self, "_task_tabs", None)
            if selected is getattr(self, "_tasks_page", None) and task_tabs is not None:
                children = [task_tabs.nametowidget(tab) for tab in task_tabs.tabs()]
                tallest_child = max((page.winfo_reqheight() for page in children), default=0)
                active_child = (task_tabs.nametowidget(task_tabs.select())
                                if task_tabs.select() else None)
                if active_child is not None:
                    page_height -= tallest_child - active_child.winfo_reqheight()
            chrome = max(0, tabs.winfo_reqheight() - tallest)
            outer = max(0, self.winfo_reqheight() - tabs.winfo_reqheight())
            height = max(height, page_height + chrome + outer)
        # 留几像素余量，避免不同 DPI 下页脚/边框被裁掉。
        self.geometry(f"{width + 4}x{height + 8}")

    def _on_page_tab_changed(self, event: Any) -> None:
        """切页后按新页面重新适配窗口高度。"""
        if event.widget in (getattr(self, "_tabs", None), getattr(self, "_task_tabs", None)):
            self.after_idle(self._fit_window)

    def show_panel(self) -> None:
        if not self.winfo_exists():
            return
        try:
            self._apply_header(self.session.snapshot())
        except Exception:
            pass
        self.deiconify()
        self.lift()
        self.focus_force()
        # 临时置顶约 300ms 后取消，不长期遮挡游戏
        self.attributes("-topmost", True)
        self.after(300, lambda: self.attributes("-topmost", False))

    def account_status(self) -> str:
        """Summarize active work for the account manager's status column."""
        active = []
        features = (
            ("自动任务", "_task_enabled", "_task_status_var"),
            ("范围挂机", "_range_farm_enabled", "_range_farm_status_var"),
            ("普通挂机", "_farm_enabled", "_farm_status_var"),
        )
        for label, enabled_attr, status_attr in features:
            if not getattr(self, enabled_attr, False):
                continue
            status_var = getattr(self, status_attr, None)
            try:
                detail = " ".join(str(status_var.get() or "").split())
            except (AttributeError, tk.TclError):
                detail = "运行中"
            for prefix in (f"{label}：", f"{label} "):
                if detail.startswith(prefix):
                    detail = detail[len(prefix):]
                    break
            active.append(f"{label} {detail or '运行中'}")
        if getattr(self, "_dungeon_active", False) or getattr(self, "_dungeon_pending", False):
            active.append("副本启动中" if getattr(self, "_dungeon_pending", False)
                          else "副本运行中")
        return "；".join(active) if active else "脚本已启动 · 空闲"

    def hide(self) -> None:
        if self.winfo_exists():
            self.withdraw()

    def destroy(self) -> None:
        self._stop_chat_listener()
        self._clawbot_stop_chat_loop()
        command_host = getattr(self, "_clawbot_command_host", None)
        if command_host is not None:
            # 面板关掉后必须停掉拉取线程，否则旧面板会和新面板一起抢同一个游标，
            # 表现就是同一条指令被执行多次、旧消息被反复读出来。
            command_host.stop()
            self._clawbot_command_host = None
        super().destroy()

    def is_visible(self) -> bool:
        try:
            return bool(self.winfo_exists() and self.winfo_viewable())
        except tk.TclError:
            return False

    def place_at(self, x: int, y: int) -> None:
        if self.winfo_exists():
            self.geometry(f"+{int(x)}+{int(y)}")

    # ── 供宿主/快捷键读取的当前值（须在主线程调用）───────────

    def forward_distance(self) -> float:
        try:
            value = float(self._forward_var.get().strip())
        except (ValueError, tk.TclError):
            return FORWARD_DEFAULT
        return value if 0.5 <= value <= 50.0 else FORWARD_DEFAULT

    def speed_value(self) -> float:
        try:
            return round(float(self._speed_slider.get()) * 2) / 2
        except (ValueError, tk.TclError):
            return SPEED_DEFAULT

    # ── 面板前台快捷键 ───────────────────────────────────────

    def _bind_shortcuts(self) -> None:
        self._range_farm_key_down: int | None = None
        self.bind("<KeyPress>", self._on_panel_keypress)
        self.bind("<KeyRelease>", self._on_panel_keyrelease)
        self.bind("<FocusOut>", self._on_panel_focus_out, add="+")

    def _on_panel_keyrelease(self, event: Any) -> None:
        if event.keycode == self._range_farm_key_down:
            self._range_farm_key_down = None

    def _on_panel_focus_out(self, event: Any) -> None:
        if event.widget is self:
            self._range_farm_key_down = None

    def _editing_input(self) -> bool:
        focus = self.focus_get()
        return isinstance(focus, (ttk.Entry, tk.Entry, ttk.Combobox, ttk.Spinbox,
                                  tk.Spinbox, tk.Listbox, tk.Text))

    def _on_panel_keypress(self, event: Any) -> str | None:
        if self._editing_input() or self._hotkey_hook is None:
            return None
        from app.core.hotkey_config import parse
        state = int(getattr(event, "state", 0))
        mods = tuple(name for name, bit in (("CTRL", 0x0004), ("ALT", 0x0008), ("SHIFT", 0x0001)) if state & bit)
        vk = int(getattr(event, "keycode", 0))
        bindings = self._hotkey_hook.bindings()
        if parse(bindings["range_farm"]) == (vk, mods):
            if self._range_farm_key_down != vk:
                self._range_farm_key_down = vk
                self.toggle_range_farm_shortcut()
            return "break"
        for action, callback in (("forward", self._shortcut_forward), ("speed", self._shortcut_speed_toggle)):
            if parse(bindings[action]) == (vk, mods):
                return callback(event)
        return None

    def _shortcut_forward(self, _event: Any = None) -> str | None:
        try:
            self.session.teleport_forward(self.forward_distance())
        except Exception as exc:
            messagebox.showerror("向前传送", str(exc))
        return "break"

    def _shortcut_speed_toggle(self, _event: Any = None) -> str | None:
        self.toggle_speed()
        return "break"

    def toggle_speed(self) -> None:
        """速度开关：未设置→应用当前档位；已设置→恢复原始。"""
        try:
            snapshot = self.session.snapshot()
        except Exception:
            return
        if snapshot is None:
            return
        try:
            if snapshot.speed_target is not None:
                self.session.reset_speed()
            else:
                self.session.set_speed(self.speed_value())
        except Exception as exc:
            messagebox.showerror("速度开关", str(exc))

    # ── 大地图双击瞬移 ────────────────────────────────────────

    def bigmap_enabled(self) -> bool:
        """双击飞行开关状态（宿主鼠标钩子读取）。"""
        try:
            return bool(self._bigmap_var.get())
        except tk.TclError:
            return False

    def walk_click_enabled(self) -> bool:
        """双击寻路开关状态（宿主鼠标钩子读取）。"""
        try:
            return bool(self._walk_click_var.get())
        except tk.TclError:
            return False

    def bigmap_click_mode(self) -> str:
        """大地图连击模式：``walk`` 双击寻路 / ``fly`` 双击飞行 / ``off``。"""
        if self.walk_click_enabled():
            return "walk"
        if self.bigmap_enabled():
            return "fly"
        return "off"

    def bigmap_set_status(self, text: str) -> None:
        try:
            self._bigmap_status_var.set(text)
        except tk.TclError:
            pass

    def _on_walk_click_toggle(self) -> None:
        enabled = self.walk_click_enabled()
        if enabled and self.bigmap_enabled():
            # 与双击飞行互斥：同一块地图上只保留一种连击行为。
            self._bigmap_var.set(False)
            self._on_bigmap_toggle()
        if not enabled:
            # 关掉双击寻路时不再继续走，避免角色被留在半路。
            try:
                self.session.stop_walk()
            except Exception:
                pass
        self.bigmap_set_status(
            "双击寻路：开（双击地图坐标开始寻路）" if enabled else "双击寻路：关"
        )
        if enabled:
            on_refresh = self._bigmap_refresh_cb
            if on_refresh is not None:
                try:
                    on_refresh()
                except Exception:
                    pass

    def _on_bigmap_toggle(self) -> None:
        enabled = self.bigmap_enabled()
        if enabled and self.walk_click_enabled():
            # 与双击寻路互斥：切到双击飞行时停止正在走的寻路。
            self._walk_click_var.set(False)
            try:
                self.session.stop_walk()
            except Exception:
                pass
        self.bigmap_set_status(
            "双击飞行：开（正在识别大地图…）" if enabled else "双击飞行：关"
        )
        on_toggle = self._bigmap_toggle_cb
        if on_toggle is not None:
            try:
                on_toggle(enabled)
            except Exception:
                pass

    def _stop_walk(self) -> None:
        """停止双击寻路（后台线程会在下一轮循环退出并释放寻路锁）。"""
        try:
            self.session.stop_walk()
        except Exception as exc:  # noqa: BLE001 — UI 回调不能抛异常
            disk_log_exception("停止寻路", exc)

    def _on_bigmap_annotations(self, *, categories: tuple[str, ...] | None = None,
                               clear: bool = False) -> None:
        try:
            self.session.annotate_bigmap(categories=categories, clear=clear)
        except (RuntimeError, ValueError) as exc:
            self.bigmap_set_status(str(exc))
            return
        if clear:
            status = "正在清除采集点标注…"
        else:
            labels = {item[0]: item[1] for item in BIGMAP_ANNOTATION_CHOICES if item is not None}
            label = labels.get(categories[0], "采集点") if categories else "采集点"
            status = f"正在标注：{label}…"
        self.bigmap_set_status(status)

    def _show_bigmap_annotation_menu(self) -> None:
        menu = self._bigmap_annotation_menu
        button = self._bigmap_annotate_btn
        menu.update_idletasks()
        x = min(button.winfo_rootx(),
                max(0, menu.winfo_screenwidth() - menu.winfo_reqwidth() - 8))
        y = min(button.winfo_rooty() + button.winfo_height(),
                max(0, menu.winfo_screenheight() - menu.winfo_reqheight() - 8))
        try:
            menu.tk_popup(max(0, x), max(0, y))
        finally:
            menu.grab_release()

    def _on_bigmap_refresh(self) -> None:
        """重新识别大地图组件（切图或重开大地图后使用）。"""
        self.bigmap_set_status("正在识别大地图组件…")
        on_refresh = self._bigmap_refresh_cb
        if on_refresh is not None:
            try:
                on_refresh()
            except Exception:
                pass

    # ── UI 构建 ───────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = ttk.Frame(self, padding=8)
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)

        self._build_header(root)

        tabs = ttk.Notebook(root, width=TAB_MIN_WIDTH)
        tabs.grid(row=1, column=0, sticky="nsew")
        tabs.bind("<<NotebookTabChanged>>", self._on_page_tab_changed, add="+")
        self._tabs = tabs

        common = ttk.Frame(tabs, padding=8)
        tabs.add(common, text="常用")

        pk = ttk.Frame(tabs, padding=8)
        tabs.add(pk, text="PK辅助")
        pk.columnconfigure(0, weight=1)

        points = ttk.Frame(tabs, padding=8)
        tabs.add(points, text="飞行点")
        points.columnconfigure(0, weight=1)
        points.rowconfigure(2, weight=1)

        tasks = ttk.Frame(tabs, padding=8)
        tabs.add(tasks, text="任务")
        tasks.columnconfigure(0, weight=1)
        tasks.rowconfigure(0, weight=1)
        task_tabs = ttk.Notebook(tasks)
        task_tabs.grid(row=0, column=0, sticky="nsew")
        task_tabs.bind("<<NotebookTabChanged>>", self._on_page_tab_changed, add="+")
        self._tasks_page = tasks
        self._task_tabs = task_tabs

        farm = ttk.Frame(task_tabs, padding=8)
        farm.columnconfigure(0, weight=1, uniform="farm")
        farm.columnconfigure(1, weight=1, uniform="farm")
        farm.rowconfigure(1, weight=1)

        dungeon = ttk.Frame(task_tabs, padding=8)
        dungeon.columnconfigure(0, weight=1)
        dungeon.rowconfigure(1, weight=1)

        auto_deal = ttk.Frame(task_tabs, padding=8)
        auto_deal.columnconfigure(0, weight=1)
        auto_deal.rowconfigure(1, weight=1)

        settings = ttk.Frame(tabs, padding=6)
        tabs.add(settings, text="设置")
        settings.columnconfigure(0, weight=1)
        settings.rowconfigure(1, weight=1)
        if self._version_label:
            version_row = ttk.Frame(settings, padding=(2, 0, 2, 6))
            version_row.grid(row=0, column=0, sticky="ew")
            ttk.Label(version_row, text=self._version_label).pack(side="left")
            ttk.Button(version_row, text="检查更新…", command=self._on_check_updates,
                       state="normal" if self._on_check_updates else "disabled").pack(side="right")
        settings_tabs = ttk.Notebook(settings)
        settings_tabs.grid(row=1, column=0, sticky="nsew")
        hotkeys = ttk.Frame(settings_tabs, padding=8)
        settings_tabs.add(hotkeys, text="快捷键设置")
        self._build_hotkey_settings(hotkeys)
        clawbot = ttk.Frame(settings_tabs, padding=8)
        settings_tabs.add(clawbot, text="ClawBot 通知")
        self._build_clawbot_settings(clawbot)
        local_fashion = ttk.Frame(settings_tabs, padding=8)
        settings_tabs.add(local_fashion, text="本地时装")
        self._build_local_fashion_settings(local_fashion)
        self._settings_page = settings
        self._hotkeys_page = hotkeys
        self._settings_tabs = settings_tabs
        tabs.bind("<<NotebookTabChanged>>", self._on_settings_tab_changed, add="+")
        settings_tabs.bind("<<NotebookTabChanged>>", self._on_settings_tab_changed, add="+")

        log = ttk.Frame(tabs, padding=(8, 8, 8, 0))
        tabs.add(log, text="日志")
        log.columnconfigure(0, weight=1)
        log.rowconfigure(0, weight=1)

        self._build_pk_card(pk)
        self._build_common_page(common)
        self._build_flight_card(points)
        self._build_farm_settings_card(farm)
        self._build_farm_card(farm)
        self._build_range_farm_card(farm)
        self._apply_maintenance(show_error=False)
        daily = ttk.Frame(task_tabs, padding=8)
        mainline = ttk.Frame(task_tabs, padding=8)
        task_tabs.add(daily, text="每日任务")
        task_tabs.add(mainline, text="主线任务")
        remote = ttk.Frame(task_tabs, padding=8)
        task_tabs.add(remote, text="远程操作")
        task_tabs.add(farm, text="挂机")
        task_tabs.add(dungeon, text="副本")
        mining = ttk.Frame(task_tabs, padding=8)
        task_tabs.add(mining, text="野矿")
        task_tabs.add(auto_deal, text="自动交易")
        self._build_auto_deal_card(auto_deal)
        self._build_mining_card(mining)
        remote.columnconfigure(0, weight=1)
        remote.rowconfigure(0, weight=1)
        self._build_remote_operations(remote)
        daily.columnconfigure(0, weight=1)
        mainline.columnconfigure(0, weight=1)
        mainline.rowconfigure(1, weight=1)
        self._build_daily_task_card(daily)
        self._build_task_card(mainline)
        self._build_dungeon_card(dungeon)
        self._build_log_card(log)
        self._build_footer(root)

    def _build_hotkey_settings(self, parent: tk.Misc) -> None:
        from app.core.hotkey_config import LABELS, defaults
        values = self._hotkey_hook.bindings() if self._hotkey_hook else defaults()
        self._hotkey_vars = {}
        ttk.Label(parent, text="动作").grid(row=0, column=0, sticky="w", padx=(0, 20))
        ttk.Label(parent, text="按键组合").grid(row=0, column=1, sticky="w")
        for row, (action, label) in enumerate(LABELS.items(), 1):
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=3)
            variable = tk.StringVar(value=values[action])
            self._hotkey_vars[action] = variable
            entry = ttk.Entry(parent, textvariable=variable, width=20, state="readonly")
            entry.grid(row=row, column=1, sticky="w", pady=3)
            entry.bind("<KeyPress>", lambda event, action=action: self._capture_hotkey(event, action))
        buttons = ttk.Frame(parent)
        buttons.grid(row=len(LABELS) + 1, column=0, columnspan=2, sticky="w", pady=8)
        ttk.Button(buttons, text="保存并生效", command=self._save_hotkeys).pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="恢复默认", command=self._default_hotkeys).pack(side="left")
        ttk.Label(parent, text="点击对应输入框，再按下快捷键；保存后生效，快捷键不能重复。",
                  wraplength=600).grid(row=len(LABELS) + 2, column=0, columnspan=2, sticky="w")

    def _scrollable_frame(self, parent: tk.Misc) -> tuple[tk.Frame, tk.Canvas]:
        """给设置页套一个纵向滚动容器，返回放内容的 frame 和画布。"""
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        canvas = tk.Canvas(parent, highlightthickness=0, borderwidth=0)
        bar = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        canvas.grid(row=0, column=0, sticky="nsew")
        bar.grid(row=0, column=1, sticky="ns")
        canvas.configure(yscrollcommand=bar.set)
        inner = ttk.Frame(canvas)
        window = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda event: canvas.itemconfigure(window, width=event.width))
        return inner, canvas

    def _bind_wheel(self, root: tk.Misc, canvas: tk.Canvas) -> None:
        """鼠标在滚动区任意子控件上都能滚动。"""
        def on_wheel(event: Any) -> str:
            canvas.yview_scroll(-int(event.delta / 120), "units")
            return "break"

        def walk(widget: tk.Misc) -> None:
            widget.bind("<MouseWheel>", on_wheel, add="+")
            for child in widget.winfo_children():
                walk(child)

        walk(root)

    def _build_clawbot_settings(self, parent: tk.Misc) -> None:
        from tools import clawbot
        parent, canvas = self._scrollable_frame(parent)
        parent.columnconfigure(0, weight=1)
        card = ttk.LabelFrame(parent, text="微信 ClawBot 通知", padding=10)
        card.grid(row=0, column=0, sticky="new")
        card.columnconfigure(1, weight=1)
        self._clawbot_binding = clawbot.load_binding()
        self._clawbot_status_var = tk.StringVar(value="未绑定")
        self._clawbot_qr_var = tk.StringVar(value="")
        self._clawbot_qr_image = None

        ttk.Label(card, text="状态").grid(row=0, column=0, sticky="nw")
        ttk.Label(card, textvariable=self._clawbot_status_var, wraplength=600).grid(
            row=0, column=1, sticky="w", padx=8)
        self._clawbot_qr_label = ttk.Label(card, textvariable=self._clawbot_qr_var,
                                           wraplength=600)
        self._clawbot_qr_label.grid(row=1, column=0, columnspan=2, sticky="w", pady=6)
        buttons = ttk.Frame(card)
        buttons.grid(row=2, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Button(buttons, text="扫码绑定", command=self._clawbot_start_login).pack(
            side="left", padx=(0, 8))
        ttk.Button(buttons, text="我已发消息，获取推送凭证",
                   command=self._clawbot_fetch_credentials).pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="测试推送", command=self._clawbot_test_push).pack(
            side="left", padx=(0, 8))
        ttk.Button(buttons, text="解除绑定", command=self._clawbot_unbind).pack(side="left")
        self._clawbot_notify_var = tk.BooleanVar(
            value=bool(self._clawbot_binding.get("notify_enabled", True)))
        ttk.Checkbutton(card, text="异常数据自动推送到 ClawBot",
                        variable=self._clawbot_notify_var,
                        command=self._clawbot_toggle_notify).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self._clawbot_alert_var = tk.BooleanVar(
            value=bool(self._clawbot_binding.get("alert_on_anomaly", True)))
        ttk.Checkbutton(card, text="识别到异常巡察且挂机运行时置顶游戏窗口并播放警示音",
                        variable=self._clawbot_alert_var,
                        command=self._clawbot_toggle_alert).grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(2, 0))
        watch_row = ttk.Frame(card)
        watch_row.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        watch_row.columnconfigure(1, weight=1)
        ttk.Label(watch_row, text="异常判定名单").grid(row=0, column=0, sticky="w")
        self._clawbot_watch_var = tk.StringVar(
            value="，".join(self._clawbot_binding.get("watch_names") or []))
        watch_entry = ttk.Entry(watch_row, textvariable=self._clawbot_watch_var)
        watch_entry.grid(row=0, column=1, sticky="ew", padx=8)
        watch_entry.bind("<FocusOut>", lambda _event: self._clawbot_save_watch_names())
        watch_entry.bind("<Return>", lambda _event: self._clawbot_save_watch_names())
        ttk.Button(watch_row, text="+", width=3,
                   command=self._clawbot_add_selected_watch).grid(row=0, column=2, sticky="e")
        ttk.Label(watch_row, text="按逗号分隔；+ 添加当前选中玩家；名单中的名字在附近等频道发言时会推送到 ClawBot。",
                  wraplength=620, foreground="#666").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(2, 0))
        self._clawbot_autolisten_var = tk.BooleanVar(
            value=bool(self._clawbot_binding.get("auto_listen", True)))
        ttk.Checkbutton(card, text="面板启动时自动开启聊天监听（异常/答题/私聊推送）",
                        variable=self._clawbot_autolisten_var,
                        command=self._clawbot_toggle_auto_listen).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(2, 0))
        self._clawbot_private_notify_var = tk.BooleanVar(
            value=bool(self._clawbot_binding.get("private_notify_enabled", True)))
        ttk.Checkbutton(card, text="普通私聊消息也推送到 ClawBot",
                        variable=self._clawbot_private_notify_var,
                        command=self._clawbot_toggle_private_notify).grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(2, 0))
        self._clawbot_watch_guard_var = tk.BooleanVar(
            value=bool(self._clawbot_binding.get("watch_guard_enabled", True)))
        ttk.Checkbutton(card, text="名单/内置监测的人靠近时站街，被提问时停手（距离=远程攻击距离）",
                        variable=self._clawbot_watch_guard_var,
                        command=self._clawbot_toggle_watch_guard).grid(
            row=8, column=0, columnspan=2, sticky="w", pady=(2, 0))
        guard_row = ttk.Frame(card)
        guard_row.grid(row=9, column=0, columnspan=2, sticky="w", pady=(2, 0))
        ttk.Button(guard_row, text="恢复", command=self._resume_watch_guard).pack(side="left")
        self._watch_guard_status_var = tk.StringVar(value="")
        ttk.Label(guard_row, textvariable=self._watch_guard_status_var,
                  foreground="#666").pack(side="left", padx=(8, 0))
        self._clawbot_watch_shot_var = tk.BooleanVar(
            value=bool(self._clawbot_binding.get("watch_screenshot_enabled", True)))
        if verbose_diagnostics():
            ttk.Checkbutton(card, text="名单异常/出现推送时附带游戏截图（30 秒最多一张）",
                            variable=self._clawbot_watch_shot_var,
                            command=self._clawbot_toggle_watch_screenshot).grid(
                row=10, column=0, columnspan=2, sticky="w", pady=(2, 0))
        else:
            ttk.Label(card, text="微信通知只发送文字").grid(
                row=10, column=0, columnspan=2, sticky="w", pady=(2, 0))
        answer_row = ttk.Frame(card)
        answer_row.grid(row=11, column=0, columnspan=2, sticky="w", pady=(2, 0))
        ttk.Label(answer_row, text="答题无人回复时自动作答（秒）").pack(side="left")
        self._clawbot_answer_delay_var = tk.StringVar(
            value=str(self._clawbot_binding.get("auto_answer_delay_seconds", 5)))
        answer_spin = ttk.Spinbox(answer_row, from_=0, to=120, width=5,
                                  textvariable=self._clawbot_answer_delay_var,
                                  command=self._clawbot_save_answer_delay)
        answer_spin.pack(side="left", padx=(6, 0))
        answer_spin.bind("<FocusOut>", lambda _event: self._clawbot_save_answer_delay())
        answer_spin.bind("<Return>", lambda _event: self._clawbot_save_answer_delay())
        ttk.Label(answer_row, text="0=关闭，只自动回复算式结果",
                  foreground="#666").pack(side="left", padx=(8, 0))
        from tools import llm_decision
        self._clawbot_model_var = tk.BooleanVar(
            value=bool(llm_decision.load_settings().get("decision_enabled", True)))
        ttk.Checkbutton(card, text="启用本地决策模型（llama.cpp，按需下载）",
                        variable=self._clawbot_model_var,
                        command=self._clawbot_toggle_model).grid(
            row=12, column=0, columnspan=2, sticky="w", pady=(2, 0))
        self._clawbot_model_status_var = tk.StringVar(value="")
        self._clawbot_model_labels: dict[str, str] = {}
        model_row = ttk.Frame(card)
        model_row.grid(row=13, column=0, columnspan=2, sticky="w", pady=(2, 0))
        self._clawbot_model_choice = tk.StringVar(value="")
        self._clawbot_model_combo = ttk.Combobox(
            model_row, textvariable=self._clawbot_model_choice,
            state="readonly", width=30)
        self._clawbot_model_combo.pack(side="left")
        self._clawbot_model_combo.bind("<<ComboboxSelected>>",
                                       self._clawbot_change_model)
        self._clawbot_model_download_button = ttk.Button(
            model_row, text="补下载模型", command=self._clawbot_download_model)
        self._clawbot_model_download_button.pack(side="left", padx=(8, 0))
        ttk.Label(card, textvariable=self._clawbot_model_status_var, wraplength=600,
                  foreground="#666").grid(row=14, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self._clawbot_model_progress = ttk.Progressbar(card, length=320, maximum=100)
        self._clawbot_model_progress.grid(row=15, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self._clawbot_model_progress.grid_remove()
        self._clawbot_model_downloading = False
        self._clawbot_command_var = tk.BooleanVar(
            value=bool(self._clawbot_binding.get("command_enabled", True)))
        ttk.Checkbutton(card, text="允许微信指令控制（状态/开关挂机、任务）",
                        variable=self._clawbot_command_var,
                        command=self._clawbot_toggle_command).grid(
            row=16, column=0, columnspan=2, sticky="w", pady=(2, 0))
        ttk.Label(card, text="绑定后请在微信给机器人发一条任意消息，再点“我已发消息，获取推送凭证”；"
                             "监听脚本随面板自动启停，日志见 runtime/reports。",
                  wraplength=620, foreground="#666").grid(
            row=17, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self._clawbot_refresh_status()
        self._clawbot_refresh_model_status()
        self._bind_wheel(parent, canvas)

    def _clawbot_refresh_status(self) -> None:
        from tools import clawbot
        binding = clawbot.load_binding()
        self._clawbot_binding = binding
        if hasattr(self, "_clawbot_notify_var"):
            self._clawbot_notify_var.set(bool(binding.get("notify_enabled", True)))
        if hasattr(self, "_clawbot_alert_var"):
            self._clawbot_alert_var.set(bool(binding.get("alert_on_anomaly", True)))
        if hasattr(self, "_clawbot_watch_var"):
            self._clawbot_watch_var.set("，".join(binding.get("watch_names") or []))
        if hasattr(self, "_clawbot_autolisten_var"):
            self._clawbot_autolisten_var.set(bool(binding.get("auto_listen", True)))
        if hasattr(self, "_clawbot_private_notify_var"):
            self._clawbot_private_notify_var.set(
                bool(binding.get("private_notify_enabled", True)))
        if hasattr(self, "_clawbot_watch_guard_var"):
            self._clawbot_watch_guard_var.set(bool(binding.get("watch_guard_enabled", True)))
        if hasattr(self, "_clawbot_watch_shot_var"):
            self._clawbot_watch_shot_var.set(
                bool(binding.get("watch_screenshot_enabled", True)))
        if hasattr(self, "_clawbot_answer_delay_var"):
            self._clawbot_answer_delay_var.set(
                str(binding.get("auto_answer_delay_seconds", 5)))
        if hasattr(self, "_clawbot_model_var"):
            from tools import llm_decision
            self._clawbot_model_var.set(
                bool(llm_decision.load_settings().get("decision_enabled", True)))
        if hasattr(self, "_clawbot_command_var"):
            self._clawbot_command_var.set(bool(binding.get("command_enabled", True)))
        if not binding.get("bot_token"):
            self._clawbot_status_var.set("未绑定")
        elif binding.get("context_token"):
            user = str(binding.get("push_user_id") or "")
            masked = f"{user[:4]}***{user[-4:]}" if len(user) > 8 else user
            self._clawbot_status_var.set(f"已绑定，推送凭证就绪（会话 {masked}）")
        else:
            self._clawbot_status_var.set(
                "已绑定，还没有入站消息凭证：请给机器人发消息后点“我已发消息”")

    def _clawbot_start_login(self) -> None:
        self._clawbot_status_var.set("正在获取扫码二维码…")
        threading.Thread(target=self._clawbot_start_login_worker, daemon=True,
                         name=f"clawbot-login-{self.session.pid}").start()

    def _clawbot_start_login_worker(self) -> None:
        from tools import clawbot
        try:
            login = clawbot.start_login()
        except Exception as exc:  # noqa: BLE001
            self.after(0, lambda error=exc: self._clawbot_status_var.set(
                f"获取二维码失败：{error}"))
            return
        self.after(0, self._clawbot_show_login, login)

    def _clawbot_show_login(self, login: dict) -> None:
        self._clawbot_status_var.set("请用微信扫描二维码，并在手机上确认绑定")
        content = str(login.get("qrcode_img_content") or "")
        self._clawbot_qr_image = None
        self._clawbot_qr_label.configure(image="")
        self._clawbot_qr_var.set(content)
        image = None
        try:
            import qrcode
            image = qrcode.make(content).convert("RGB")
        except Exception:  # noqa: BLE001
            image = None
        if image is None and content.startswith(("http://", "https://")):
            try:
                import io
                import urllib.request
                from PIL import Image
                raw = urllib.request.urlopen(content, timeout=10).read()
                image = Image.open(io.BytesIO(raw)).convert("RGB")
            except Exception:  # noqa: BLE001
                image = None
        if image is not None:
            try:
                from PIL import ImageTk
                image.thumbnail((180, 180))
                photo = ImageTk.PhotoImage(image)
                self._clawbot_qr_image = photo
                self._clawbot_qr_var.set("")
                self._clawbot_qr_label.configure(image=photo)
            except Exception:  # noqa: BLE001
                self._clawbot_qr_var.set(f"二维码内容：{content}")
        threading.Thread(target=self._clawbot_poll_login_worker, args=(login,), daemon=True,
                         name=f"clawbot-poll-{self.session.pid}").start()

    def _clawbot_poll_login_worker(self, login: dict) -> None:
        from tools import clawbot
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            time.sleep(2)
            try:
                status = clawbot.poll_login(login["qrcode"], login.get("base_url"))
            except Exception as exc:  # noqa: BLE001
                self.after(0, lambda error=exc: self._clawbot_status_var.set(
                    f"扫码状态读取失败：{error}"))
                continue
            state = str(status.get("status") or "")
            if state == "scaned":
                self.after(0, lambda: self._clawbot_status_var.set("已扫码，请在微信中确认…"))
            elif state == "expired":
                self.after(0, lambda: self._clawbot_status_var.set(
                    "二维码已过期，请重新点击扫码绑定"))
                return
            elif state == "confirmed":
                try:
                    binding = clawbot.confirm_binding(status, login.get("base_url"))
                except Exception as exc:  # noqa: BLE001
                    self.after(0, lambda error=exc: self._clawbot_status_var.set(
                        f"保存绑定失败：{error}"))
                    return
                self.after(0, self._clawbot_bound, binding)
                return
        self.after(0, lambda: self._clawbot_status_var.set("等待扫码超时，请重新点击扫码绑定"))

    def _clawbot_bound(self, binding: dict) -> None:
        self._clawbot_binding = binding
        self._clawbot_qr_var.set("")
        self._clawbot_qr_label.configure(image="")
        self._clawbot_qr_image = None
        self._clawbot_refresh_status()
        self._clawbot_status_var.set(
            "绑定成功。请在微信给机器人发一条任意消息，然后点“我已发消息，获取推送凭证”。")

    def _clawbot_fetch_credentials(self) -> None:
        from tools import clawbot
        binding = clawbot.load_binding()
        if not binding.get("bot_token"):
            messagebox.showinfo("ClawBot", "请先扫码绑定")
            return
        self._clawbot_status_var.set("正在等待机器人消息（最多 40 秒）…请先在微信给机器人发消息")
        threading.Thread(target=self._clawbot_fetch_credentials_worker, daemon=True,
                         name=f"clawbot-credentials-{self.session.pid}").start()

    def _clawbot_fetch_credentials_worker(self) -> None:
        from tools import clawbot
        try:
            binding = clawbot.fetch_updates(timeout=35)
        except Exception as exc:  # noqa: BLE001
            self.after(0, lambda error=exc: self._clawbot_status_var.set(
                f"获取推送凭证失败：{error}"))
            return
        self.after(0, self._clawbot_credentials_ready, binding)

    def _clawbot_credentials_ready(self, binding: dict) -> None:
        self._clawbot_binding = binding
        self._clawbot_refresh_status()
        if not binding.get("context_token"):
            self._clawbot_status_var.set(
                "还没有收到机器人消息：请先在微信给机器人发一条消息，再点“我已发消息”")

    def _clawbot_test_push(self) -> None:
        pid = self.session.pid
        role = "角色读取中"
        try:
            role = self.session.snapshot().role_name or role
        except Exception:  # noqa: BLE001
            pass

        def worker() -> None:
            from tools import clawbot
            text = clawbot.format_notice("测试", role=role, body="ClawBot 通知已接通。")
            try:
                shot = None
                if verbose_diagnostics():
                    try:
                        from tools import clawbot_shot
                        shot = clawbot_shot.capture_shot(pid, tag="test")
                    except Exception:  # noqa: BLE001
                        shot = None
                if shot is not None:
                    clawbot.send_text_and_image(text, shot)
                else:
                    clawbot.send_text(text)
            except Exception as exc:  # noqa: BLE001
                self.after(0, lambda error=exc: messagebox.showerror(
                    "ClawBot 推送", str(error)))
                return
            self.after(0, lambda: messagebox.showinfo(
                "ClawBot 推送",
                "测试消息已发送（含截图）" if shot is not None else "测试消息已发送"))
        threading.Thread(target=worker, daemon=True,
                         name=f"clawbot-test-{pid}").start()

    def _clawbot_unbind(self) -> None:
        from tools import clawbot
        if not messagebox.askyesno("ClawBot", "确定解除扫码绑定？"):
            return
        clawbot.clear_binding()
        self._clawbot_qr_var.set("")
        self._clawbot_qr_label.configure(image="")
        self._clawbot_qr_image = None
        self._clawbot_refresh_status()

    def _clawbot_toggle_notify(self) -> None:
        from tools import clawbot
        binding = clawbot.load_binding()
        binding["notify_enabled"] = bool(self._clawbot_notify_var.get())
        clawbot.save_binding(binding)
        self._clawbot_binding = binding

    def _clawbot_toggle_alert(self) -> None:
        from tools import clawbot
        binding = clawbot.load_binding()
        binding["alert_on_anomaly"] = bool(self._clawbot_alert_var.get())
        clawbot.save_binding(binding)
        self._clawbot_binding = binding

    def _clawbot_watch_names(self) -> list[str]:
        """把输入框内容按中英文逗号/分号/换行拆成去重名单。"""
        raw = str(self._clawbot_watch_var.get() or "")
        parts = raw.replace("，", ",").replace("；", ",").replace(";", ",").replace("\n", ",")
        names: list[str] = []
        for part in parts.split(","):
            name = part.strip()
            if name and name not in names:
                names.append(name)
        return names

    def _clawbot_save_watch_names(self) -> None:
        from tools import clawbot
        binding = clawbot.load_binding()
        binding["watch_names"] = self._clawbot_watch_names()
        clawbot.save_binding(binding)
        self._clawbot_binding = binding

    def _clawbot_add_selected_watch(self) -> None:
        name = self.session.current_selected_player_name()
        if not name:
            messagebox.showinfo("异常判定名单", "当前没有选中的玩家")
            return
        names = self._clawbot_watch_names()
        if name in names:
            return
        names.append(name)
        self._clawbot_watch_var.set("，".join(names))
        self._clawbot_save_watch_names()

    def _clawbot_toggle_auto_listen(self) -> None:
        from tools import clawbot
        binding = clawbot.load_binding()
        enabled = bool(self._clawbot_autolisten_var.get())
        binding["auto_listen"] = enabled
        clawbot.save_binding(binding)
        self._clawbot_binding = binding
        if enabled:
            self._start_chat_listener()
        else:
            self._stop_chat_listener()

    def _chat_listener_running(self) -> bool:
        """全局共享监听是否已在运行（锁文件中 PID 存活且确实是监听脚本）。"""
        path = (local_root(Path(__file__).resolve().parents[2]) / "runtime" / "reports"
                / "chat_listen.lock")
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return False
        try:
            import psutil
            if not psutil.pid_exists(pid):
                return False
            return "chat_listen" in " ".join(psutil.Process(pid).cmdline())
        except Exception:  # noqa: BLE001
            return False

    def _start_chat_listener(self) -> None:
        """只启动一个全局共享监听；多开时由它统一监听所有实例。"""
        from tools import clawbot
        if not clawbot.load_binding().get("auto_listen", True):
            self._stop_chat_listener()
            return
        proc = self._chat_listener
        if proc is not None and proc.poll() is None:
            return
        if self._chat_listener_running():
            return
        from app.core.chat_listener import listener_command, listener_log_path

        root = Path(__file__).resolve().parents[2]
        try:
            self._chat_listener = subprocess.Popen(
                listener_command(root),
                cwd=str(root), stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                creationflags=0x08000000 if os.name == "nt" else 0,
            )
            disk_log("聊天监听", f"已启动共享监听进程 PID {self._chat_listener.pid}，日志：{listener_log_path(root)}")
        except OSError as exc:
            disk_log_exception("聊天监听", exc)
            self._chat_listener = None

    def _stop_chat_listener(self) -> None:
        proc = getattr(self, "_chat_listener", None)
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
        except OSError:
            pass
        self._chat_listener = None

    def _clawbot_toggle_private_notify(self) -> None:
        from tools import clawbot
        binding = clawbot.load_binding()
        binding["private_notify_enabled"] = bool(self._clawbot_private_notify_var.get())
        clawbot.save_binding(binding)
        self._clawbot_binding = binding

    def _clawbot_save_answer_delay(self) -> None:
        """保存自动答题等待秒数；0 表示关闭自动作答。"""
        from tools import clawbot
        try:
            value = float(str(self._clawbot_answer_delay_var.get() or 0).strip())
        except ValueError:
            value = 5.0
        value = min(120.0, max(0.0, value))
        text = str(int(value)) if value == int(value) else f"{value:g}"
        self._clawbot_answer_delay_var.set(text)
        binding = clawbot.load_binding()
        binding["auto_answer_delay_seconds"] = value
        clawbot.save_binding(binding)
        self._clawbot_binding = binding

    def _clawbot_toggle_watch_screenshot(self) -> None:
        from tools import clawbot
        binding = clawbot.load_binding()
        binding["watch_screenshot_enabled"] = bool(self._clawbot_watch_shot_var.get())
        clawbot.save_binding(binding)
        self._clawbot_binding = binding

    def _clawbot_toggle_watch_guard(self) -> None:
        from tools import clawbot
        binding = clawbot.load_binding()
        binding["watch_guard_enabled"] = bool(self._clawbot_watch_guard_var.get())
        clawbot.save_binding(binding)
        self._clawbot_binding = binding
        if not binding["watch_guard_enabled"]:
            self.session.clear_watch_guard(reason="已关闭监测避让")
            self._watch_guard_status_var.set("")

    def _resume_watch_guard(self) -> None:
        self.session.clear_watch_guard(reason="面板手动恢复")
        # 同一条提问不要立刻又触发停手。
        self._watch_alert_seen = time.time()
        self._watch_guard_status_var.set(self.session.watch_guard_text())

    def _clawbot_resume_watch_guard(self) -> str:
        changed = self.session.clear_watch_guard(reason="微信恢复")
        self._watch_alert_seen = time.time()
        return "已解除监测避让，恢复挂机" if changed else "当前没有监测避让"

    def _clawbot_toggle_model(self) -> None:
        from tools import llm_decision
        settings = llm_decision.load_settings()
        settings["decision_enabled"] = bool(self._clawbot_model_var.get())
        llm_decision.save_settings(settings)
        self._clawbot_refresh_model_status()

    def _start_clawbot_commands(self) -> None:
        from tools import clawbot
        binding = clawbot.load_binding()
        if not binding.get("bot_token") or not binding.get("command_enabled", True):
            return
        try:
            import psutil
            # 记录助手进程 PID（不是游戏 PID）：多开或重开游戏后旧的游戏 PID
            # 会失效，之前按游戏 PID 判断会留下多个拉取线程同时抢消息。
            owner = int(binding.get("poll_pid") or 0)
            if owner and owner != os.getpid() and psutil.pid_exists(owner):
                return
        except Exception:  # noqa: BLE001
            pass
        binding.pop("command_pid", None)
        binding["poll_pid"] = os.getpid()
        clawbot.save_binding(binding)
        from app.core.clawbot_commands import CommandHost
        self._clawbot_command_host = CommandHost(self)
        self._clawbot_command_host.start()

    def _clawbot_toggle_command(self) -> None:
        from tools import clawbot
        binding = clawbot.load_binding()
        enabled = bool(self._clawbot_command_var.get())
        binding["command_enabled"] = enabled
        clawbot.save_binding(binding)
        if enabled:
            self._start_clawbot_commands()
        else:
            # 指令总开关是全局的：关掉时把各面板的拉取线程一起停。
            from app.core.clawbot_commands import stop_all_command_hosts
            stop_all_command_hosts()
            self._clawbot_command_host = None

    def _clawbot_execute_command(self, parsed: dict) -> str:
        tool = str(parsed.get("tool") or "")
        enabled = parsed.get("enabled")
        if tool in ("farm", "range_farm", "task", "dungeon"):
            # 没带开启/关闭词的说法不猜意图，避免“挂机什么情况”这类提问把挂机停掉。
            if enabled is None:
                return self._clawbot_switch_hint(tool)
        if tool == "status":
            return self._clawbot_status_text()
        if tool == "toggle_tasks":
            return self._clawbot_toggle_tasks(parsed)
        if tool == "status_all":
            return self._clawbot_instance_stats({"kind": "status"})
        if tool == "farm":
            return self._clawbot_tracked_switch(tool, bool(enabled),
                                               self._clawbot_set_farm)
        if tool == "range_farm":
            return self._clawbot_tracked_switch(tool, bool(enabled),
                                               self._clawbot_set_range_farm)
        if tool == "task":
            return self._clawbot_set_task(enabled)
        if tool == "dungeon":
            return self._clawbot_tracked_switch(tool, bool(enabled),
                                               self._clawbot_set_dungeon)
        if tool == "loot_stats":
            return self._clawbot_loot_stats()
        if tool == "dungeon_stats":
            return self._clawbot_dungeon_stats()
        if tool == "instance_stats":
            return self._clawbot_instance_stats(parsed)
        if tool == "bag_items":
            return self._clawbot_bag_items(parsed)
        if tool == "manual_loot":
            return self._clawbot_manual_loot(parsed)
        if tool == "auto_deal":
            return self._clawbot_auto_deal(parsed)
        if tool == "deal_history":
            return self._clawbot_deal_history()
        if tool == "schedule":
            return self._clawbot_set_schedule(parsed)
        if tool == "schedule_status":
            return self._clawbot_schedule_status()
        if tool == "watch_guard":
            return self._clawbot_resume_watch_guard()
        if tool == "send_chat":
            return self._clawbot_send_chat(parsed)
        return "未知指令"

    def _clawbot_toggle_tasks(self, parsed: dict) -> str:
        """一次开关多个任务。"""
        names = {"farm": "普通挂机", "range_farm": "范围挂机", "task": "自动任务",
                 "dungeon": "副本"}
        enabled = bool(parsed.get("enabled"))
        tasks = [task for task in dict.fromkeys(parsed.get("tasks") or [])
                 if task in names]
        if not tasks:
            return "没识别出要开关的任务"
        setters = {
            "farm": self._clawbot_set_farm,
            "range_farm": self._clawbot_set_range_farm,
            "task": self._clawbot_set_task,
            "dungeon": self._clawbot_set_dungeon,
        }
        lines: list[str] = []
        for task in tasks:
            try:
                lines.append(self._clawbot_tracked_switch(task, enabled,
                                                          setters[task]))
            except Exception as exc:  # noqa: BLE001
                lines.append(f"{names[task]}操作失败：{exc}")
        return "\n".join(lines)

    def _clawbot_switch_hint(self, tool: str) -> str:
        """开关类指令缺少开/关词时只提示，不按当前状态取反。"""
        names = {"farm": "普通挂机", "range_farm": "范围挂机",
                 "task": "自动任务", "dungeon": "副本"}
        flags = {"farm": self._farm_enabled, "range_farm": self._range_farm_enabled,
                 "task": self._task_enabled, "dungeon": self._dungeon_active}
        name = names.get(tool, tool)
        if flags.get(tool):
            return f"{name}正在运行，要停止请说“关闭{name}”，要查看请说“状态”"
        return f"{name}未开启，要开启请说“开启{name}”，要查看请说“状态”"

    def _clawbot_send_chat(self, parsed: dict) -> str:
        """执行模型/规则解析出的聊天发送指令，支持定时循环喊话。"""
        from tools.bag_acquisition import (CHAT_AREA, CHAT_NEAR, CHAT_PRIVATE,
                                           CHAT_TEAM)
        channels = {
            "near": (CHAT_NEAR, "附近"),
            "area": (CHAT_AREA, "区域"),
            "private": (CHAT_PRIVATE, "私聊"),
            "team": (CHAT_TEAM, "队伍"),
            "world": (1, "世界"),
            "guild": (2048, "帮派"),
            "horn": (4096, "喇叭"),
        }
        if parsed.get("stop"):
            if self._clawbot_stop_chat_loop():
                return "已停止循环发言"
            return "当前没有在循环发言"
        key = str(parsed.get("channel") or "").strip().lower()
        if key not in channels:
            return "发送失败：频道只支持附近、区域、世界、队伍、帮派、喇叭、私聊"
        channel, label = channels[key]
        text = str(parsed.get("text") or "").strip()
        to = str(parsed.get("to") or "").strip()
        if not text:
            return ("私聊用法：发私聊 对方名字 内容；回复私聊 内容（回复最近收到的私聊）"
                    if channel == CHAT_PRIVATE else "发送失败：消息内容为空")
        try:
            interval = float(parsed.get("interval_seconds") or 0)
        except (TypeError, ValueError):
            interval = 0.0
        interval = min(3600.0, max(0.0, interval))
        try:
            times = int(parsed.get("times") or 0)
        except (TypeError, ValueError):
            times = 0
        if interval >= 5:
            self._clawbot_start_chat_loop(channel, label, text, to, interval,
                                          max(0, times))
            span = (f"每 {interval:g} 秒" if interval < 60
                    else f"每 {interval / 60:g} 分钟")
            limit = f"，共 {times} 次" if times > 0 else ""
            return (f"已开始{span}在{label}发言：{text}{limit}"
                    f"（说“停止发言”结束）")
        try:
            result = self.session.send_chat(channel, text, to, timeout=3.0)
        except Exception as exc:  # noqa: BLE001
            return f"发送失败：{exc}"
        if channel == CHAT_PRIVATE:
            return f"已私聊 {result.get('target') or to}：{text}"
        return f"已在{label}发送：{text}"

    def _clawbot_stop_chat_loop(self) -> bool:
        """停止定时喊话线程；返回是否确实停掉了一个在跑的循环。"""
        state = getattr(self, "_chat_loop", None)
        if not state:
            return False
        self._chat_loop = None
        event = state.get("stop")
        if event is not None:
            event.set()
        thread = state.get("thread")
        return bool(thread is not None and thread.is_alive())

    def _clawbot_start_chat_loop(self, channel: int, label: str, text: str,
                                 to: str, interval: float, times: int) -> None:
        """按固定间隔重复发送，直到发够次数或用户喊停。"""
        self._clawbot_stop_chat_loop()
        event = threading.Event()
        state: dict[str, Any] = {"stop": event, "thread": None}
        self._chat_loop = state

        def worker() -> None:
            sent = 0
            while not event.is_set():
                try:
                    self.session.send_chat(channel, text, to, timeout=3.0)
                except Exception as exc:  # noqa: BLE001
                    disk_log_exception("ClawBot循环发言", exc)
                    return
                sent += 1
                if times > 0 and sent >= times:
                    return
                if event.wait(interval):
                    return

        thread = threading.Thread(target=worker, name=f"clawbot-chat-{label}",
                                  daemon=True)
        state["thread"] = thread
        thread.start()

    def _all_panels(self) -> list[Any]:
        host = getattr(self, "_host", None)
        if host is None:
            return []
        try:
            with host._panels_lock:
                return list(host._panels.values())
        except Exception:  # noqa: BLE001
            return []

    def _owner_label(self) -> str:
        """本实例的日志标识：游戏 PID 加当前角色名，多开时能分清是谁。"""
        try:
            role = str(self.session.snapshot().role_name or "").strip()
        except Exception:  # noqa: BLE001
            role = ""
        return f"PID {self.session.pid} {role}".strip()

    def _op_log(self, tag: str, message: str) -> None:
        """操作日志统一带本号 PID/角色，多个实例共用同一个日志文件也不混。"""
        if not verbose_diagnostics():
            return
        try:
            disk_operation_log(tag, f"{self._owner_label()}｜{message}")
        except Exception:  # noqa: BLE001
            pass

    def _clawbot_status_line(self, panel: Any) -> str:
        """把一个实例的状态压缩成一行，供多号汇总复用。"""
        snap = panel.session.snapshot()
        position = self._fmt_pos(snap.position) if snap.position is not None else "未知"
        return (f"PID {panel.session.pid} | 角色 {snap.role_name or '未知'} | "
                f"地图 {snap.map_name or '未知'} | 坐标 {position} | "
                f"普通挂机 {'开' if panel._farm_enabled else '关'} | "
                f"范围挂机 {'开' if panel._range_farm_enabled else '关'} | "
                f"任务 {'开' if panel._task_enabled else '关'} | "
                f"副本 {'开' if panel._dungeon_active else '关'}")

    def _clawbot_pick_panels(self, targets: list[str]) -> list[Any]:
        """按角色名或 PID 挑实例；targets 为空表示所有实例。"""
        panels = self._all_panels() or [self]
        if not targets:
            return panels
        selected: list[Any] = []
        for target in targets:
            best: Any = None
            for panel in panels:
                if panel in selected:
                    continue
                try:
                    snap = panel.session.snapshot()
                except Exception:  # noqa: BLE001
                    continue
                role = str(snap.role_name or "")
                if target == str(panel.session.pid) or (role and role == target):
                    best = panel
                    break
                if best is None and role and target in role:
                    best = panel
            if best is not None:
                selected.append(best)
        return selected

    def _clawbot_instance_stats(self, parsed: dict) -> str:
        """通用多实例统计：kind 取 dungeon/status，targets 为空表示所有号。"""
        kind = str(parsed.get("kind") or "status").strip().lower()
        if kind not in ("dungeon", "status"):
            kind = "status"
        raw_targets = parsed.get("targets") or []
        if isinstance(raw_targets, str):
            raw_targets = [raw_targets]
        targets = [str(item).strip() for item in raw_targets if str(item).strip()]
        panels = self._clawbot_pick_panels(targets)
        if not panels:
            if not targets:
                return "当前没有可用实例"
            known = []
            for panel in self._all_panels() or [self]:
                try:
                    role = panel.session.snapshot().role_name or ""
                except Exception:  # noqa: BLE001
                    role = ""
                known.append(role or f"PID {panel.session.pid}")
            return f"没有找到 {'、'.join(targets)}，当前实例：{'、'.join(known)}"
        blocks = []
        for panel in panels:
            try:
                role = panel.session.snapshot().role_name or f"PID {panel.session.pid}"
                if kind == "dungeon":
                    body = panel._clawbot_dungeon_stats()
                else:
                    body = panel._clawbot_status_line(panel)
                blocks.append(f"{role}：\n{body}")
            except Exception as exc:  # noqa: BLE001
                blocks.append(f"PID {panel.session.pid}：读取失败：{exc}")
        return "\n".join(blocks)

    def _clawbot_bag_items(self, parsed: dict) -> str:
        """微信查库存：按物品名关键词汇总背包数量。"""
        keyword = str(parsed.get("keyword") or "").strip()
        try:
            inventory = self.session.bag_item_counts()
        except Exception as exc:  # noqa: BLE001
            return f"读取背包失败：{exc}"
        if not inventory:
            return "背包里没有可统计的道具"
        title_keyword = keyword
        if keyword:
            matched = {name: count for name, count in inventory.items() if keyword in name}
            if not matched and keyword in ("牌子", "门票", "票", "副本票"):
                # 玩家口语里的“牌子”就是当前副本门票，按配置里的门票名匹配。
                try:
                    from app.core.dungeon import ticket_items
                    names = {name for name in ticket_items(self._dungeon_profile()).values()
                             if not name.startswith("道具 ")}
                except Exception:  # noqa: BLE001
                    names = set()
                matched = {name: count for name, count in inventory.items()
                           if any(ticket in name for ticket in names)}
                if matched:
                    title_keyword = "门票"
            if not matched:
                preview = "、".join(sorted(inventory)[:10])
                more = "…" if len(inventory) > 10 else ""
                return f"没有找到名称含「{keyword}」的道具（背包里有：{preview}{more}）"
        else:
            matched = inventory
        rows = sorted(matched.items(), key=lambda pair: (-pair[1], pair[0]))
        lines = [f"{name}：{count}" for name, count in rows[:20]]
        if len(rows) > 20:
            lines.append(f"…共 {len(rows)} 种道具")
        total = sum(matched.values())
        title = f"含「{title_keyword}」的道具" if title_keyword else "全部道具"
        return f"{title}（合计 {total} 个）：\n" + "\n".join(lines)

    def _clawbot_manual_loot(self, parsed: dict) -> str:
        """微信手动背包统计：开始统计拍镜像，结束统计回报变动（绑定分开）。"""
        action = str(parsed.get("action") or "").strip().lower()
        if action == "start":
            snapshot = self._clawbot_bag_snapshot_by_bind()
            if snapshot is None:
                return "读取背包失败，没能开始统计"
            self._wechat_manual_loot = {"baseline": snapshot, "started": time.time()}
            kinds = len(snapshot["bound"]) + len(snapshot["unbound"])
            total = sum(snapshot["bound"].values()) + sum(snapshot["unbound"].values())
            return (f"已开始统计：背包镜像 {kinds} 种、共 {total} 个"
                    f"（绑定 {len(snapshot['bound'])} 种 / "
                    f"不绑定 {len(snapshot['unbound'])} 种）。\n"
                    "这期间正常打怪/买卖，发「结束统计」我把这期间的变动发你。")
        record = self._wechat_manual_loot
        self._wechat_manual_loot = None
        current = self._clawbot_bag_snapshot_by_bind()
        if current is None:
            return "读取背包失败，没能统计"
        if record is None:
            return "还没发过「开始统计」，先发一次「开始统计」做镜像，结束时才有变动可对比"
        baseline = record.get("baseline") or {}
        # 只报变动：同名道具的绑定/不绑定合并成一条并按总数排序。
        gains, losses = FeaturePanel._bind_deltas(current, baseline)
        parts = [self._manual_loot_title(record)]
        if gains:
            parts.append(self._manual_loot_delta("新增", gains))
        if losses:
            parts.append(self._manual_loot_delta("减少", losses))
        if not gains and not losses:
            parts.append("这期间背包没有变化")
        return "\n".join(parts)

    def _clawbot_bag_snapshot_by_bind(self) -> dict[str, dict[str, int]] | None:
        """按绑定状态读一次背包；读取失败返回 None。"""
        try:
            return self.session.bag_item_counts_by_bind()
        except Exception as exc:  # noqa: BLE001
            disk_log_exception("手动统计快照", exc)
            return None

    def _clawbot_auto_deal(self, parsed: dict) -> str:
        """微信开关/查看自动交易。"""
        enabled = parsed.get("enabled")
        if enabled is None:
            return self._clawbot_auto_deal_status()
        self._auto_deal_var.set(bool(enabled))
        self._apply_auto_deal()
        return "自动交易已开启（按定价表收货，未配置=只收不付）" if enabled \
            else "自动交易已关闭"

    def _clawbot_auto_deal_status(self) -> str:
        reader = getattr(self.session, "auto_deal_status", None)
        try:
            status = reader() if callable(reader) else {}
        except Exception as exc:  # noqa: BLE001
            return f"读取自动交易状态失败：{exc}"
        if not status.get("enabled"):
            return "自动交易未开启"
        if not status.get("unit_id"):
            return "自动交易已开启，等待别人发起交易…"
        locks = ("我方已锁" if status.get("my_lock") else "我方未锁") + " / " + (
            "对方已锁" if status.get("he_lock") else "对方未锁")
        return (f"交易中：{status.get('name') or status.get('unit_id')}，{locks}；"
                f"应收 {status.get('due', 0)} 通宝，已放 {status.get('paid', 0)}")

    def _clawbot_deal_history(self) -> str:
        reader = getattr(self.session, "auto_deal_recent", None)
        try:
            rows = list(reader(10)) if callable(reader) else []
        except Exception as exc:  # noqa: BLE001
            return f"读取成交记录失败：{exc}"
        if not rows:
            return "还没有成交记录"
        lines = [f"最近成交（{len(rows)} 笔）："]
        for row in rows[:10]:
            got = "、".join(f"{name}×{count}" for name, count in (row.get("got") or [])[:5])
            gave = "、".join(f"{name}×{count}" for name, count in (row.get("gave") or []))
            lines.append(f"{row.get('at') or ''} {row.get('partner') or '玩家'}："
                         f"收 {got or '空'}，付 {gave or '0'}")
        return "\n".join(lines)

    @staticmethod
    def _bind_deltas(current: dict, baseline: dict) -> tuple[dict[str, list[int]], dict[str, list[int]]]:
        """同名道具的绑定/不绑定增量合并为 [不绑定数, 绑定数]。"""
        gains: dict[str, list[int]] = {}
        losses: dict[str, list[int]] = {}
        for index, key in enumerate(("unbound", "bound")):
            cur = current.get(key) or {}
            base = baseline.get(key) or {}
            for name in set(cur) | set(base):
                diff = int(cur.get(name, 0)) - int(base.get(name, 0))
                if diff > 0:
                    gains.setdefault(str(name), [0, 0])[index] = diff
                elif diff < 0:
                    losses.setdefault(str(name), [0, 0])[index] = -diff
        return gains, losses

    @staticmethod
    def _clawbot_ticket_names() -> set[str]:
        """返回所有已配置副本门票名称，范围挂机也用同一目录识别门票。"""
        try:
            from app.core.dungeon import dungeon_catalog, ticket_items
            names: set[str] = set()
            for profile in dungeon_catalog():
                names.update(str(name).strip() for name in ticket_items(profile).values()
                             if str(name).strip() and not str(name).startswith("道具 "))
            return names
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return set()

    @classmethod
    def _clawbot_ticket_deltas(cls, gains: dict[str, list[int]],
                               losses: dict[str, list[int]]) -> tuple[dict[str, list[int]], dict[str, list[int]]]:
        names = cls._clawbot_ticket_names()
        if not names:
            # 资源目录暂不可用时保留常见门票后缀，避免统计因缓存未加载而丢失。
            names = {str(name) for name in set(gains) | set(losses)
                     if str(name).endswith(("令", "门票", "入场券"))}
        return ({name: counts for name, counts in gains.items() if name in names},
                {name: counts for name, counts in losses.items() if name in names})

    @staticmethod
    def _bind_delta_line(name: str, sign: str, counts: list[int]) -> str:
        """单条道具变动：同名绑定与不绑定合并，如「生铁 +18（绑 8）」。"""
        unbound, bound = counts
        total = unbound + bound
        if bound <= 0:
            return f"{name} {sign}{total}"
        if unbound <= 0:
            return f"{name} {sign}{total}（绑）"
        return f"{name} {sign}{total}（绑 {bound}）"

    @staticmethod
    def _manual_loot_title(record: dict) -> str:
        try:
            started = float(record.get("started") or 0)
        except (TypeError, ValueError):
            started = 0.0
        if started <= 0:
            return "手动统计"
        stamp = time.strftime("%m-%d %H:%M", time.localtime(started))
        minutes = max(0, int((time.time() - started) / 60))
        return f"手动统计（{stamp} 起，历时 {minutes} 分钟）"

    @staticmethod
    def _manual_loot_delta(label: str, items: dict[str, list[int]]) -> str:
        """新增/减少明细；每行只列前 25 种，避免微信消息太长。"""
        sign = "+" if label == "新增" else "-"
        rows = sorted(items.items(), key=lambda pair: (-sum(pair[1]), pair[0]))
        lines = [FeaturePanel._bind_delta_line(name, sign, counts)
                 for name, counts in rows[:25]]
        if len(rows) > 25:
            lines.append(f"…共 {len(rows)} 种")
        total = sum(sum(counts) for counts in items.values())
        return (f"{label} {len(rows)} 种、共 {total} 个：\n"
                + "\n".join(lines))

    def _clawbot_loot_snapshot(self) -> dict[str, dict[str, int]] | None:
        """按绑定状态读一次当前背包道具；失败返回 None，统计跳过但不影响开关本身。"""
        try:
            return self.session.bag_item_counts_by_bind()
        except Exception as exc:  # noqa: BLE001
            disk_log_exception("道具统计快照", exc)
            return None

    def _clawbot_loot_start(self, task: str) -> str:
        """微信开启任务时记录背包基线；面板手动开启不会走到这里。"""
        if task in self._wechat_loot:
            return ""
        snapshot = self._clawbot_loot_snapshot()
        if snapshot is None:
            return ""
        record: dict[str, Any] = {"baseline": snapshot, "started": time.time()}
        if task == "dungeon":
            # 副本次数按门票消耗算：开始时留个镜像，结束时看扣了几张。
            tickets = self._clawbot_dungeon_tickets(snapshot)
            if tickets:
                record["tickets"] = tickets
        self._wechat_loot[task] = record
        return "已记下当前背包，结束时会说这轮刷了什么"


    def _clawbot_dungeon_tickets(self, snapshot: dict[str, dict[str, int]]) -> dict[str, int]:
        """当前副本的门票名和背包里张数（绑定+不绑定）；识别不到门票就返回空，不硬算次数。"""
        try:
            from app.core.dungeon import ticket_items
            names = {name for name in ticket_items(self._dungeon_profile()).values()
                     if not name.startswith("道具 ")}
        except Exception:  # noqa: BLE001
            return {}
        bound = snapshot.get("bound") or {}
        unbound = snapshot.get("unbound") or {}
        return {name: int(bound.get(name, 0)) + int(unbound.get(name, 0)) for name in names}

    def _clawbot_loot_block(self, task: str, record: dict,
                            current: dict[str, dict[str, int]]) -> str:
        """对比基线只列新增道具，例如「生铁 +713」；绑定道具名后加“(绑)”。"""
        label = _WECHAT_LOOT_LABELS.get(task, task)
        try:
            stamp = time.strftime("%m-%d %H:%M",
                                  time.localtime(float(record.get("started"))))
        except (TypeError, ValueError, OSError):
            stamp = ""
        rounds = 0
        tickets = record.get("tickets") or {}
        if tickets:
            # 门票只会因为进本被扣，开始时张数减现在张数就是打了多少次副本。
            current_tickets = sum(int((current.get(key) or {}).get(name, 0))
                                  for key in ("bound", "unbound") for name in tickets)
            spent = sum(int(count) for count in tickets.values()) - current_tickets
            rounds = max(0, spent)
        if stamp and rounds:
            prefix = f"{label}（{stamp} 起，已打 {rounds} 轮）"
        elif stamp:
            prefix = f"{label}（{stamp} 起）"
        elif rounds:
            prefix = f"{label}（已打 {rounds} 轮）"
        else:
            prefix = label
        baseline = record.get("baseline") or {}
        gains, losses = FeaturePanel._bind_deltas(current, baseline)
        ticket_gains, ticket_losses = FeaturePanel._clawbot_ticket_deltas(gains, losses)
        # 门票消耗以前只在副本轮数里体现，范围挂机结束时会被完全忽略。
        # 把门票从普通新增中单独列出，绑/不绑仍合并成一行。
        regular_gains = {name: counts for name, counts in gains.items() if name not in ticket_gains}
        rows = sorted(regular_gains.items(), key=lambda pair: (-sum(pair[1]), pair[0]))
        lines = [FeaturePanel._bind_delta_line(name, "+", counts)
                 for name, counts in rows[:20]]
        if len(rows) > 20:
            lines.append(f"…共 {len(rows)} 种")
        if ticket_gains:
            ticket_rows = sorted(ticket_gains.items(), key=lambda pair: (-sum(pair[1]), pair[0]))
            lines.append("门票：")
            lines.extend(FeaturePanel._bind_delta_line(name, "+", counts)
                         for name, counts in ticket_rows)
        if ticket_losses and task in ("range_farm", "farm"):
            ticket_rows = sorted(ticket_losses.items(), key=lambda pair: (-sum(pair[1]), pair[0]))
            lines.append("门票消耗：")
            lines.extend(FeaturePanel._bind_delta_line(name, "-", counts)
                         for name, counts in ticket_rows)
        if not lines:
            return f"{prefix}：暂时没刷到新道具"
        gain_total = sum(sum(counts) for counts in gains.values())
        loss_total = sum(sum(counts) for counts in ticket_losses.values()) if task in ("range_farm", "farm") else 0
        detail = f"新增 {len(gains)} 种、共 +{gain_total}"
        if loss_total:
            detail += f"；门票消耗 {loss_total} 张"
        return f"{prefix} {detail}：\n" + "\n".join(lines)

    def _clawbot_loot_finish(self, task: str) -> str:
        """结束跟踪并返回这轮统计；没有跟踪记录返回空串（手动开启的不统计）。"""
        record = self._wechat_loot.pop(task, None)
        if record is None:
            return ""
        current = self._clawbot_loot_snapshot()
        if current is None:
            return f"{_WECHAT_LOOT_LABELS.get(task, task)}已结束，读取背包失败，没能统计"
        text = self._clawbot_loot_block(task, record, current)
        self._clawbot_loot_last[task] = (time.time(), text)
        return text

    def _clawbot_loot_stats(self) -> str:
        """微信问“刷了什么”时，汇总还在跟踪的任务里新增的道具。"""
        if not self._wechat_loot:
            return "微信这边还没开始挂机/副本，没有可对比的统计（面板手动开启的不统计）"
        current = self._clawbot_loot_snapshot()
        if current is None:
            return "读取背包失败，暂时无法统计"
        return "\n".join(self._clawbot_loot_block(task, record, current)
                         for task, record in list(self._wechat_loot.items()))

    def _clawbot_push_loot(self, text: str) -> None:
        """任务结束时的统计推到微信（后台线程，避免阻塞面板）。"""
        if not text:
            return
        role = ""
        try:
            role = self.session.snapshot().role_name or ""
        except Exception:  # noqa: BLE001
            pass

        def worker() -> None:
            try:
                from tools import clawbot
                if clawbot.load_binding().get("context_token"):
                    clawbot.send_text(clawbot.format_notice(
                        "道具统计", role=role, body=text))
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=worker, daemon=True,
                         name=f"clawbot-loot-{self.session.pid}").start()

    def _clawbot_tracked_switch(self, task: str, enabled: bool, setter: Any) -> str:
        """微信开关任务：开启记基线，关闭把本轮统计补在回复后面。"""
        running = self._task_schedule_flag(task)
        reply = str(setter(enabled))
        if task not in _WECHAT_LOOT_LABELS:
            return reply
        if enabled:
            # 只有真的开起来了才记基线，开关失败时不留下空跟踪。
            if running or not self._task_schedule_flag(task):
                return reply
            note = self._clawbot_loot_start(task)
            return f"{reply}\n{note}" if note else reply
        report = self._clawbot_loot_finish(task)
        if not report:
            # 副本/挂机自己结束时事件已推过统计，调度停止时补最近一次，别丢轮数。
            stamp, cached = self._clawbot_loot_last.get(task, (0.0, ""))
            if cached and time.time() - stamp <= 300:
                report = cached
                self._clawbot_loot_last.pop(task, None)
        return f"{reply}\n{report}" if report else reply

    def _clawbot_status_text(self) -> str:
        try:
            snap = self.session.snapshot()
        except Exception as exc:  # noqa: BLE001
            return f"状态读取失败：{exc}"
        position = self._fmt_pos(snap.position) if snap.position is not None else "未知"
        return (
            f"PID {self.session.pid} | 角色 {snap.role_name or '未知'} | "
            f"地图 {snap.map_name or '未知'} | 坐标 {position}\n"
            f"普通挂机 {'开启' if self._farm_enabled else '关闭'} | "
            f"范围挂机 {'开启' if self._range_farm_enabled else '关闭'} | "
            f"自动任务 {'开启' if self._task_enabled else '关闭'} | "
            f"副本 {'开启' if self._dungeon_active else '关闭'}\n"
            f"避让 {self.session.watch_guard_text() or '无'}"
        )

    def _clawbot_set_farm(self, enabled: bool | None) -> str:
        if enabled is None:
            enabled = not self._farm_enabled
        if enabled and self.session.watch_guard_state() == "question":
            # 挂机本来就是开着的，只是被提问避让拦住；开挂机等于要求恢复。
            self.session.clear_watch_guard("question", reason="用户要求恢复挂机")
        if enabled == self._farm_enabled:
            return f"普通挂机已经是{'开启' if enabled else '关闭'}状态"
        try:
            hate_radius = float(str(self._farm_hate_var.get() or "20").strip())
            elite_mode = FARM_ELITE_CHOICES.get(self._farm_elite_var.get(), "ignore")
            self.session.set_auto_farm(
                enabled,
                name_filter=str(self._farm_name_var.get() or ""),
                elite_mode=elite_mode,
                hate_radius=hate_radius,
            )
        except Exception as exc:  # noqa: BLE001
            return f"普通挂机操作失败：{exc}"
        self._farm_enabled = enabled
        self._farm_toggle_btn.config(text="关闭挂机" if enabled else "开启挂机")
        name = str(self._farm_name_var.get() or "").strip() or "全部"
        self._farm_status_var.set(f"{'运行中' if enabled else '未开启'} · 目标={name}")
        return f"普通挂机已{'开启' if enabled else '关闭'}"

    def _clawbot_set_range_farm(self, enabled: bool | None) -> str:
        if enabled is None:
            enabled = not self._range_farm_enabled
        if enabled and self.session.watch_guard_state() == "question":
            self.session.clear_watch_guard("question", reason="用户要求恢复挂机")
        if enabled == self._range_farm_enabled:
            return f"范围挂机已经是{'开启' if enabled else '关闭'}状态"
        try:
            radius = float(str(self._range_farm_var.get() or "25").strip())
            hate_radius = float(str(self._farm_hate_var.get() or "20").strip())
            elite_mode = FARM_ELITE_CHOICES.get(self._farm_elite_var.get(), "ignore")
            line_max = self._line_max_value()
            self.session.set_range_farm(
                enabled,
                name_filter=str(self._farm_name_var.get() or ""),
                range_limit=radius,
                elite_mode=elite_mode,
                hate_radius=hate_radius,
            )
            self.session.set_range_farm_wander(bool(self._wander_var.get()))
            try:
                interval_min = float(str(self._line_interval_var.get() or "120").strip())
            except ValueError:
                interval_min = 120.0
            self.session.set_range_farm_line_auto(
                bool(self._line_auto_var.get()),
                interval=min(720.0, max(5.0, interval_min)) * 60.0,
                line_max=line_max)
        except Exception as exc:  # noqa: BLE001
            return f"范围挂机操作失败：{exc}"
        self._set_range_farm_panel_state(
            enabled, f"{'运行中' if enabled else '未开启'} · 半径 {radius:g}m")
        return f"范围挂机已{'开启' if enabled else '关闭'}"

    def _clawbot_set_task(self, enabled: bool | None) -> str:
        if enabled is None:
            enabled = not self._task_enabled
        if enabled == self._task_enabled:
            return f"自动任务已经是{'开启' if enabled else '关闭'}状态"
        if not enabled:
            try:
                self.session.stop_task_automation()
            except Exception as exc:  # noqa: BLE001
                return f"停止自动任务失败：{exc}"
            self._task_enabled = False
            self._task_toggle_btn.config(text="开启自动任务")
            self._task_status_var.set("自动任务：已停止")
            return "自动任务已停止"
        auto_mainline = bool(self._task_auto_mainline_var.get())
        config_id = 0 if auto_mainline else int(self._task_selected_config or 0)
        if not auto_mainline and not config_id:
            unfinished = [row for row in self._task_rows if not row.get("finished")]
            if unfinished:
                config_id = int(unfinished[0].get("config_id") or 0)
        if not auto_mainline and not config_id:
            return "没有可执行的自动任务，请先在面板选择任务"
        try:
            self.session.start_task_automation(
                auto_mainline=auto_mainline,
                auto_attack=bool(self._task_auto_attack_var.get()),
                task_config_id=config_id,
            )
        except Exception as exc:  # noqa: BLE001
            return f"开启自动任务失败：{exc}"
        self._task_enabled = True
        self._task_toggle_btn.config(text="停止自动任务")
        scope = "自动主线" if auto_mainline else f"任务 {config_id}"
        self._task_status_var.set(f"自动任务：运行中（{scope}）")
        return f"自动任务已开启（{scope}）"


    def _clawbot_set_dungeon(self, enabled: bool | None) -> str:
        if enabled is None:
            enabled = not self._dungeon_active
        if enabled == self._dungeon_active:
            return f"副本已经是{'开启' if enabled else '关闭'}状态"
        try:
            if not enabled:
                self.session.stop_dungeon()
                self._dungeon_pending = "停止副本"
                self._dungeon_status.set("正在停止副本…")
                self._dungeon_controls()
                return "副本正在停止"
            from app.core.dungeon import save_route
            profile = self._dungeon_profile()
            if profile.get("rush_entry"):
                self.session.start_dungeon(profile["map_id"], [], auto_enter=True,
                                           entry_only=True)
                self._dungeon_pending = "抢进副本"
                self._dungeon_status.set("正在抢进…")
            else:
                save_route(profile["map_id"], self._dungeon_ids,
                           auto_enter=True, speed_enabled=self._dungeon_speed_enabled.get(),
                           auto_exit=self._dungeon_auto_exit.get(),
                           radius=float(self._dungeon_radius.get()),
                           display_order=self._dungeon_display_order,
                           mapwide_gate=self._dungeon_mapwide_gate.get())
                self.session.start_dungeon(
                    profile["map_id"], list(self._dungeon_ids),
                    auto_enter=True,
                    speed_target=self.speed_value() if self._dungeon_speed_enabled.get() else None,
                    auto_exit=self._dungeon_auto_exit.get(),
                    radius=float(self._dungeon_radius.get()),
                    mapwide_gate=self._dungeon_mapwide_gate.get())
                self._dungeon_pending = "开启副本"
                self._dungeon_status.set("正在开启副本…")
            self._dungeon_controls()
            return "副本正在开启"
        except Exception as exc:  # noqa: BLE001
            return f"副本操作失败：{exc}"

    _TASK_SCHEDULE_SETTERS = {
        "dungeon": "_clawbot_set_dungeon",
        "farm": "_clawbot_set_farm",
        "range_farm": "_clawbot_set_range_farm",
        "task": "_clawbot_set_task",
    }

    def _task_schedule_flag(self, task: str) -> bool:
        """当前任务是否在跑（副本进门中也算在跑，避免调度重复启动）。"""
        flags = {
            "dungeon": bool(getattr(self, "_dungeon_active", False)
                            or getattr(self, "_dungeon_pending", False)),
            "farm": bool(getattr(self, "_farm_enabled", False)),
            "range_farm": bool(getattr(self, "_range_farm_enabled", False)),
            "task": bool(getattr(self, "_task_enabled", False)),
        }
        return flags.get(task, False)

    def _task_schedule_switch(self, task: str, enabled: bool) -> str:
        handler_name = self._TASK_SCHEDULE_SETTERS.get(task)
        if not handler_name:
            return f"未知任务 {task}"
        try:
            return self._clawbot_tracked_switch(
                task, bool(enabled), getattr(self, handler_name))
        except Exception as exc:  # noqa: BLE001
            return f"操作失败：{exc}"

    def _task_schedule_save(self) -> None:
        try:
            from tools.task_schedule import save as save_task_schedule
            if self._task_schedule is not None and self._task_schedule_file is not None:
                save_task_schedule(self._task_schedule, self._task_schedule_file)
        except Exception as exc:  # noqa: BLE001
            disk_log_exception("任务调度保存", exc)

    def _task_schedule_push(self, text: str) -> None:
        self._op_log("任务调度", text)

        def worker() -> None:
            try:
                from tools import clawbot
                if clawbot.load_binding().get("context_token"):
                    role = ""
                    try:
                        role = self.session.snapshot().role_name or ""
                    except Exception:  # noqa: BLE001
                        role = ""
                    clawbot.send_text(clawbot.format_notice(
                        "调度", role=role, body=text))
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=worker, daemon=True, name="task-schedule-push").start()

    def _task_schedule_tick(self, now: float | None = None) -> None:
        """每秒检查一次：该开始哪一步、什么时候换下一项。"""
        from tools.task_schedule import TASK_NAMES
        schedule = self._task_schedule
        if schedule is None:
            return
        moment = time.time() if now is None else now
        running = {task: self._task_schedule_flag(task)
                   for task in self._TASK_SCHEDULE_SETTERS}
        action = schedule.tick(moment, running)
        if action is None:
            return
        kind = action[0]
        if kind == "start":
            tasks = tuple(action[1])
            # 同一时刻只跑一项：先把不在本步里的任务停掉再启动。
            for other in self._TASK_SCHEDULE_SETTERS:
                if other not in tasks and self._task_schedule_flag(other):
                    self._task_schedule_switch(other, False)
            messages = [self._task_schedule_switch(task, True) for task in tasks]
            label = "+".join(TASK_NAMES.get(task, task) for task in tasks)
            self._task_schedule_push(f"开始 {label}：{'；'.join(messages)}")
        elif kind == "stop":
            tasks, reason = tuple(action[1]), action[2]
            messages = [self._task_schedule_switch(task, False) for task in tasks]
            label = "+".join(TASK_NAMES.get(task, task) for task in tasks)
            self._task_schedule_push(
                f"{reason}，停止 {label}：{'；'.join(messages)}")
        else:
            for other in self._TASK_SCHEDULE_SETTERS:
                if self._task_schedule_flag(other):
                    self._task_schedule_switch(other, False)
            self._task_schedule_push(str(action[1]))
        self._task_schedule_save()

    def _clawbot_set_schedule(self, parsed: dict) -> str:
        from tools.task_schedule import TaskSchedule, describe_steps, parse_steps
        schedule = self._task_schedule or TaskSchedule()
        if parsed.get("resume"):
            if not schedule.steps:
                return "没有可继续的调度"
            index = schedule.index if schedule.index < len(schedule.steps) else 0
            schedule.start(time.time())
            schedule.index = index
            self._task_schedule = schedule
            self._task_schedule_save()
            return (f"调度已继续：第 {index + 1}/{len(schedule.steps)} 步 "
                    f"{schedule.steps[index].describe(brief=True)}")
        if parsed.get("enabled") is False or not parsed.get("steps"):
            schedule.stop()
            self._task_schedule = schedule
            self._task_schedule_save()
            return "任务调度已关闭；正在运行的任务保持不变"
        steps = parse_steps(parsed.get("steps"))
        if not steps:
            return "没有可执行的调度步骤"
        schedule = TaskSchedule(steps=steps)
        schedule.start(time.time())
        self._task_schedule = schedule
        self._task_schedule_save()
        plan = describe_steps(steps)
        self._op_log("任务调度", f"开启调度：{plan}")
        return "调度已开启：" + describe_steps(steps, brief=True)

    def _clawbot_schedule_status(self) -> str:
        schedule = self._task_schedule
        return schedule.status() if schedule is not None else "没有任务调度"



    def _clawbot_dungeon_stats(self) -> str:
        total = len(getattr(self, "_dungeon_ids", ()) or ())
        index = int(getattr(self, "_dungeon_index", -1))
        current = index + 1 if 0 <= index < total else 0
        if self._dungeon_active:
            state = "运行中"
        elif self._dungeon_pending:
            state = "启动中"
        else:
            state = "未开启"
        status = self._dungeon_status.get() if hasattr(self, "_dungeon_status") else ""
        return f"副本{state} · 进度 {current}/{total}\n状态：{status}"

    def _clawbot_refresh_model_status(self) -> None:
        if self._clawbot_model_downloading:
            return
        from tools import llm_decision
        entries = llm_decision.models()
        self._clawbot_model_labels = {item["name"]: item["id"] for item in entries}
        active_id = llm_decision.active_model_id()
        active_name = next((item["name"] for item in entries
                            if item["id"] == active_id), "决策模型")
        if hasattr(self, "_clawbot_model_combo"):
            self._clawbot_model_combo.configure(values=list(self._clawbot_model_labels))
            self._clawbot_model_combo.set(active_name)
        status = llm_decision.status()
        if status.get("ready"):
            self._clawbot_model_status_var.set(f"{active_name} 已就绪")
        elif status.get("reason") == "missing_runtime":
            self._clawbot_model_status_var.set(str(status.get("hint") or "缺少 llama.cpp 运行时"))
        elif status.get("reason") == "not_downloaded":
            size = int(status.get("size_mb") or 0)
            self._clawbot_model_status_var.set(f"{active_name} 未下载（约 {size}MB）")
        elif status.get("reason") == "service_stopped":
            self._clawbot_model_status_var.set(f"{active_name} 已下载，点击“补下载模型”启动服务")
        elif status.get("reason") == "model_mismatch":
            self._clawbot_model_status_var.set(
                f"{active_name} 未加载（当前服务是其它模型），点击“补下载模型”切换")
        else:
            self._clawbot_model_status_var.set(f"{active_name} 状态：{status}")

    def _clawbot_change_model(self, _event: Any = None) -> None:
        """切换模型：保存选择后按新模型重启 llama-server。"""
        from tools import llm_decision
        model_id = self._clawbot_model_labels.get(self._clawbot_model_choice.get())
        if not model_id or not llm_decision.set_active_model(model_id):
            return
        name = next((item["name"] for item in llm_decision.models()
                     if item["id"] == model_id), model_id)
        self._clawbot_model_status_var.set(f"正在切换到 {name}…")

        def worker() -> None:
            try:
                llm_decision.warm_up()
            except Exception:  # noqa: BLE001
                pass
            self.after(0, self._clawbot_refresh_model_status)

        threading.Thread(target=worker, daemon=True,
                         name=f"clawbot-model-switch-{self.session.pid}").start()

    def _clawbot_download_model(self) -> None:
        from tools import llm_decision
        if self._clawbot_model_downloading:
            return
        self._clawbot_model_downloading = True
        self._clawbot_model_download_button.state(["disabled"])
        self._clawbot_model_combo.configure(state="disabled")
        self._clawbot_model_status_var.set("准备下载或启动模型…")
        bar = self._clawbot_model_progress
        bar.configure(mode="indeterminate", value=0)
        bar.grid()
        bar.start()

        def show(stage: str, received: int, total: int | None) -> None:
            mib = 1024 * 1024
            if total:
                bar.stop()
                percent = min(100, received * 100 // total)
                bar.configure(mode="determinate", value=percent)
                text = (f"{stage}：{percent}%（{received / mib:.1f} / {total / mib:.1f} MB）"
                        if received < total else f"{stage}：100%，正在校验/保存…")
            else:
                if str(bar.cget("mode")) != "indeterminate":
                    bar.configure(mode="indeterminate", value=0)
                    bar.start()
                text = f"{stage}：已下载 {received / mib:.1f} MB" if received else f"{stage}…"
            self._clawbot_model_status_var.set(text)

        last_key = None
        last_update = 0.0

        def progress(stage: str, received: int, total: int | None) -> None:
            nonlocal last_key, last_update
            now = time.monotonic()
            key = (stage, total)
            if key != last_key or received == total or now - last_update >= 0.2:
                last_key, last_update = key, now
                self.after(0, show, stage, received, total)

        def finish(error: str = "") -> None:
            bar.stop()
            bar.grid_remove()
            self._clawbot_model_downloading = False
            self._clawbot_model_download_button.state(["!disabled"])
            self._clawbot_model_combo.configure(state="readonly")
            if error:
                self._clawbot_model_status_var.set(error)
            else:
                self._clawbot_refresh_model_status()

        def worker() -> None:
            try:
                llm_decision.prepare_model(on_progress=progress)
            except Exception as exc:  # noqa: BLE001
                self.after(0, finish, str(exc))
                return
            self.after(0, finish)
        threading.Thread(target=worker, daemon=True,
                         name=f"clawbot-model-{self.session.pid}").start()

    def _build_local_fashion_settings(self, parent: tk.Misc) -> None:
        settings = self._local_fashion_settings
        card = ttk.Frame(parent, padding=6)
        card.grid(row=0, column=0, sticky="nsew")
        card.columnconfigure(1, weight=1)
        ttk.Label(
            card,
            text=(
                "只在自己客户端显示所选套装、武器、自带光效和坐骑，不发送服务器协议，别人看不到；"
                "挂机时真实上马后显示所选坐骑，停挂机后可预览。★循环=循环光效，★=非循环光效，无标记=该外观本身无光效。"
            ),
            wraplength=600,
            foreground="#555",
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        self._local_fashion_enabled_var = tk.BooleanVar(value=bool(settings.get("enabled", False)))
        ttk.Checkbutton(
            card,
            text="启用本地时装/坐骑（下次登录后自动应用）",
            variable=self._local_fashion_enabled_var,
            command=lambda: self._save_local_fashion_settings(apply=self._local_fashion_enabled_var.get()),
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=4)
        ttk.Label(card, text="常用套装").grid(row=2, column=0, sticky="w", pady=4)
        self._local_fashion_choice_var = tk.StringVar(value=str(settings.get("fashion_label") or ""))
        fashion_combo = ttk.Combobox(
            card,
            textvariable=self._local_fashion_choice_var,
            values=[item["label"] for item in FASHION_PRESETS],
            state="readonly",
            width=32,
        )
        fashion_combo.grid(row=2, column=1, sticky="w", padx=8, pady=4)
        fashion_combo.bind(
            "<<ComboboxSelected>>",
            lambda _event: self._save_local_fashion_settings(apply=self._local_fashion_enabled_var.get()),
        )
        ttk.Label(card, text="本地坐骑").grid(row=3, column=0, sticky="w", pady=4)
        self._local_fashion_mount_var = tk.StringVar(value=str(settings.get("mount_label") or ""))
        mount_combo = ttk.Combobox(
            card,
            textvariable=self._local_fashion_mount_var,
            values=[item["label"] for item in MOUNT_PRESETS],
            state="readonly",
            width=32,
        )
        mount_combo.grid(row=3, column=1, sticky="w", padx=8, pady=4)
        mount_combo.bind(
            "<<ComboboxSelected>>",
            lambda _event: self._save_local_fashion_settings(apply=self._local_fashion_enabled_var.get()),
        )
        ttk.Label(card, text="本地武器").grid(row=4, column=0, sticky="w", pady=4)
        self._local_fashion_weapon_var = tk.StringVar(value=str(settings.get("weapon_label") or ""))
        weapon_combo = ttk.Combobox(
            card,
            textvariable=self._local_fashion_weapon_var,
            values=[item["label"] for item in WEAPON_PRESETS],
            state="readonly",
            width=32,
        )
        weapon_combo.grid(row=4, column=1, sticky="w", padx=8, pady=4)
        weapon_combo.bind(
            "<<ComboboxSelected>>",
            lambda _event: self._save_local_fashion_settings(apply=self._local_fashion_enabled_var.get()),
        )
        buttons = ttk.Frame(card)
        buttons.grid(row=5, column=0, columnspan=3, sticky="w", pady=(10, 4))
        ttk.Button(
            buttons,
            text="保存并立即应用",
            command=lambda: self._save_local_fashion_settings(apply=True),
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            buttons,
            text="恢复原外观",
            command=self._restore_local_appearance,
        ).pack(side="left", padx=(0, 8))
        self._local_fashion_status_var = tk.StringVar(value="尚未应用")
        ttk.Label(card, textvariable=self._local_fashion_status_var, foreground="#666").grid(
            row=6, column=0, columnspan=3, sticky="w", pady=(4, 0)
        )

    def _local_fashion_payload(self) -> dict[str, Any]:
        return normalize_local_fashion_settings(
            enabled=bool(self._local_fashion_enabled_var.get()),
            fashion_label=self._local_fashion_choice_var.get(),
            weapon_label=self._local_fashion_weapon_var.get(),
            mount_label=self._local_fashion_mount_var.get(),
        )

    def _save_local_fashion_settings(self, *, apply: bool = False) -> None:
        try:
            payload = self._local_fashion_payload()
            payload = save_local_fashion_settings(payload)
            self._local_fashion_settings = payload
            self._local_fashion_applied_key = None
            self._local_fashion_status_var.set("设置已保存")
            if apply and payload["enabled"]:
                self._start_local_fashion_apply(manual=True)
            elif apply:
                self._start_local_fashion_apply(manual=True, force_restore=True)
        except Exception as exc:  # noqa: BLE001
            self._local_fashion_status_var.set(f"保存失败：{exc}")

    def _restore_local_appearance(self) -> None:
        self._local_fashion_enabled_var.set(False)
        self._local_fashion_choice_var.set(FASHION_PRESETS[0]["label"])
        self._local_fashion_weapon_var.set(WEAPON_PRESETS[0]["label"])
        self._local_fashion_mount_var.set(MOUNT_PRESETS[0]["label"])
        try:
            payload = save_local_fashion_settings(self._local_fashion_payload())
            self._local_fashion_settings = payload
            self._local_fashion_applied_key = None
        except Exception as exc:  # noqa: BLE001
            self._local_fashion_status_var.set(f"保存失败：{exc}")
            return
        self._start_local_fashion_apply(manual=True, force_restore=True)

    def _start_local_fashion_apply(
        self,
        *,
        manual: bool = False,
        force_restore: bool = False,
        key: tuple[int, int, int] | None = None,
        quiet: bool = False,
    ) -> None:
        if self._local_fashion_busy:
            if manual:
                self._local_fashion_status_var.set("正在应用，请稍候…")
            return
        settings = self._local_fashion_settings
        if force_restore:
            head_id = body_id = weapon_id = mount_id = 0
        else:
            head_id = int(settings.get("head_id") or 0)
            body_id = int(settings.get("body_id") or 0)
            weapon_id = int(settings.get("weapon_id") or 0)
            mount_id = int(settings.get("mount_id") or 0)
        if (not manual and not force_restore and head_id <= 0 and body_id <= 0
                and weapon_id <= 0 and mount_id <= 0):
            self._local_fashion_status_var.set("当前设置为关闭，无需应用")
            if key is not None:
                self._local_fashion_applied_key = key
            return
        session = self.session
        self._local_fashion_busy = True
        self._local_fashion_pending_key = key
        self._local_fashion_pending_manual = manual
        self._local_fashion_pending_quiet = quiet
        self._local_fashion_status_var.set("正在应用本地外观…")

        def worker() -> None:
            ok = True
            mount_deferred = False
            messages: list[str] = []
            try:
                result = session.apply_local_fashion(head_id, body_id)
                if not result.get("ok"):
                    ok = False
                    messages.append(str(result.get("reason") or "时装应用失败"))
                weapon_result = session.apply_local_weapon(weapon_id)
                if not weapon_result.get("ok"):
                    ok = False
                    messages.append(str(weapon_result.get("reason") or "武器应用失败"))
                mount_ok = False
                mount_error = ""
                attempt = 0
                while attempt < 4:
                    try:
                        mount_result = session.apply_local_mount(mount_id)
                        if mount_result.get("ok"):
                            deferred = bool(mount_result.get("deferred"))
                            real_mount = int(mount_result.get("real_mount") or 0)
                            if deferred and real_mount > 0 and attempt < 3:
                                # 真实坐骑刚创建/切换中，短时间补一次，避免停在游戏原坐骑。
                                attempt += 1
                                time.sleep(0.5)
                                continue
                            mount_ok = True
                            mount_deferred = deferred
                            break
                        mount_error = str(mount_result.get("reason") or "坐骑应用失败")
                    except Exception as exc:  # noqa: BLE001
                        mount_error = str(exc)
                    if attempt < 2:
                        attempt += 1
                        time.sleep(0.8)
                        continue
                    break
                if not mount_ok:
                    ok = False
                    messages.append(mount_error or "坐骑应用失败")
            except Exception as exc:  # noqa: BLE001
                ok = False
                messages.append(str(exc))
            message = ("已应用本地外观；坐骑将在骑乘后显示" if mount_deferred
                       else "已应用本地外观") if ok else "；".join(messages) or "应用失败"
            try:
                self.after(0, self._finish_local_fashion_apply, ok, message, key, manual, quiet)
            except tk.TclError:
                pass

        threading.Thread(
            target=worker,
            daemon=True,
            name=f"local-fashion-{session.pid}",
        ).start()

    def _finish_local_fashion_apply(
        self,
        ok: bool,
        message: str,
        key: tuple[int, int, int] | None,
        manual: bool,
        quiet: bool = False,
    ) -> None:
        self._local_fashion_busy = False
        try:
            if ok:
                resolved_key = key
                if resolved_key is None and self._local_fashion_settings.get("enabled"):
                    snapshot = self.session.snapshot()
                    scene = int(getattr(self.session, "_scene_address", 0) or 0)
                    if scene and snapshot.map_id:
                        resolved_key = (
                            int(getattr(snapshot, "pid", self.session.pid)),
                            scene,
                            int(snapshot.map_id),
                        )
                self._local_fashion_applied_key = resolved_key
                self._local_fashion_status_var.set(message)
            else:
                self._local_fashion_status_var.set(f"{message}（稍后自动重试）" if not manual else message)
            if not quiet:
                stamp = time.strftime("%H:%M:%S")
                self._records.append((stamp, "本地时装", message))
                self._render_records()
        except tk.TclError:
            pass

    def _on_real_mount_state_changed(self, mounted: bool) -> None:
        """真实上马完成后补一次本地外观；不做循环检查。"""
        if not mounted:
            return
        if not self._local_fashion_settings.get("enabled"):
            return
        try:
            self.after(0, self._schedule_local_fashion_after_mount, 0)
        except tk.TclError:
            pass

    def _schedule_local_fashion_after_mount(self, attempt: int = 0) -> None:
        if not self._local_fashion_settings.get("enabled"):
            return
        if self._local_fashion_busy:
            # 上马事件撞上正在应用的外观时短暂等待，不直接丢弃这次补外观。
            if attempt < 6:
                try:
                    self.after(500, self._schedule_local_fashion_after_mount, attempt + 1)
                except tk.TclError:
                    pass
            return
        try:
            self.after(400, self._reapply_local_fashion_after_mount)
        except tk.TclError:
            pass

    def _reapply_local_fashion_after_mount(self) -> None:
        if self._local_fashion_busy or not self._local_fashion_settings.get("enabled"):
            return
        self._start_local_fashion_apply(manual=False, key=None, quiet=True)

    def _maybe_auto_apply_local_fashion(self, snapshot: Any) -> None:
        settings = self._local_fashion_settings
        if not settings.get("enabled"):
            return
        if (settings.get("head_id", 0) <= 0 and settings.get("body_id", 0) <= 0
                and settings.get("weapon_id", 0) <= 0 and settings.get("mount_id", 0) <= 0):
            return
        if getattr(snapshot, "phase", None) != SessionPhase.READY:
            return
        if not getattr(snapshot, "map_id", 0) or getattr(snapshot, "position", None) is None:
            return
        scene = int(getattr(self.session, "_scene_address", 0) or 0)
        if not scene:
            return
        key = (int(getattr(snapshot, "pid", self.session.pid)), scene, int(getattr(snapshot, "map_id", 0) or 0))
        now = time.monotonic()
        if key == self._local_fashion_applied_key:
            return
        if self._local_fashion_busy or now - self._local_fashion_last_attempt < 5.0:
            return
        self._local_fashion_last_attempt = now
        self._start_local_fashion_apply(manual=False, key=key)

    def _on_settings_tab_changed(self, event: Any) -> None:
        if event.widget is self._tabs:
            if self._tabs.select() != str(self._settings_page):
                return
        elif event.widget is self._settings_tabs:
            if (self._tabs.select() != str(self._settings_page)
                    or self._settings_tabs.select() != str(self._hotkeys_page)):
                return
        else:
            return
        if self._hotkey_hook is not None:
            for action, value in self._hotkey_hook.bindings().items():
                self._hotkey_vars[action].set(value)

    def _capture_hotkey(self, event: Any, action: str) -> str:
        from app.core.hotkey_config import format_keypress
        value = format_keypress(int(event.keycode), int(event.state))
        if value is not None:
            self._hotkey_vars[action].set(value)
        return "break"

    def _default_hotkeys(self) -> None:
        from app.core.hotkey_config import defaults
        from app.core.build_profile import is_source_runtime
        values = defaults(0x7b if is_source_runtime() else 0x2e)
        for action, value in values.items():
            self._hotkey_vars[action].set(value)

    def _save_hotkeys(self) -> None:
        from app.core.hotkey_config import save
        try:
            if self._hotkey_hook is None:
                raise ValueError("快捷键宿主不可用")
            values = save({action: var.get() for action, var in self._hotkey_vars.items()})
            self._hotkey_hook.set_bindings(values)
            self._refresh_range_farm_button_text()
            for action, value in values.items():
                self._hotkey_vars[action].set(value)
            messagebox.showinfo("快捷键设置", "已保存并立即生效。")
        except (ValueError, OSError) as exc:
            messagebox.showerror("快捷键设置", str(exc))

    def _build_pk_card(self, parent: tk.Misc) -> None:
        card = ttk.LabelFrame(parent, text="PK辅助", padding=12)
        card.grid(row=0, column=0, sticky="new")
        card.columnconfigure(1, weight=1)
        ttk.Label(card, text="锁人名单").grid(row=0, column=0, sticky="w")
        names = ttk.Entry(card, textvariable=self._pk_names_var)
        names.grid(row=0, column=1, sticky="ew", padx=8)
        ttk.Button(card, text="+", width=3, command=self._add_selected_pk_name).grid(
            row=0, column=2, sticky="e")
        ttk.Button(card, text="刷新仇人", width=9, command=self._refresh_pk_enemies).grid(
            row=0, column=3, sticky="e", padx=(6, 0))
        ttk.Label(card, text="范围（米）").grid(row=1, column=0, sticky="w", pady=8)
        radius = ttk.Entry(card, textvariable=self._pk_range_var, width=10)
        radius.grid(row=1, column=1, sticky="w", padx=8)
        ttk.Button(card, text="保存名单和范围", command=self._apply_pk).grid(row=2, column=1, sticky="w", padx=8)
        ttk.Checkbutton(card, text="开启锁人", variable=self._pk_lock_var,
                        command=self._apply_pk).grid(row=3, column=0, columnspan=2, sticky="w", pady=8)
        ttk.Label(card, text="名单按逗号分隔，锁人只锁名单内目标；Tab 在名单内切换目标，"
                            "Shift+Tab 临时切到附近最近的玩家（含名单外）。"
                            "Esc 清掉当前选中并保持清空，再按 Tab 重新锁定；"
                            "快捷键在设置中修改。+ 添加当前选中玩家，刷新仇人把关系列表里的仇人追加到名单后面。",
                  wraplength=600).grid(row=4, column=0, columnspan=4, sticky="w")
        ttk.Label(card, textvariable=self._pk_status_var).grid(row=5, column=0, columnspan=2, sticky="w", pady=8)
        ttk.Label(card, text="自动反击：按「记录」频道中玩家打中我的次数判断（可设 1~5 次）。"
                            "达到次数且对方在攻击范围内才反击。对方停手 20 秒、走远或切图后回挂机。",
                  wraplength=600).grid(
            row=6, column=0, columnspan=2, sticky="w")

    def _apply_counter_attack(self) -> None:
        """保存自动反击开关和“被攻击几次后反击”。"""
        try:
            hits = int(str(self._counter_hits_var.get() or "2").strip())
        except ValueError:
            hits = 2
        hits = min(5, max(1, hits))
        self._counter_hits_var.set(str(hits))
        enabled = bool(self._counter_attack_var.get())
        setter = getattr(self.session, "set_counter_attack", None)
        if callable(setter):
            try:
                setter(enabled, hits)
            except ValueError as exc:
                messagebox.showerror("自动反击", str(exc))
                return
        # 只改反击两项，其余设置从文件读回来原样保存，避免被默认值覆盖。
        existing = _load_farm_settings()
        _save_farm_settings(
            existing["name_filter"], existing["elite_mode"], existing["hate_radius"],
            existing["range_limit"],
            auto_place=existing["auto_place"],
            remote_attack_range=existing["remote_attack_range"],
            auto_meditate=existing["auto_meditate"],
            last_hit=existing["last_hit"],
            meditation_threshold=existing["meditation_threshold"],
            auto_heal=existing["auto_heal"],
            heal_threshold=existing["heal_threshold"],
            place_delay=existing["place_delay"],
            place_keep=existing["place_keep"],
            reuse_existing=existing["reuse_existing"],
            wander=existing["wander"],
            line_auto=existing["line_auto"],
            line_interval_min=existing["line_interval_min"],
            counter_attack=enabled, counter_hits=hits)

    def _apply_loot_drops(self) -> None:
        """保存“自动拾取掉落盒”开关，其余设置原样保留。"""
        enabled = bool(self._loot_drops_var.get())
        setter = getattr(self.session, "set_farm_loot_drops", None)
        if callable(setter):
            setter(enabled)
        existing = _load_farm_settings()
        _save_farm_settings(
            existing["name_filter"], existing["elite_mode"], existing["hate_radius"],
            existing["range_limit"],
            auto_place=existing["auto_place"],
            remote_attack_range=existing["remote_attack_range"],
            auto_meditate=existing["auto_meditate"],
            last_hit=existing["last_hit"],
            meditation_threshold=existing["meditation_threshold"],
            auto_heal=existing["auto_heal"],
            heal_threshold=existing["heal_threshold"],
            place_delay=existing["place_delay"],
            place_keep=existing["place_keep"],
            reuse_existing=existing["reuse_existing"],
            wander=existing["wander"],
            line_auto=existing["line_auto"],
            line_interval_min=existing["line_interval_min"],
            loot_drops=enabled)

    def _add_selected_pk_name(self) -> None:
        name = self.session.current_selected_player_name()
        if not name:
            messagebox.showinfo("PK辅助", "当前没有选中的玩家")
            return
        raw = str(self._pk_names_var.get() or "").strip()
        normalized = raw.replace("，", ",").replace("；", ",").replace(";", ",").replace("\n", ",")
        existing = {part.strip().casefold() for part in normalized.split(",") if part.strip()}
        if name.casefold() in existing:
            return
        separator = "" if not raw or raw[-1] in ",，;；\n" else ","
        self._pk_names_var.set(f"{raw}{separator}{name}")
        self._apply_pk()

    def _refresh_pk_enemies(self) -> None:
        """把关系列表里的仇人追加到名单后面，已有的不重复。"""
        try:
            enemies = self.session.enemy_names()
        except Exception as exc:  # noqa: BLE001 — 读取失败只提示，不改名单。
            messagebox.showerror("PK辅助", f"读取仇人失败：{exc}")
            return
        raw = str(self._pk_names_var.get() or "").strip()
        normalized = raw.replace("，", ",").replace("；", ",").replace(";", ",").replace("\n", ",")
        existing = [part.strip() for part in normalized.split(",") if part.strip()]
        seen = {name.casefold() for name in existing}
        added = [name for name in enemies if name.casefold() not in seen]
        if not added:
            self._pk_status_var.set("关系列表里没有新的仇人" if enemies else "关系列表里没有仇人")
            return
        self._pk_names_var.set(",".join([*existing, *added]))
        self._apply_pk()
        self._pk_status_var.set(f"已追加仇人：{'、'.join(added)}")

    def toggle_pk_lock(self) -> None:
        self._pk_lock_var.set(not self._pk_lock_var.get())
        self._apply_pk()

    def _apply_pk(self) -> None:
        try:
            radius = float(self._pk_range_var.get())
            if not math.isfinite(radius) or not 0 < radius <= 1000:
                raise ValueError("范围必须大于 0 且不超过 1000 米")
            names = self._pk_names_var.get().strip()
            if self._pk_lock_var.get() and not names:
                raise ValueError("请先填写锁人名单")
            self.session.pk_assist.configure(self._pk_lock_var.get(), names, radius)
            self._pk_settings_path.parent.mkdir(parents=True, exist_ok=True)
            self._pk_settings_path.write_text(json.dumps({"names": names, "range": radius}, ensure_ascii=False), encoding="utf-8")
            self._pk_status_var.set("锁人：已开启" if self._pk_lock_var.get() else "锁人：未开启")
        except (ValueError, OSError) as exc:
            self._pk_lock_var.set(False)
            self.session.pk_assist.configure(False, "", 30)
            self._pk_status_var.set(f"锁人未开启：{exc}")

    def _build_header(self, parent: tk.Misc) -> None:
        header = ttk.Frame(parent, padding=(10, 6))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(2, weight=1)
        self._phase_label = tk.Label(
            header,
            text="● 正在注入",
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        self._phase_label.grid(row=0, column=0, sticky="w", padx=(0, 16))
        self._role_var = tk.StringVar(value="角色：读取中")
        ttk.Label(header, textvariable=self._role_var, style="Muted.TLabel").grid(
            row=0, column=1, sticky="w", padx=(0, 16)
        )
        self._map_var = tk.StringVar(value="地图：未识别")
        ttk.Label(header, textvariable=self._map_var, style="Muted.TLabel").grid(
            row=0, column=2, sticky="w", padx=(0, 16)
        )
        self._xyz_var = tk.StringVar(value="坐标：--")
        ttk.Label(header, textvariable=self._xyz_var, style="Muted.TLabel").grid(
            row=0, column=3, sticky="e"
        )
        ttk.Button(header, text="重新初始化", command=self._reinitialize, width=10).grid(
            row=0, column=4, padx=(12, 0)
        )

    def _build_common_page(self, parent: tk.Misc) -> None:
        parent.columnconfigure(0, weight=3)
        parent.columnconfigure(1, weight=2)
        left = ttk.Frame(parent)
        right = ttk.Frame(parent)
        left.grid(row=0, column=0, sticky="new", padx=(0, 5))
        right.grid(row=0, column=1, sticky="new", padx=(5, 0))
        for column in (left, right):
            column.columnconfigure(0, weight=1)

        self._build_teleport_card(left)
        self._build_map_card(left)
        self._build_camera_card(right)
        self._build_speed_card(right)
        self._build_quick_farm_card(right)

        card = ttk.LabelFrame(parent, text="常用开关", style="Card.TLabelframe", padding=(10, 5))
        card.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        card.columnconfigure(1, weight=1)
        ttk.Checkbutton(card, text="锁人", variable=self._pk_lock_var,
                        command=self._apply_pk).grid(row=0, column=0, sticky="w", padx=(0, 14))
        ttk.Checkbutton(card, text="自动拾取（自己／队伍）", variable=self._loot_drops_var,
                        command=self._apply_loot_drops).grid(row=0, column=1, sticky="w")
        ttk.Checkbutton(card, text="自动反击", variable=self._counter_attack_var,
                        command=self._apply_counter_attack).grid(row=0, column=2, padx=(12, 8))
        ttk.Label(card, text="被攻击", style="Muted.TLabel").grid(row=0, column=3)
        ttk.Spinbox(card, from_=1, to=5, width=3, textvariable=self._counter_hits_var,
                    command=self._apply_counter_attack).grid(row=0, column=4, padx=4)
        ttk.Label(card, text="次后反击", style="Muted.TLabel").grid(row=0, column=5)

    def _build_teleport_card(self, parent: tk.Misc) -> None:
        card = ttk.LabelFrame(parent, text="瞬移", style="Card.TLabelframe", padding=(10, 8))
        card.grid(row=0, column=0, sticky="ew")
        card.columnconfigure(1, weight=1)

        ttk.Label(card, text="向前距离").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self._forward_var = tk.StringVar(value="5")
        ttk.Entry(card, textvariable=self._forward_var, width=8, style="Uniform.TEntry").grid(
            row=0, column=1, sticky="w", pady=(0, 5))
        self._forward_btn = ttk.Button(
            card, text="向前传送", style="Uniform.TButton", command=self._do_forward,
        )
        self._forward_btn.grid(row=0, column=2, sticky="ew", pady=(0, 5))

        ttk.Label(card, text="预设点位").grid(row=1, column=0, sticky="w", padx=(0, 8))
        self._preset_combo = ttk.Combobox(
            card, textvariable=self._preset_var, state="disabled", width=14, style="Uniform.TCombobox",
        )
        self._preset_combo.grid(row=1, column=1, sticky="ew", padx=(0, 8), pady=(0, 5))
        self._preset_combo.bind("<<ComboboxSelected>>", self._on_preset_selected)
        self._preset_btn = ttk.Button(
            card, text="瞬移至预设", style="Uniform.TButton", command=self._do_preset_teleport,
            state="disabled",
        )
        self._preset_btn.grid(row=1, column=2, sticky="ew", pady=(0, 5))

        coords = ttk.Frame(card)
        coords.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(1, 5))
        for i, (axis, variable) in enumerate(zip("XYZ", (self._x_var, self._y_var, self._z_var))):
            coords.columnconfigure(i * 2 + 1, weight=1, uniform="coordinates")
            ttk.Label(coords, text=axis, style="Muted.TLabel").grid(row=0, column=i * 2, padx=(0, 4))
            ttk.Entry(coords, textvariable=variable, width=8, style="Uniform.TEntry").grid(
                row=0, column=i * 2 + 1, sticky="ew", padx=(0, 8 if i < 2 else 0))

        actions = ttk.Frame(card)
        actions.grid(row=3, column=0, columnspan=3, sticky="ew")
        actions.columnconfigure((0, 1), weight=1, uniform="actions")
        self._coord_btn = ttk.Button(
            actions, text="瞬移到坐标", style="Uniform.TButton", command=self._do_coordinates,
            state="disabled",
        )
        self._coord_btn.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self._restore_btn = ttk.Button(
            actions, text="复原坐标", style="Uniform.TButton", command=self._do_restore,
            state="disabled",
        )
        self._restore_btn.grid(row=0, column=1, sticky="ew", padx=(4, 0))

    def _build_map_card(self, parent: tk.Misc) -> None:
        card = ttk.LabelFrame(parent, text="地图与线路", style="Card.TLabelframe", padding=(10, 8))
        card.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        card.columnconfigure((0, 1), weight=1, uniform="map_controls")
        ttk.Checkbutton(card, text="双击飞行", variable=self._bigmap_var,
                        command=self._on_bigmap_toggle).grid(row=0, column=0, sticky="w")
        ttk.Checkbutton(card, text="双击寻路", variable=self._walk_click_var,
                        command=self._on_walk_click_toggle).grid(row=0, column=1, sticky="w", padx=(4, 0))
        _wrap_label(ttk.Label(card, textvariable=self._bigmap_status_var, style="Muted.TLabel"),
                    initial=250, maximum=520).grid(row=1, column=0, columnspan=2, sticky="ew", pady=(2, 4))
        self._bigmap_refresh_btn = ttk.Button(card, text="重新识别地图", command=self._on_bigmap_refresh)
        self._bigmap_refresh_btn.grid(row=2, column=0, sticky="ew", padx=(0, 4))
        ttk.Button(card, text="停止寻路", command=self._stop_walk).grid(
            row=2, column=1, sticky="ew", padx=(4, 0))
        self._bigmap_annotate_btn = ttk.Button(
            card, text="标注采集点 ▾", command=self._show_bigmap_annotation_menu)
        self._bigmap_annotate_btn.grid(
            row=3, column=0, sticky="ew", padx=(0, 4), pady=(4, 0))
        self._bigmap_annotation_menu = tk.Menu(self._bigmap_annotate_btn, tearoff=False)
        for choice in BIGMAP_ANNOTATION_CHOICES:
            if choice is None:
                self._bigmap_annotation_menu.add_separator()
                continue
            category, label = choice
            self._bigmap_annotation_menu.add_command(
                label=label,
                command=lambda selected=category: self._on_bigmap_annotations(
                    categories=(selected,)),
            )
        ttk.Button(card, text="清除标注", command=lambda: self._on_bigmap_annotations(clear=True)).grid(
            row=3, column=1, sticky="ew", padx=(4, 0), pady=(4, 0))
        ttk.Separator(card).grid(row=4, column=0, columnspan=2, sticky="ew", pady=(6, 5))
        line = ttk.Frame(card)
        line.grid(row=5, column=0, sticky="w")
        ttk.Label(line, text="目标线路").pack(side="left", padx=(0, 6))
        self._line_var = tk.StringVar(value="37")
        ttk.Entry(line, textvariable=self._line_var, width=6, style="Uniform.TEntry").pack(side="left")
        self._line_btn = ttk.Button(card, text="切换线路", command=self._do_switch_line, state="disabled")
        self._line_btn.grid(row=5, column=1, sticky="ew", padx=(4, 0))

    def _build_camera_card(self, parent: tk.Misc) -> None:
        card = ttk.LabelFrame(parent, text="视高", style="Card.TLabelframe", padding=(10, 8))
        card.grid(row=0, column=0, sticky="ew")
        card.columnconfigure(0, weight=1)
        ttk.Label(card, textvariable=self._camera_target_var).grid(row=0, column=0, columnspan=2, sticky="w")

        self._camera_slider = ttk.Scale(
            card, from_=HEIGHT_MIN, to=HEIGHT_MAX, orient="horizontal",
            style="Slim.Horizontal.TScale", command=self._on_camera_slider,
        )
        self._camera_slider.set(HEIGHT_DEFAULT)
        self._camera_slider.grid(row=1, column=0, sticky="ew", padx=(0, 8), pady=4)
        self._camera_slider.bind("<ButtonPress-1>", self._start_camera_drag)
        self._camera_slider.bind("<ButtonRelease-1>", self._camera_commit)
        self._reset_camera_btn = ttk.Button(
            card, text="重置视高", command=self._reset_camera_height, state="disabled",
        )
        self._reset_camera_btn.grid(row=1, column=1, pady=4)
        ttk.Label(card, text=f"{HEIGHT_MIN:g}–{HEIGHT_MAX:g} · 松手后应用", style="Muted.TLabel").grid(
            row=2, column=0, columnspan=2, sticky="w")

    def _build_speed_card(self, parent: tk.Misc) -> None:
        card = ttk.LabelFrame(parent, text="速度调节", style="Card.TLabelframe", padding=(10, 8))
        card.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        card.columnconfigure(0, weight=1)
        self._speed_target_var = tk.StringVar(value="目标：未设置 / 原始：--")
        ttk.Label(card, textvariable=self._speed_target_var).grid(row=0, column=0, columnspan=2, sticky="w")

        self._speed_slider = ttk.Scale(
            card, from_=SPEED_MIN, to=SPEED_MAX, orient="horizontal",
            style="Slim.Horizontal.TScale", command=self._on_speed_slider,
        )
        self._speed_slider.set(SPEED_DEFAULT)
        self._speed_slider.grid(row=1, column=0, sticky="ew", padx=(0, 8), pady=4)
        self._speed_slider.bind("<ButtonPress-1>", self._start_speed_drag)
        self._speed_slider.bind("<ButtonRelease-1>", self._speed_commit)
        self._speed_toggle_btn = ttk.Button(
            card, text="开启加速", command=self._toggle_speed, state="disabled",
        )
        self._speed_toggle_btn.grid(row=1, column=1, pady=4)
        ttk.Label(card, text="拖动选择目标速度", style="Muted.TLabel").grid(
            row=2, column=0, columnspan=2, sticky="w")

    def _build_quick_farm_card(self, parent: tk.Misc) -> None:
        card = ttk.LabelFrame(parent, text="范围挂机", style="Card.TLabelframe", padding=(10, 8))
        card.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        card.columnconfigure(0, weight=1)
        ttk.Label(card, textvariable=self._range_farm_status_var).grid(
            row=0, column=0, sticky="w")
        self._quick_range_farm_btn = ttk.Button(
            card, textvariable=self._range_farm_button_var, style="Uniform.TButton",
            command=self.toggle_range_farm_shortcut, state="disabled",
        )
        self._quick_range_farm_btn.grid(row=1, column=0, sticky="ew", pady=(6, 4))
        ttk.Label(card, text="切换时一并停止原地挂机", style="Muted.TLabel").grid(
            row=2, column=0, sticky="w")
        self._refresh_range_farm_button_text()

    def _refresh_range_farm_button_text(self) -> None:
        from app.core.hotkey_config import defaults

        bindings = self._hotkey_hook.bindings() if self._hotkey_hook else defaults()
        display_names = {"CTRL": "Ctrl", "ALT": "Alt", "SHIFT": "Shift"}
        shortcut = "+".join(display_names.get(part, part) for part in bindings["range_farm"].split("+"))
        action = "关闭范围挂机" if self._range_farm_enabled else "开启范围挂机"
        text = f"{action}（{shortcut}）"
        if self._range_farm_button_var.get() != text:
            self._range_farm_button_var.set(text)

    def _build_flight_card(self, parent: tk.Misc) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(2, weight=1)

        ttk.Label(
            parent, textvariable=self._flight_status_var, style="Muted.TLabel"
        ).grid(row=0, column=0, sticky="w", pady=(0, 6))

        form = ttk.Frame(parent)
        form.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="点位名称").grid(row=0, column=0, sticky="w")
        self._flight_name_entry = ttk.Entry(
            form, textvariable=self._flight_name_var, style="Uniform.TEntry"
        )
        self._flight_name_entry.grid(row=0, column=1, sticky="ew", padx=(6, 8))
        self._flight_capture_btn = ttk.Button(
            form,
            text="记录当前位置",
            style="Uniform.TButton",
            command=self._do_capture_flight_point,
            state="disabled",
        )
        self._flight_capture_btn.grid(row=0, column=2, padx=(0, 6))
        self._flight_refresh_btn = ttk.Button(
            form, text="刷新", style="Uniform.TButton", command=self._refresh_flight_points_current
        )
        self._flight_refresh_btn.grid(row=0, column=3)

        tree_frame = ttk.Frame(parent)
        tree_frame.grid(row=2, column=0, sticky="nsew")
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        self._flight_tree = ttk.Treeview(
            tree_frame,
            columns=("name", "position", "updated"),
            show="headings",
            selectmode="browse",
            height=9,
        )
        for key, label, width in (
            ("name", "名称", 220),
            ("position", "坐标", 230),
            ("updated", "更新时间", 180),
        ):
            self._flight_tree.heading(key, text=label)
            self._flight_tree.column(key, width=width, anchor="w")
        self._flight_tree.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(tree_frame, orient="vertical", command=self._flight_tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self._flight_tree.configure(yscrollcommand=scrollbar.set)

        actions = ttk.Frame(parent)
        actions.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        self._flight_teleport_btn = ttk.Button(
            actions,
            text="瞬移到选中",
            style="Uniform.TButton",
            command=self._do_flight_teleport,
            state="disabled",
        )
        self._flight_teleport_btn.pack(side="left")
        self._flight_delete_btn = ttk.Button(
            actions,
            text="删除选中",
            style="Uniform.TButton",
            command=self._do_delete_flight_point,
            state="disabled",
        )
        self._flight_delete_btn.pack(side="left", padx=(8, 0))
        ttk.Label(
            actions,
            text="同名点位保存会更新坐标；只写 custom_flight_points.json，不影响 NPC 导出。",
            style="Muted.TLabel",
        ).pack(side="left", padx=(12, 0))



    def _build_remote_operations(self, parent: tk.Misc) -> None:
        tabs = ttk.Notebook(parent)
        tabs.grid(row=0, column=0, sticky="nsew")
        for kind, label in (("grocery", "杂货店"), ("gem", "宝石兑换"), ("books", "万卷书童")):
            frame = ttk.Frame(tabs, padding=6)
            frame.columnconfigure(1, weight=1)
            frame.rowconfigure(1, weight=1)
            tabs.add(frame, text=label)
            ttk.Label(frame, text="分类").grid(row=0, column=0, sticky="w")
            category = tk.StringVar(value="全部")
            combo = ttk.Combobox(frame, textvariable=category, state="readonly", width=20)
            combo.grid(row=0, column=1, sticky="w", padx=8)
            if kind == "grocery":
                def record_npc(state=None):
                    try:
                        map_id, _ = self.session.record_grocery_npc()
                        messagebox.showinfo("记录杂货商", f"已记录{"清河村" if map_id == 101 else "无双城"}杂货商。", parent=self)
                    except Exception as exc:
                        messagebox.showerror("记录杂货商", str(exc), parent=self)
                ttk.Button(frame, text="记录杂货商", command=record_npc).grid(row=0, column=1, sticky="e")
            table_frame = ttk.Frame(frame)
            table_frame.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=6)
            table_frame.columnconfigure(0, weight=1)
            table_frame.rowconfigure(0, weight=1)
            tree = ttk.Treeview(table_frame, columns=("category", "name", "count", "material"),
                                show="headings", selectmode="browse")
            for col, title, width in (("category", "分类", 120), ("name", "商品", 210),
                                      ("count", "获得数量", 80), ("material", "主要材料", 210)):
                tree.heading(col, text=title)
                tree.column(col, width=width, minwidth=60)
            tree.grid(row=0, column=0, sticky="nsew")
            scroll = ttk.Scrollbar(table_frame, orient="vertical", command=tree.yview)
            scroll.grid(row=0, column=1, sticky="ns")
            horizontal = ttk.Scrollbar(table_frame, orient="horizontal", command=tree.xview)
            horizontal.grid(row=1, column=0, sticky="ew")
            tree.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
            status = tk.StringVar(value="正在读取商品配置…")
            ttk.Label(frame, textvariable=status, style="Muted.TLabel", wraplength=650).grid(
                row=2, column=0, columnspan=2, sticky="w")
            try:
                from tools.remote_catalog import load_remote_catalog
                rows = load_remote_catalog(kind)
                combo.configure(values=("全部", *sorted({r["category"] for r in rows})))
                status.set("右键商品购买或兑换；价格及其他费用以游戏内为准。")
            except Exception as exc:
                rows = []
                combo.configure(values=("全部",))
                status.set(f"商品读取失败：{exc}")
            def refresh(*_, items=rows, selection=category, target=tree):
                target.delete(*target.get_children())
                for item in items:
                    if selection.get() != "全部" and item["category"] != selection.get():
                        continue
                    material = f"{item['material']} × {item['cost']}" if item["material"] else "请查看游戏价格"
                    target.insert("", "end", iid=str(item["id"]), values=(item["category"], item["name"], item["count"], material))
            combo.bind("<<ComboboxSelected>>", refresh)
            menu = tk.Menu(tree, tearoff=False)
            def open_menu(event, target=tree, popup=menu):
                item_id = target.identify_row(event.y)
                if not item_id:
                    return
                target.selection_set(item_id)
                popup.update_idletasks()
                x = min(event.x_root, popup.winfo_screenwidth() - popup.winfo_reqwidth() - 8)
                y = min(event.y_root, popup.winfo_screenheight() - popup.winfo_reqheight() - 8)
                try:
                    popup.tk_popup(max(0, x), max(0, y))
                finally:
                    popup.grab_release()
            menu.add_command(label="购买…" if kind == "grocery" else "兑换…",
                             command=lambda target=tree, items=rows, k=kind, state=status:
                             self._remote_exchange_selected(k, target, items, state))
            tree.bind("<Button-3>", open_menu)
            refresh()

    def _remote_exchange_selected(self, kind: str, tree: ttk.Treeview, rows: list[dict], status: tk.StringVar) -> None:
        if getattr(self, "_remote_exchange_busy", False):
            status.set("上一笔请求尚未结束。")
            return
        selected = tree.selection()
        row = next((item for item in rows if selected and str(item["id"]) == selected[0]), None)
        if not row:
            return
        grocery = kind == "grocery"
        action = "购买" if grocery else "兑换"
        dialog = tk.Toplevel(self)
        dialog.title(action)
        dialog.transient(self)
        dialog.resizable(False, False)
        dialog.columnconfigure(1, weight=1)
        ttk.Label(dialog, text=f"商品：{row['name']}  × {row['count']}", padding=(12, 10)).grid(row=0, column=0, columnspan=2, sticky="w")
        details = "价格请查看游戏。" if grocery else f"主要材料：{row['material']} × {row['cost']}；其他费用以游戏内为准。"
        ttk.Label(dialog, text=details, padding=(12, 0), wraplength=390).grid(row=1, column=0, columnspan=2, sticky="w")
        ttk.Label(dialog, text=f"{action}次数", padding=(12, 8)).grid(row=2, column=0, sticky="w")
        qty = tk.StringVar(value="1")
        entry = ttk.Entry(dialog, textvariable=qty, width=10)
        entry.grid(row=2, column=1, sticky="w", padx=8)
        bound = tk.BooleanVar(value=True)
        if not grocery:
            ttk.Label(dialog, text="使用材料", padding=(12, 4)).grid(row=3, column=0, sticky="w")
            choices = ttk.Frame(dialog)
            choices.grid(row=3, column=1, sticky="w")
            ttk.Radiobutton(choices, text="绑定", variable=bound, value=True).pack(side="left")
            ttk.Radiobutton(choices, text="非绑定", variable=bound, value=False).pack(side="left", padx=8)
        feedback = tk.StringVar(value="")
        ttk.Label(dialog, textvariable=feedback, padding=(12, 2)).grid(row=4, column=0, columnspan=2, sticky="w")
        buttons = ttk.Frame(dialog, padding=10)
        buttons.grid(row=5, column=0, columnspan=2, sticky="e")
        def submit():
            try:
                count = int(qty.get())
                if not 1 <= count <= (999 if grocery else row["limit"]):
                    raise ValueError
            except ValueError:
                feedback.set(f"次数必须为 1 至 {999 if grocery else row['limit']} 的整数")
                return
            if getattr(self, "_remote_exchange_busy", False):
                feedback.set("上一笔请求尚未结束。")
                return
            self._remote_exchange_busy = True
            use_bound = bound.get()
            dialog.destroy()
            status.set(f"正在发送 {row['name']} × {count} {action}请求…")
            def work():
                failed = False
                try:
                    name = (self.session.remote_grocery_buy(row["id"], count) if grocery else
                            self.session.remote_exchange(kind, row["id"], count, use_bound))
                    message = f"已发送 {name} × {count} {action}请求；请在游戏中查看结果。"
                except Exception as exc:
                    failed = True
                    message = f"{action}未完成：{exc}"
                    self.session._log("远程操作", f"{row['name']} × {count} {message}")
                def finish():
                    self._remote_exchange_busy = False
                    status.set(message)
                    if failed:
                        messagebox.showerror("远程操作", message, parent=self)
                self.after(0, finish)
            threading.Thread(target=work, name="remote-operation", daemon=True).start()
        ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="left", padx=4)
        ttk.Button(buttons, text=action, command=submit).pack(side="left", padx=4)
        dialog.bind("<Return>", lambda event: submit())
        _center_dialog(dialog, self)
        entry.focus_set()

    def _build_daily_task_card(self, parent: tk.Misc) -> None:
        card = ttk.LabelFrame(parent, text="每日任务", style="Card.TLabelframe", padding=8)
        card.grid(row=0, column=0, sticky="ew")
        card.columnconfigure(2, weight=1)
        for row, (key, name) in enumerate(TASKS.items()):
            ttk.Checkbutton(card, text=name, variable=self._daily_selected[key],
                            command=self._save_daily_settings).grid(row=row, column=0, sticky="w", pady=5)
            if key == "guild":
                guild_type = ttk.Combobox(card, textvariable=self._daily_guild_type,
                                          values=GUILD_TYPES, state="readonly", width=12)
                guild_type.grid(row=row, column=1, padx=8, sticky="w")
                guild_type.bind("<<ComboboxSelected>>", lambda _event: self._save_daily_settings())
            elif key in ("battle", "privilege"):
                ttk.Button(card, text="商品配置…", command=lambda k=key: self._daily_catalog(k)).grid(
                    row=row, column=1, padx=8, sticky="w")
            ttk.Label(card, textvariable=self._daily_states[key], wraplength=360).grid(
                row=row, column=2, sticky="w")
        self._daily_toggle_btn = ttk.Button(parent, text="开启每日任务", command=self._toggle_daily_tasks)
        self._daily_toggle_btn.grid(row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Label(parent, text="未验证的游戏操作不会执行；任务状态会显示具体原因。",
                  style="Muted.TLabel", wraplength=700).grid(row=2, column=0, sticky="w", pady=(8, 0))

    def _daily_catalog(self, key: str) -> None:
        try:
            if key == "battle":
                from tools.battle_catalog import load_battle_catalog
                rows = load_battle_catalog()
                configured = self._daily_battle_items
                title = "战令券兑换配置"
            elif key == "privilege":
                from tools.privilege_catalog import load_privilege_catalog
                rows = load_privilege_catalog()
                configured = self._daily_privilege_items
                title = "积分券兑换配置"
            else:
                return
        except Exception as exc:
            messagebox.showerror("商品配置", str(exc), parent=self)
            return
        window = tk.Toplevel(self)
        window.title(title)
        window.transient(self)
        window.columnconfigure(0, weight=1)
        ttk.Label(window, text="填写兑换次数；每次获得的道具数量见商品说明。0 表示不兑换。", padding=8).grid(row=0, column=0, columnspan=2, sticky="w")
        canvas = tk.Canvas(window, width=480, height=290, highlightthickness=0)
        canvas.grid(row=1, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(window, orient="vertical", command=canvas.yview)
        scrollbar.grid(row=1, column=1, sticky="ns")
        canvas.configure(yscrollcommand=scrollbar.set)
        window.bind("<MouseWheel>", lambda event: canvas.yview_scroll(-int(event.delta / 120), "units"))
        content = ttk.Frame(canvas)
        canvas.create_window((0, 0), window=content, anchor="nw")
        content.bind("<Configure>", lambda event: canvas.configure(scrollregion=canvas.bbox("all")))
        from tools.daily_exchange_history import ExchangeHistory
        if not hasattr(self.session, "_daily_exchange_history"):
            self.session._daily_exchange_history = ExchangeHistory()
        history = self.session._daily_exchange_history
        role = "session"
        variables = {}
        count_variables = []
        window._daily_count_variables = count_variables
        for index, row in enumerate(rows, 1):
            ttk.Label(content, text=row["name"]).grid(row=index, column=0, sticky="w", padx=8, pady=3)
            ttk.Label(content, text=f"{row['cost']}券 / {row['item_count']}个 · 上限{row['limit']}").grid(row=index, column=1, sticky="w", padx=8)
            var = tk.StringVar(value=str(configured.get(str(row["id"]), 0)))
            variables[row["id"]] = (var, row["limit"])
            ttk.Entry(content, textvariable=var, width=6).grid(row=index, column=2, padx=(8, 2))
            ttk.Button(content, text="↑", width=3,
                       command=lambda value=var, limit=row["limit"]: value.set(str(limit))).grid(
                           row=index, column=3, padx=(0, 8))
            if history and role:
                try:
                    sent, pending = history.get(role, key, row["id"])
                    status = tk.StringVar()
                    count_variables.append(status)
                    def update_count(*_, value=var, label=status, count=sent, unknown=pending):
                        label.set(f"{count}/{value.get()}" + (" 待核实" if unknown else ""))
                    var.trace_add("write", update_count)
                    update_count()
                    ttk.Label(content, textvariable=status).grid(row=index, column=4, sticky="w")
                except (OSError, ValueError, TypeError):
                    ttk.Label(content, text="记录不可读").grid(row=index, column=4, sticky="w")

        def save() -> None:
            try:
                values = {str(item_id): int(var.get()) for item_id, (var, _) in variables.items()}
                if any(value < 0 or value > variables[int(item_id)][1] for item_id, value in values.items()):
                    raise ValueError("数量必须介于 0 和商品配置上限之间")
                values = {item_id: value for item_id, value in values.items() if value}
                if key == "battle":
                    self._daily_battle_items = values
                else:
                    self._daily_privilege_items = values
                save_daily_settings(self._daily_settings())
            except (ValueError, OSError) as exc:
                messagebox.showerror("商品配置", str(exc), parent=window)
                return
            window.destroy()
        note = ("右侧为本次运行已发送/配置次数；↑ 填入配置上限。\n" +
                ("使用绑定战令券，兑换结果请查看游戏。" if key == "battle" else
                 "使用绑定积分券，兑换结果请查看游戏。"))
        ttk.Label(window, text=note, padding=8).grid(row=2, column=0, columnspan=2, sticky="w")
        ttk.Button(window, text="保存", command=save).grid(row=3, column=1, padx=8, pady=8)
        _center_dialog(window, self)

    def _save_daily_settings(self) -> None:
        try:
            save_daily_settings(self._daily_settings())
        except OSError as exc:
            messagebox.showerror("每日任务", f"保存设置失败：{exc}", parent=self)

    def _daily_settings(self) -> dict[str, Any]:
        return {"selected": {key: var.get() for key, var in self._daily_selected.items()},
                "guild_type": self._daily_guild_type.get(), "battle_items": dict(self._daily_battle_items),
                "privilege_items": dict(self._daily_privilege_items)}

    def _toggle_daily_tasks(self) -> None:
        if self._daily_enabled:
            self.session.stop_task_automation()
            self._daily_enabled = False
            self._daily_run_id = 0
            self._daily_toggle_btn.config(text="开启每日任务")
            for key, value in self._daily_states.items():
                if value.get().startswith(("待执行", "运行中", "挂起")):
                    value.set("已停止")
            return
        settings = self._daily_settings()
        if not any(settings["selected"].values()):
            messagebox.showerror("每日任务", "请至少选择一项每日任务", parent=self)
            return
        try:
            save_daily_settings(settings)
            for key, selected in settings["selected"].items():
                self._daily_states[key].set("待执行" if selected else "未选择")
            self._daily_run_id = self.session.start_daily_tasks(settings)
        except Exception as exc:
            messagebox.showerror("每日任务", str(exc), parent=self)
            return
        self._daily_enabled = True
        self._daily_toggle_btn.config(text="停止每日任务")

    def _daily_task_event(self, data: dict[str, Any]) -> None:
        if data.get("run_id") != self._daily_run_id:
            return
        if data.get("finished"):
            self._daily_enabled = False
            self._daily_toggle_btn.config(text="开启每日任务")
        elif data.get("key") in self._daily_states:
            detail = str(data.get("detail") or "")
            self._daily_states[data["key"]].set(str(data.get("status") or "") + (f"：{detail}" if detail else ""))

    def _build_task_card(self, parent: tk.Misc) -> None:
        """自动任务：自动主线可选，打怪集成；不选主线时只完成选中任务。"""
        card = ttk.LabelFrame(parent, text="自动任务", style="Card.TLabelframe", padding=8)
        card.grid(row=0, column=0, sticky="ew")
        card.columnconfigure(4, weight=1)

        self._task_refresh_btn = ttk.Button(
            card, text="刷新我的任务", command=self._refresh_tasks, width=12
        )
        self._task_refresh_btn.grid(row=0, column=0, sticky="w")
        ttk.Checkbutton(
            card,
            text="自动主线（关闭时只做选中任务）",
            variable=self._task_auto_mainline_var,
        ).grid(row=0, column=1, padx=(12, 0), sticky="w")
        ttk.Checkbutton(
            card, text="自动攻击任务怪", variable=self._task_auto_attack_var
        ).grid(row=0, column=2, padx=(12, 0), sticky="w")
        self._task_toggle_btn = ttk.Button(
            card,
            text="开启自动任务",
            style="Uniform.TButton",
            command=self._toggle_task_automation,
        )
        self._task_toggle_btn.grid(row=0, column=3, padx=(12, 0), sticky="w")

        tree_frame = ttk.Frame(parent)
        tree_frame.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        columns = ("name", "objective", "config_id", "server_task_id", "state")
        self._task_tree = ttk.Treeview(
            tree_frame, columns=columns, show="headings", selectmode="browse"
        )
        for key, label, width in (
            ("name", "任务", 150),
            ("objective", "当前目标", 360),
            ("config_id", "配置ID", 90),
            ("server_task_id", "服务端ID", 120),
            ("state", "状态", 70),
        ):
            self._task_tree.heading(key, text=label)
            self._task_tree.column(key, width=width, anchor="w")
        scrollbar = ttk.Scrollbar(
            tree_frame, orient="vertical", command=self._task_tree.yview
        )
        self._task_tree.configure(yscrollcommand=scrollbar.set)
        self._task_tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        self._task_tree.bind("<<TreeviewSelect>>", self._select_task)
        ttk.Label(
            parent, textvariable=self._task_status_var, style="Muted.TLabel"
        ).grid(row=2, column=0, sticky="w", pady=(6, 0))
        ttk.Label(
            parent,
            text="自动主线=交已完成的、接可接的、继续下一个；不勾自动主线时只处理列表里选中的任务。",
            style="Muted.TLabel",
            wraplength=760,
        ).grid(row=3, column=0, sticky="w", pady=(2, 0))

    def _build_auto_deal_card(self, parent: tk.Misc) -> None:
        """自动交易（收货模式）：开关 + 定价表 + 实时状态。"""
        card = ttk.LabelFrame(parent, text="自动交易（收货模式）",
                              style="Card.TLabelframe", padding=8)
        card.grid(row=0, column=0, sticky="ew")
        card.columnconfigure(1, weight=1)
        ttk.Checkbutton(card, text="开启自动交易（按定价收物品，未配置=只收不付）",
                        variable=self._auto_deal_var,
                        command=self._apply_auto_deal).grid(
            row=0, column=0, columnspan=5, sticky="w")
        ttk.Label(card, text="物品名").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self._auto_deal_name_var = tk.StringVar()
        ttk.Entry(card, textvariable=self._auto_deal_name_var, width=20).grid(
            row=1, column=1, sticky="w", pady=(8, 0), padx=(4, 8))
        ttk.Label(card, text="单价（九州通宝）").grid(row=1, column=2, sticky="e",
                                                     pady=(8, 0))
        self._auto_deal_price_var = tk.StringVar(value="0")
        ttk.Entry(card, textvariable=self._auto_deal_price_var, width=10).grid(
            row=1, column=3, sticky="w", pady=(8, 0), padx=(4, 8))
        buttons = ttk.Frame(card)
        buttons.grid(row=1, column=4, sticky="e", pady=(8, 0))
        ttk.Button(buttons, text="添加/更新",
                   command=self._auto_deal_price_add).pack(side="left")
        ttk.Button(buttons, text="删除",
                   command=self._auto_deal_price_remove).pack(side="left", padx=4)

        self._auto_deal_tree = ttk.Treeview(
            card, columns=("name", "price"), show="headings", height=6)
        self._auto_deal_tree.heading("name", text="物品名")
        self._auto_deal_tree.heading("price", text="单价（通宝）")
        self._auto_deal_tree.column("name", width=260, anchor="w")
        self._auto_deal_tree.column("price", width=120, anchor="e")
        self._auto_deal_tree.grid(row=2, column=0, columnspan=5, sticky="ew",
                                  pady=(8, 0))
        self._auto_deal_tree.bind("<<TreeviewSelect>>", self._auto_deal_tree_selected)

        self._auto_deal_status_var = tk.StringVar(value="未开启")
        ttk.Label(card, textvariable=self._auto_deal_status_var,
                  style="Muted.TLabel", wraplength=700).grid(
            row=3, column=0, columnspan=5, sticky="w", pady=(6, 0))
        ttk.Label(card, text="说明：对方放入的物品按名称查单价（未配置=0，只收不付）；"
                            "撤单会自动减少/取回我方通宝；只有双方锁定且金额相等才确认；"
                            "通宝不足自动取消。最近成交可在微信发「成交记录」。",
                  wraplength=700, style="Muted.TLabel").grid(
            row=4, column=0, columnspan=5, sticky="w", pady=(6, 0))
        self._refresh_auto_deal_tree()
        self.after(1200, self._refresh_auto_deal_status)

    def _refresh_auto_deal_tree(self) -> None:
        tree = getattr(self, "_auto_deal_tree", None)
        if tree is None:
            return
        for item in tree.get_children():
            tree.delete(item)
        for name, price in sorted(self._auto_deal_prices.items()):
            tree.insert("", "end", values=(name, f"{price:g}"))

    def _auto_deal_tree_selected(self, _event: Any = None) -> None:
        tree = getattr(self, "_auto_deal_tree", None)
        if tree is None:
            return
        selection = tree.selection()
        if not selection:
            return
        values = tree.item(selection[0], "values")
        if len(values) >= 2:
            self._auto_deal_name_var.set(str(values[0]))
            self._auto_deal_price_var.set(str(values[1]))

    def _auto_deal_price_add(self) -> None:
        name = str(self._auto_deal_name_var.get() or "").strip()
        if not name:
            messagebox.showinfo("自动交易", "请先填物品名")
            return
        try:
            price = float(str(self._auto_deal_price_var.get() or "0").strip())
        except ValueError:
            price = -1.0
        if not math.isfinite(price) or price < 0:
            messagebox.showerror("自动交易", "单价必须是不小于 0 的数字")
            return
        self._auto_deal_prices[name] = round(price, 1)
        self._save_auto_deal_settings()
        self._refresh_auto_deal_tree()

    def _auto_deal_price_remove(self) -> None:
        tree = getattr(self, "_auto_deal_tree", None)
        if tree is None:
            return
        selection = tree.selection()
        if not selection:
            return
        values = tree.item(selection[0], "values")
        name = str(values[0]) if values else ""
        if not name:
            return
        self._auto_deal_prices.pop(name, None)
        self._save_auto_deal_settings()
        self._refresh_auto_deal_tree()

    def _save_auto_deal_settings(self) -> None:
        from tools import auto_deal_settings

        auto_deal_settings.save_settings(
            enabled=bool(self._auto_deal_var.get()),
            prices=self._auto_deal_prices)
        setter = getattr(self.session, "set_auto_deal_prices", None)
        if callable(setter):
            setter(self._auto_deal_prices)

    def _apply_auto_deal(self) -> None:
        enabled = bool(self._auto_deal_var.get())
        from tools import auto_deal_settings

        auto_deal_settings.save_settings(enabled=enabled,
                                         prices=self._auto_deal_prices)
        setter = getattr(self.session, "set_auto_deal", None)
        if callable(setter):
            setter(enabled, self._auto_deal_prices)
        self._refresh_auto_deal_status()

    def _refresh_auto_deal_status(self) -> None:
        """1.2 秒刷新一次交易状态；面板销毁后停止。"""
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        status = {}
        try:
            reader = getattr(self.session, "auto_deal_status", None)
            if callable(reader):
                status = reader()
        except Exception:  # noqa: BLE001 — 读取失败只显示未就绪
            status = {}
        if not status.get("enabled"):
            self._auto_deal_status_var.set("未开启")
        elif not status.get("unit_id"):
            self._auto_deal_status_var.set("已开启，等待别人发起交易…")
        else:
            locks = ("我方已锁" if status.get("my_lock") else "我方未锁") + " / " + (
                "对方已锁" if status.get("he_lock") else "对方未锁")
            self._auto_deal_status_var.set(
                f"交易中：{status.get('name') or status.get('unit_id')}，{locks}"
                f"（应收 {status.get('due', 0)} 通宝，已放 {status.get('paid', 0)}）")
        try:
            self.after(1200, self._refresh_auto_deal_status)
        except tk.TclError:
            pass

    def _build_farm_settings_card(self, parent: tk.Misc) -> None:
        """普通挂机与范围挂机共用的名称/精英设置。"""
        card = ttk.LabelFrame(parent, text="通用设置", style="Card.TLabelframe", padding=8)
        card.grid(row=0, column=0, columnspan=2, sticky="ew", padx=(4, 4), pady=(0, 8))
        card.columnconfigure(0, weight=1, uniform="farm_settings")
        card.columnconfigure(1, weight=1, uniform="farm_settings")
        left = ttk.Frame(card)
        right = ttk.Frame(card)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        right.grid(row=0, column=1, sticky="nsew", padx=(12, 0))
        left.columnconfigure(1, weight=1)
        right.columnconfigure(1, weight=1)

        ttk.Label(left, text="只打名称").grid(row=0, column=0, sticky="w", pady=2)
        name_entry = ttk.Entry(left, textvariable=self._farm_name_var, style="Uniform.TEntry")
        name_entry.grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=2)
        ttk.Button(left, text="+", width=3, command=self._add_selected_farm_name).grid(
            row=0, column=2, sticky="e", padx=(6, 0), pady=2)
        name_entry.bind("<FocusOut>", lambda _event: self._save_farm_current())
        ttk.Label(left, text="留空打全部；~ 分组设优先级；+ 加选中怪", style="Muted.TLabel", wraplength=320).grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(0, 2))
        ttk.Label(left, text="遇到精英").grid(row=2, column=0, sticky="w", pady=2)
        elite_combo = ttk.Combobox(left, textvariable=self._farm_elite_var,
                                  values=list(FARM_ELITE_CHOICES), state="readonly", width=12)
        elite_combo.grid(row=2, column=1, sticky="w", padx=(8, 0), pady=2)
        elite_combo.bind("<<ComboboxSelected>>", lambda _event: self._apply_farm_elite_mode())
        ttk.Label(left, text="仇恨距离（米）").grid(row=3, column=0, sticky="w", pady=2)
        hate_entry = ttk.Entry(left, textvariable=self._farm_hate_var, width=7, style="Uniform.TEntry")
        hate_entry.grid(row=3, column=1, sticky="w", padx=(8, 0), pady=2)
        hate_entry.bind("<FocusOut>", lambda _event: self._save_farm_current())
        ttk.Label(left, text="远程攻击距离（米）").grid(row=4, column=0, sticky="w", pady=2)
        remote_entry = ttk.Entry(left, textvariable=self._farm_remote_range_var, width=7, style="Uniform.TEntry")
        remote_entry.grid(row=4, column=1, sticky="w", padx=(8, 0), pady=2)
        remote_entry.bind("<FocusOut>", lambda _event: self._apply_farm_remote_range())
        remote_entry.bind("<Return>", lambda _event: self._apply_farm_remote_range())
        ttk.Label(left, text="默认 12 米", style="Muted.TLabel").grid(
            row=4, column=2, sticky="w", padx=(6, 0), pady=2)
        ttk.Label(left, text="选“攻击+躲技能”额外打范围内精英；心镜怪仍按名称筛选", style="Muted.TLabel",
                  wraplength=320).grid(row=5, column=0, columnspan=3, sticky="w", pady=(2, 0))

        ttk.Checkbutton(left, text="死亡切线（同线连续死亡 2 次）",
                        variable=self._farm_death_line_switch_var,
                        command=self._apply_farm_death_line_switch).grid(
            row=6, column=0, columnspan=3, sticky="w", pady=(4, 0))

        threshold_row = ttk.Frame(right)
        threshold_row.grid(row=0, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Checkbutton(threshold_row, text="打坐回血", variable=self._farm_meditate_var,
                        command=self._toggle_farm_meditation).pack(side="left")
        ttk.Label(threshold_row, text="战后低于").pack(side="left", padx=(6, 0))
        threshold_entry = ttk.Entry(threshold_row, textvariable=self._farm_meditation_threshold_var,
                                    width=5, style="Uniform.TEntry")
        threshold_entry.pack(side="left", padx=(6, 2))
        ttk.Label(threshold_row, text="%").pack(side="left")
        threshold_entry.bind("<FocusOut>", lambda _event: self._apply_farm_meditation_threshold())
        threshold_entry.bind("<Return>", lambda _event: self._apply_farm_meditation_threshold())
        ttk.Checkbutton(right, text="遇矿挖矿（巡图时挖野矿已选品类，矿旁 3 米无人）",
                        variable=self._farm_encounter_mining_var,
                        command=self._toggle_farm_encounter_mining).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=2)
        heal_row = ttk.Frame(right)
        heal_row.grid(row=2, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Checkbutton(heal_row, text="生命低于", variable=self._farm_heal_var,
                        command=self._apply_farm_heal).pack(side="left")
        heal_entry = ttk.Entry(heal_row, textvariable=self._farm_heal_threshold_var,
                               width=5, style="Uniform.TEntry")
        heal_entry.pack(side="left", padx=(6, 2))
        ttk.Label(heal_row, text="% 时释放一气吞元功").pack(side="left")
        heal_entry.bind("<FocusOut>", lambda _event: self._apply_farm_heal())
        heal_entry.bind("<Return>", lambda _event: self._apply_farm_heal())
        ttk.Checkbutton(right, text="自动放心镜", variable=self._guaji_place_var,
                        command=self._toggle_guaji_place).grid(row=3, column=0, columnspan=2, sticky="w", pady=2)
        self._guaji_place_row = ttk.Frame(right)
        self._guaji_place_row.grid(row=4, column=0, columnspan=2, sticky="w", pady=2)
        place_row = self._guaji_place_row
        ttk.Label(place_row, text="消失后延迟(秒)").pack(side="left")
        place_delay_entry = ttk.Entry(place_row, textvariable=self._guaji_place_delay_var, width=5, style="Uniform.TEntry")
        place_delay_entry.pack(side="left", padx=(6, 14))
        place_delay_entry.bind("<FocusOut>", lambda _event: self._apply_guaji_place())
        ttk.Label(place_row, text="保留(张)").pack(side="left")
        place_keep_entry = ttk.Entry(place_row, textvariable=self._guaji_place_keep_var, width=5, style="Uniform.TEntry")
        place_keep_entry.pack(side="left", padx=(6, 0))
        place_keep_entry.bind("<FocusOut>", lambda _event: self._apply_guaji_place())
        self._guaji_reuse_check = ttk.Checkbutton(right, text="复用场上正在打的怪",
                                                   variable=self._guaji_reuse_var, command=self._apply_guaji_place)
        self._guaji_reuse_check.grid(row=5, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Button(right, text="复活、修理、锁定与出售设置", command=self._open_maintenance_settings).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Label(right, textvariable=self._maintenance_status, style="Muted.TLabel", wraplength=320).grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(2, 0))
        self._sync_guaji_place_ui()

    def _add_selected_farm_name(self) -> None:
        """把当前选中的怪物名称追加到挂机名称过滤框。"""
        name = self.session.current_selected_monster_name()
        if not name:
            messagebox.showinfo("挂机", "当前没有选中的怪物")
            return
        raw = str(self._farm_name_var.get() or "").strip()
        groups = []
        for group in raw.replace("～", "~").split("~"):
            values = [value.strip() for value in group.split(",") if value.strip()]
            if values:
                groups.append(values)
        existing = {value.casefold() for group in groups for value in group}
        if name.casefold() not in existing:
            if groups:
                groups[0].append(name)
            else:
                groups = [[name]]
            self._farm_name_var.set("~".join(",".join(group) for group in groups))
            self._save_farm_current()

    def _open_maintenance_settings(self) -> None:
        window = getattr(self, '_maintenance_window', None)
        if window is not None and window.winfo_exists():
            window.lift()
            window.focus_force()
            return
        window = tk.Toplevel(self)
        window.withdraw()
        self._maintenance_window = window
        window.title('挂机保障设置')
        window.transient(self)
        window.columnconfigure(0, weight=1)
        window.minsize(820, 420)
        self._build_maintenance_card(window)
        window.update_idletasks()
        self.update_idletasks()
        width = max(window.winfo_reqwidth(), 820)
        height = max(window.winfo_reqheight(), 420)
        x = self.winfo_rootx() + (self.winfo_width() - width) // 2
        y = self.winfo_rooty() + (self.winfo_height() - height) // 2
        window.geometry(f'{width}x{height}{x:+d}{y:+d}')
        window.deiconify()

    def _build_maintenance_card(self, parent: tk.Misc) -> None:
        card = ttk.LabelFrame(parent, text="挂机自动保障", style="Card.TLabelframe", padding=10)
        card.grid(row=0, column=0, sticky="ew", padx=8, pady=8)
        card.columnconfigure(1, weight=1)
        ttk.Checkbutton(card, text="检测死亡后复活", variable=self._maintenance_revive).grid(row=0, column=0, columnspan=2, sticky='w', pady=4)
        ttk.Checkbutton(card, text="金锤修理全部已穿装备", variable=self._maintenance_repair).grid(row=1, column=0, columnspan=2, sticky='w', pady=4)
        ttk.Label(card, text="任一装备耐久不高于 (%)").grid(row=2, column=0, sticky='w')
        ttk.Entry(card, textvariable=self._maintenance_percent, width=8).grid(row=2, column=1, sticky='w')
        ttk.Button(card, text="扫描背包并锁定匹配附加词条", command=self._lock_kept_items_now).grid(row=3, column=0, columnspan=2, sticky='w', pady=4)
        criteria_frame = ttk.Frame(card)
        criteria_frame.grid(row=4, column=0, columnspan=2, sticky='ew', pady=(6, 2))
        inputs = ttk.Frame(criteria_frame)
        inputs.grid(row=0, column=0, columnspan=2, sticky='w')
        ttk.Label(inputs, text="附加词条").grid(row=0, column=0, sticky='w')
        ttk.Entry(inputs, textvariable=self._maintenance_keep, width=22).grid(
            row=0, column=1, sticky='w', padx=(6, 18))
        ttk.Label(inputs, text="名称关键词").grid(row=0, column=2, sticky='w')
        ttk.Entry(inputs, textvariable=self._maintenance_keep_names, width=22).grid(
            row=0, column=3, sticky='w', padx=(6, 0))
        ttk.Label(criteria_frame, text="保留品质").grid(row=1, column=0, sticky='w', pady=(8, 0))
        quality_frame = ttk.Frame(criteria_frame)
        quality_frame.grid(row=1, column=1, sticky='w', padx=(6, 0), pady=(8, 0))
        for i in range(1, 11):
            ttk.Checkbutton(quality_frame, text=QUALITY_NAMES[i], variable=self._maintenance_qualities[i]).grid(
                row=0, column=i - 1, sticky='w', padx=(0, 8))
        ttk.Checkbutton(card, text="获得装备后自动出售未保留装备", variable=self._maintenance_sell).grid(row=5, column=0, columnspan=2, sticky='w', pady=4)
        ttk.Label(card, text="检查间隔（秒，5–3600）").grid(row=8, column=0, sticky='w', pady=5)
        ttk.Entry(card, textvariable=self._maintenance_interval, width=8).grid(row=8, column=1, sticky='w')
        ttk.Button(card, text="保存并应用", command=self._apply_maintenance).grid(row=9, column=0, sticky='w', pady=8)
        ttk.Label(card, textvariable=self._maintenance_status, style="Muted.TLabel").grid(row=9, column=1, sticky='w')
        ttk.Label(card, text="普通、范围挂机和自动副本共用此设置。结果不明时暂停保障并记录日志；不会自动重试。",
                  style="Muted.TLabel", wraplength=660).grid(row=10, column=0, columnspan=2, sticky='w')

    def _lock_kept_items_now(self) -> None:
        try:
            text = self._maintenance_keep.get().replace('，', ',')
            keep = tuple(x.strip() for x in text.split(',') if x.strip())
            names = tuple(x.strip() for x in self._maintenance_keep_names.get().replace('，', ',').split(',') if x.strip())
            qualities = tuple(i for i, var in self._maintenance_qualities.items() if var.get())
            self.session.lock_kept_items_now(keep, names, qualities)
            self._maintenance_status.set('已开始扫描并锁定，详情见日志')
        except (ValueError, RuntimeError) as exc:
            self._maintenance_status.set(f'未开始：{exc}')
            messagebox.showerror('扫描锁定', str(exc))

    def _apply_maintenance(self, *, show_error: bool = True) -> None:
        try:
            percent = float(self._maintenance_percent.get())
            interval = float(self._maintenance_interval.get())
            text = self._maintenance_keep.get().replace('，', ',')
            keep = tuple(x.strip() for x in text.split(',') if x.strip())
            keep_names = tuple(x.strip() for x in self._maintenance_keep_names.get().replace('，', ',').split(',') if x.strip())
            keep_qualities = tuple(i for i, var in self._maintenance_qualities.items() if var.get())
            settings = {'revive': bool(self._maintenance_revive.get()),
                        'repair': bool(self._maintenance_repair.get()),
                        'repair_percent': percent, 'lock': False,
                        'keep': keep, 'interval': interval,
                        'sell': bool(self._maintenance_sell.get()),
                        'sell_free': int(self._maintenance_sell_free.get()),
                        'sell_target': int(self._maintenance_sell_target.get()),
                        'keep_names': keep_names, 'keep_qualities': keep_qualities}
            self.session.set_farm_maintenance(**settings)
            payload = dict(settings, keep=','.join(keep), keep_names=','.join(keep_names), sale_mode='acquisition')
            MAINTENANCE_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = MAINTENANCE_SETTINGS_PATH.with_suffix('.json.tmp')
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
            tmp.replace(MAINTENANCE_SETTINGS_PATH)
            self._maintenance_status.set('已应用；挂机和自动副本共用')
        except (ValueError, OSError, RuntimeError) as exc:
            self._maintenance_status.set(f'未保存：{exc}')
            if show_error:
                messagebox.showerror('挂机保障', str(exc))

    def _build_farm_card(self, parent: tk.Misc) -> None:
        card = ttk.LabelFrame(parent, text="普通挂机", style="Card.TLabelframe", padding=8)
        card.grid(row=1, column=0, sticky="nsew", padx=(4, 4), pady=(0, 8))
        card.columnconfigure(1, weight=1)
        self._farm_toggle_btn = ttk.Button(
            card,
            text="开启挂机",
            style="Uniform.TButton",
            command=self._toggle_farm,
        )
        self._farm_toggle_btn.grid(row=0, column=0, sticky="w", pady=(2, 4))
        ttk.Label(
            card,
            textvariable=self._farm_status_var,
            style="Muted.TLabel",
            wraplength=200,
            justify="left",
        ).grid(row=0, column=1, sticky="w", padx=(10, 0), pady=(2, 4))
        ttk.Label(
            card,
            text="原地站桩；3 秒未掉血换下一只。",
            style="Muted.TLabel",
            wraplength=320,
        ).grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Checkbutton(
            card,
            text="抢尾刀",
            variable=self._farm_last_hit_var,
            command=self._toggle_farm_last_hit,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(2, 0))
        ttk.Label(
            card,
            text="多人同怪时先停手，按实测前摇预判，让这一刀刚好落在尾刀窗口；"
                 "攻击范围内会切到最快进窗口的怪。",
            style="Muted.TLabel",
            wraplength=320,
        ).grid(row=3, column=0, columnspan=2, sticky="ew", pady=(2, 0))

    def _build_range_farm_card(self, parent: tk.Misc) -> None:
        card = ttk.LabelFrame(parent, text="范围挂机", style="Card.TLabelframe", padding=8)
        card.grid(row=1, column=1, sticky="nsew", padx=(4, 4), pady=(0, 8))
        card.columnconfigure(1, weight=1)
        self._range_farm_btn = ttk.Button(
            card,
            textvariable=self._range_farm_button_var,
            style="Uniform.TButton",
            command=self._toggle_range_farm,
        )
        self._range_farm_btn.grid(row=0, column=0, sticky="w", pady=(2, 4))
        ttk.Label(
            card,
            textvariable=self._range_farm_status_var,
            style="Muted.TLabel",
            wraplength=200,
            justify="left",
        ).grid(row=0, column=1, sticky="w", padx=(10, 0), pady=(2, 4))
        numbers = ttk.Frame(card)
        numbers.grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 4))
        ttk.Label(numbers, text="范围(米)").pack(side="left")
        radius_entry = ttk.Entry(
            numbers, textvariable=self._range_farm_var, width=6, style="Uniform.TEntry"
        )
        radius_entry.pack(side="left", padx=(6, 16))
        radius_entry.bind("<FocusOut>", lambda _event: self._save_farm_current())
        ttk.Label(numbers, text="切线间隔(分钟)").pack(side="left")
        cooldown_entry = ttk.Entry(
            numbers, textvariable=self._line_interval_var, width=5, style="Uniform.TEntry")
        cooldown_entry.pack(side="left", padx=(6, 0))
        cooldown_entry.bind("<FocusOut>", lambda _event: self._apply_farm_line_auto())
        cooldown_entry.bind("<Return>", lambda _event: self._apply_farm_line_auto())
        ttk.Label(numbers, text="最大线路").pack(side="left", padx=(12, 0))
        line_max_entry = ttk.Entry(
            numbers, textvariable=self._line_max_var, width=4, style="Uniform.TEntry")
        line_max_entry.pack(side="left", padx=(6, 0))
        line_max_entry.bind("<FocusOut>", lambda _event: self._apply_farm_line_auto())
        line_max_entry.bind("<Return>", lambda _event: self._apply_farm_line_auto())
        ttk.Label(
            card,
            text="超范围自动走回；攻击距离内的怪也打。",
            style="Muted.TLabel",
            wraplength=320,
        ).grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        options = ttk.Frame(card)
        options.grid(row=3, column=0, columnspan=2, sticky="w", pady=(0, 2))
        ttk.Checkbutton(
            options,
            text="游走（按指定怪刷怪点）",
            variable=self._wander_var,
            command=self._toggle_farm_wander,
        ).pack(side="left")
        ttk.Checkbutton(
            options,
            text="定时切线（打完当前怪）",
            variable=self._line_auto_var,
            command=self._apply_farm_line_auto,
        ).pack(side="left", padx=(12, 0))
        ttk.Label(
            card,
            text="按名称刷怪点游走；两种怪取并集，无记录先全图。",
            style="Muted.TLabel",
            wraplength=320,
        ).grid(row=4, column=0, columnspan=2, sticky="ew", pady=(2, 0))

    def _save_farm_current(self) -> None:
        try:
            hate = float(str(self._farm_hate_var.get() or "20").strip())
        except ValueError:
            hate = 20.0
        try:
            radius = float(str(self._range_farm_var.get() or "25").strip())
        except ValueError:
            radius = 25.0
        try:
            line_interval_min = float(str(self._line_interval_var.get() or "120").strip())
        except ValueError:
            line_interval_min = 120.0
        line_interval_min = min(720.0, max(5.0, line_interval_min))
        try:
            line_max = int(str(self._line_max_var.get() or str(DEFAULT_LINE_MAX)).strip())
        except ValueError:
            line_max = DEFAULT_LINE_MAX
        line_max = min(999, max(2, line_max))
        place_delay, place_keep = self._guaji_place_settings()
        _save_farm_settings(
            self._farm_name_var.get(),
            FARM_ELITE_CHOICES.get(self._farm_elite_var.get(), "ignore"),
            hate,
            radius,
            auto_place=bool(self._guaji_place_var.get()),
            remote_attack_range=self.session._farm_remote_attack_range,
            auto_meditate=bool(self._farm_meditate_var.get()),
            encounter_mining=bool(self._farm_encounter_mining_var.get()),
            last_hit=bool(self._farm_last_hit_var.get()),
            meditation_threshold=self.session._farm_meditation_threshold,
            auto_heal=bool(self._farm_heal_var.get()),
            heal_threshold=self.session._farm_heal_threshold,
            place_delay=place_delay,
            place_keep=place_keep,
            reuse_existing=bool(self._guaji_reuse_var.get()),
            wander=bool(self._wander_var.get()),
            line_auto=bool(self._line_auto_var.get()),
            death_line_switch=self._farm_death_line_switch_var.get(),
            line_interval_min=line_interval_min,
            line_max=line_max,
        )

    def _apply_farm_elite_mode(self) -> None:
        mode = FARM_ELITE_CHOICES.get(self._farm_elite_var.get(), "ignore")
        self.session.set_farm_elite_mode(mode)
        self._save_farm_current()

    def _apply_farm_remote_range(self) -> None:
        try:
            distance = float(self._farm_remote_range_var.get().strip())
            self.session.set_farm_remote_attack_range(distance)
        except (ValueError, TypeError):
            self._farm_remote_range_var.set(f"{self.session._farm_remote_attack_range:g}")
            messagebox.showerror("挂机", "远程攻击距离请输入 1 到 40 米之间的数字")
            return
        self._farm_remote_range_var.set(f"{distance:g}")
        self._save_farm_current()

    def _toggle_farm_meditation(self) -> None:
        self.session.set_farm_meditation(bool(self._farm_meditate_var.get()))
        self._save_farm_current()

    def _toggle_farm_encounter_mining(self) -> None:
        self.session.set_farm_encounter_mining(self._farm_encounter_mining_var.get())
        self._save_farm_current()

    def _toggle_farm_last_hit(self) -> None:
        self.session.set_farm_last_hit(bool(self._farm_last_hit_var.get()))
        self._save_farm_current()

    def _toggle_farm_wander(self) -> None:
        try:
            self.session.set_range_farm_wander(bool(self._wander_var.get()))
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("范围挂机", str(exc))
            return
        self._save_farm_current()

    def _apply_farm_death_line_switch(self) -> None:
        self.session.set_farm_death_line_switch(self._farm_death_line_switch_var.get())
        self._save_farm_current()

    def _line_max_value(self) -> int:
        raw = str(self._line_max_var.get() or str(DEFAULT_LINE_MAX)).strip()
        try:
            value = int(raw)
        except ValueError as exc:
            self._line_max_var.set(str(DEFAULT_LINE_MAX))
            raise ValueError("最大线路请输入 2 到 999 之间的整数") from exc
        if not 2 <= value <= 999:
            self._line_max_var.set(str(DEFAULT_LINE_MAX))
            raise ValueError("最大线路请输入 2 到 999 之间的整数")
        self._line_max_var.set(str(value))
        return value

    def _apply_farm_line_auto(self) -> None:
        try:
            minutes = float(str(self._line_interval_var.get() or "120").strip())
        except ValueError:
            minutes = 120.0
        if not 5.0 <= minutes <= 720.0:
            self._line_interval_var.set("120")
            messagebox.showerror("范围挂机", "切线间隔请输入 5 到 720 分钟")
            return
        self._line_interval_var.set(f"{minutes:g}")
        try:
            line_max = self._line_max_value()
        except ValueError as exc:
            messagebox.showerror("范围挂机", str(exc))
            return
        try:
            self.session.set_range_farm_line_auto(
                bool(self._line_auto_var.get()), interval=minutes * 60.0, line_max=line_max)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("范围挂机", str(exc))
            return
        self._save_farm_current()

    def _apply_farm_heal(self) -> None:
        try:
            threshold = float(self._farm_heal_threshold_var.get().strip())
            self.session.set_farm_heal(self._farm_heal_var.get(), threshold)
        except (ValueError, TypeError):
            self._farm_heal_var.set(self.session._farm_heal_enabled)
            self._farm_heal_threshold_var.set(f"{self.session._farm_heal_threshold:g}")
            messagebox.showerror("挂机", "一气吞元功的血量阈值请输入 1 到 99 之间的百分比")
            return
        self._farm_heal_threshold_var.set(f"{threshold:g}")
        self._save_farm_current()

    def _apply_farm_meditation_threshold(self) -> None:
        try:
            value = float(self._farm_meditation_threshold_var.get().strip())
            self.session.set_farm_meditation_threshold(value)
        except (ValueError, TypeError):
            self._farm_meditation_threshold_var.set(f"{self.session._farm_meditation_threshold:g}")
            messagebox.showerror("挂机", "打坐血量阈值请输入 1 到 99 之间的百分比")
            return
        self._farm_meditation_threshold_var.set(f"{value:g}")
        self._save_farm_current()

    def _guaji_place_settings(self) -> tuple[float, int]:
        """把界面上的延迟秒数/保留张数收敛到合法区间。"""
        try:
            delay = float(str(self._guaji_place_delay_var.get() or "60").strip())
        except ValueError:
            delay = 60.0
        delay = min(300.0, max(0.0, delay))
        try:
            keep = int(float(str(self._guaji_place_keep_var.get() or "0").strip()))
        except ValueError:
            keep = 0
        return delay, min(10, max(0, keep))

    def _sync_guaji_place_ui(self) -> None:
        """「复用/延迟/保留」都属于心镜能力：只在开启自动放心镜时显示。"""
        visible = bool(self._guaji_place_var.get())
        for widget in (self._guaji_place_row, self._guaji_reuse_check):
            if visible:
                widget.grid()
            else:
                widget.grid_remove()

    def _apply_guaji_place(self, *, show_error: bool = True) -> None:
        """延迟/保留数量改动后立即生效，并把规范化结果写回界面。"""
        delay, keep = self._guaji_place_settings()
        self._guaji_place_delay_var.set(f"{delay:g}")
        self._guaji_place_keep_var.set(str(keep))
        self._sync_guaji_place_ui()
        if self._guaji_place_var.get():
            try:
                self.session.set_guaji_auto_place(
                    True,
                    delay_seconds=delay,
                    keep_count=keep,
                    reuse_existing=bool(self._guaji_reuse_var.get()),
                )
            except Exception as exc:  # noqa: BLE001
                if not show_error:
                    raise
                messagebox.showerror("挂机", str(exc))
                return
        self._save_farm_current()

    def _toggle_guaji_place(self) -> None:
        enabled = bool(self._guaji_place_var.get())
        delay, keep = self._guaji_place_settings()
        try:
            self.session.set_guaji_auto_place(
                enabled,
                delay_seconds=delay,
                keep_count=keep,
                reuse_existing=bool(self._guaji_reuse_var.get()),
            )
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("挂机", str(exc))
            self._guaji_place_var.set(not enabled)
            self._sync_guaji_place_ui()
            return
        self._guaji_place_delay_var.set(f"{delay:g}")
        self._guaji_place_keep_var.set(str(keep))
        self._sync_guaji_place_ui()
        self._save_farm_current()
        self._op_log(
            "挂机",
            f"自动放心镜 {'开启' if enabled else '关闭'} 延迟={delay:g}s 保留={keep}张",
        )

    def _stop_stationary_farm(self) -> None:
        self.session.set_auto_farm(False)
        self._farm_enabled = False
        self._farm_toggle_btn.config(text="开启挂机")
        self._farm_status_var.set("未开启")
        self._clawbot_push_loot(self._clawbot_loot_finish("farm"))
        self._op_log("挂机", "关闭普通挂机")

    def _toggle_farm(self) -> None:
        if self._farm_enabled:
            try:
                self._stop_stationary_farm()
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("挂机", str(exc))
            return
        try:
            hate_radius = float(str(self._farm_hate_var.get() or "20").strip())
        except ValueError:
            messagebox.showerror("挂机", "仇恨范围必须是数字")
            return
        if not 5 <= hate_radius <= 60:
            messagebox.showerror("挂机", "仇恨范围必须在 5 到 60 米之间")
            return
        elite_mode = FARM_ELITE_CHOICES.get(self._farm_elite_var.get(), "ignore")
        try:
            self.session.set_auto_farm(
                True,
                name_filter=str(self._farm_name_var.get() or ""),
                elite_mode=elite_mode,
                hate_radius=hate_radius,
            )
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("挂机", str(exc))
            return
        self._farm_enabled = True
        self._farm_toggle_btn.config(text="关闭挂机")
        name = str(self._farm_name_var.get() or "").strip() or "全部"
        elite_note = FARM_ELITE_LABELS.get(elite_mode, "不处理")
        status = f"运行中 · 目标={name}"
        if elite_mode != "ignore":
            status += f" · 精英={elite_note}"
        self._farm_status_var.set(status)
        self._save_farm_current()
        if self._guaji_place_var.get():
            # 面板重启后复选框保留上次状态，开启挂机时同步给会话。
            self._apply_guaji_place()
        self._op_log(
            "挂机",
            f"开启普通挂机 名称={name} 精英={elite_note} 仇恨={hate_radius:g}m",
        )

    def _set_range_farm_panel_state(self, enabled: bool, status: str) -> None:
        self._range_farm_enabled = enabled
        self._refresh_range_farm_button_text()
        self._range_farm_status_var.set(status)

    def _toggle_range_farm(self) -> None:
        try:
            self._set_range_farm_from_panel(not self._range_farm_enabled)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("范围挂机", str(exc))

    def toggle_range_farm_shortcut(self) -> None:
        """常用页和快捷键共用：切换范围挂机，不让原地挂机在后台接管。"""
        enabled = not self._range_farm_enabled
        try:
            if self._farm_enabled:
                self._stop_stationary_farm()
            if enabled and self._phase != SessionPhase.READY:
                raise RuntimeError("游戏尚未就绪，无法开启范围挂机")
            self._set_range_farm_from_panel(enabled)
        except Exception as exc:  # noqa: BLE001
            # 游戏前台或面板隐藏时不弹出对话框抢焦点。
            self.session.events.put(("result", {"ok": False, "action": "范围挂机", "message": str(exc)}))

    def _set_range_farm_from_panel(self, enabled: bool) -> None:
        if not enabled:
            self.session.set_range_farm(False)
            self._set_range_farm_panel_state(False, "未开启")
            self._clawbot_push_loot(self._clawbot_loot_finish("range_farm"))
            self._op_log("范围挂机", "关闭")
            return

        try:
            radius = float(str(self._range_farm_var.get() or "25").strip())
        except ValueError:
            raise ValueError("范围必须是数字") from None
        if not 5.0 <= radius <= 100.0:
            raise ValueError("范围必须在 5 到 100 米之间")
        try:
            hate_radius = float(str(self._farm_hate_var.get() or "20").strip())
        except ValueError:
            raise ValueError("仇恨范围必须是数字") from None
        if not 5 <= hate_radius <= 60:
            raise ValueError("仇恨范围必须在 5 到 60 米之间")
        elite_mode = FARM_ELITE_CHOICES.get(self._farm_elite_var.get(), "ignore")
        line_max = self._line_max_value()
        self.session.set_range_farm_wander(bool(self._wander_var.get()))
        try:
            interval_min = float(str(self._line_interval_var.get() or "120").strip())
        except ValueError:
            interval_min = 120.0
        self.session.set_range_farm_line_auto(
            bool(self._line_auto_var.get()),
            interval=min(720.0, max(5.0, interval_min)) * 60.0,
            line_max=line_max,
        )
        self.session.set_range_farm(
            True,
            name_filter=str(self._farm_name_var.get() or ""),
            range_limit=radius,
            elite_mode=elite_mode,
            hate_radius=hate_radius,
        )
        self._set_range_farm_panel_state(True, f"运行中 · 半径 {radius:g}m")
        self._range_farm_var.set(f"{radius:g}")
        self._save_farm_current()
        if self._guaji_place_var.get():
            self._apply_guaji_place(show_error=False)
        self._op_log("范围挂机", f"开启 半径={radius:g}m")

    def auto_start_range_farm(self) -> None:
        """账号登录后自动开启范围挂机；失败只记录，不弹窗打断登录。"""
        if self._range_farm_auto_pending:
            return
        self._range_farm_auto_pending = True
        try:
            self.after(300, self._run_auto_start_range_farm)
        except tk.TclError:
            self._range_farm_auto_pending = False

    def _run_auto_start_range_farm(self) -> None:
        self._range_farm_auto_pending = False
        try:
            if not self.winfo_exists() or self._range_farm_enabled:
                return
        except tk.TclError:
            return
        status = self._clawbot_set_range_farm(True)
        self._op_log("范围挂机", f"登录后自动开启：{status}")
        if status != "范围挂机已开启":
            disk_log("范围挂机", f"PID {self.session.pid} 登录后自动开启未成功：{status}", level=logging.WARNING)





    # ── 自动任务 ──────────────────────────────────────────────

    def _refresh_tasks(self) -> None:
        try:
            self.session.read_tasks()
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("任务", str(exc))

    def _render_tasks(self, detail: dict[str, Any], *, diagnose: bool = False) -> None:
        rows = list(detail.get("rows") or [])
        self._task_rows = rows
        can_get = detail.get("can_get") or []
        tree = self._task_tree
        tree.delete(*tree.get_children())
        for index, row in enumerate(rows):
            tree.insert(
                "",
                "end",
                iid=str(index),
                values=(
                    row.get("name") or "(未知任务)",
                    row.get("objective") or "",
                    row.get("config_id"),
                    row.get("server_task_id"),
                    "已完成" if row.get("finished") else "进行中",
                ),
            )
        state = "运行中" if self._task_enabled else "未开启"
        self._task_status_var.set(
            f"自动任务：{state} · 已接 {len(rows)} 个 · 服务端可接 {len(can_get)} 个"
        )
        # 手动刷新时把 TaskBaseInfo 字段表与原始状态值写进操作记录（自动刷新不刷屏）。
        fields_text = str(detail.get("fields") or "")
        stamp = time.strftime("%H:%M:%S")
        if diagnose and fields_text:
            self._records.append((stamp, "TaskBaseInfo 字段", fields_text))
        if diagnose:
            for row in rows:
                self._records.append((
                    stamp,
                    "任务状态",
                    f"{row.get('config_id')} {row.get('name') or ''} "
                    f"finished={row.get('finished')} "
                    f"+96={row.get('probe96')} +100={row.get('probe100')} "
                    f"+104={row.get('probe104')} +108={row.get('probe108')} "
                    f"targets={row.get('targets')}",
                ))
                guide = row.get("guide") or {}
                if guide.get("int32"):
                    self._records.append((
                        stamp,
                        "GuideTarget",
                        f"0x{int(guide.get('address') or 0):X} {guide.get('int32')}",
                    ))
                for obj in (row.get("target_dic") or {}).get("objects") or []:
                    self._records.append((
                        stamp,
                        "TaskTargetProgress",
                        f"0x{int(obj.get('address') or 0):X} {obj.get('int32')}",
                    ))
        self._render_records()

    def _select_task(self, _event: Any = None) -> None:
        tree = self._task_tree
        if not tree.selection():
            return
        index = int(tree.selection()[0])
        if 0 <= index < len(self._task_rows):
            self._task_selected_config = int(
                self._task_rows[index].get("config_id") or 0
            )

    def _toggle_task_automation(self) -> None:
        if self._task_enabled:
            try:
                self.session.stop_task_automation()
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("自动任务", str(exc))
                return
            self._task_enabled = False
            self._task_toggle_btn.config(text="开启自动任务")
            self._task_status_var.set("自动任务：已停止")
            self._op_log("自动任务", "关闭")
            return
        auto_mainline = bool(self._task_auto_mainline_var.get())
        config_id = 0 if auto_mainline else int(self._task_selected_config or 0)
        if not auto_mainline and not config_id:
            unfinished = [row for row in self._task_rows if not row.get("finished")]
            if unfinished:
                config_id = int(unfinished[0].get("config_id") or 0)
        if not auto_mainline and not config_id:
            messagebox.showerror(
                "自动任务", "请先在列表里选择一个任务，或勾选「自动主线」"
            )
            return
        try:
            self.session.start_task_automation(
                auto_mainline=auto_mainline,
                auto_attack=bool(self._task_auto_attack_var.get()),
                task_config_id=config_id,
            )
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("自动任务", str(exc))
            return
        self._task_enabled = True
        self._task_toggle_btn.config(text="停止自动任务")
        scope = "自动主线" if auto_mainline else f"任务 {config_id}"
        self._task_status_var.set(f"自动任务：运行中（{scope}）")
        self._op_log(
            "自动任务",
            f"开启 自动主线={auto_mainline} "
            f"攻击={self._task_auto_attack_var.get()} 任务={config_id}",
        )

    def _build_footer(self, parent: tk.Misc) -> None:
        footer = ttk.Frame(parent)
        footer.grid(row=2, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)

        from app.core.build_profile import panel_hotkey
        style_font = ttk.Style().lookup("Status.TLabel", "font") or "TkDefaultFont"
        try:
            self._status_font = tkfont.Font(font=style_font)
        except tk.TclError:
            self._status_font = tkfont.nametofont("TkDefaultFont")
        self._status_tooltip = None
        self._status_truncated = False
        self._status_full_text = f"等待 {panel_hotkey()} 注入初始化…"
        self._status_var = tk.StringVar(value=self._status_full_text)
        self._status_label = ttk.Label(footer, textvariable=self._status_var, style="Status.TLabel", anchor="w")
        self._status_label.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self._status_label.bind("<Configure>", lambda _event: self._refresh_status_display())
        self._status_label.bind("<Enter>", self._show_status_tooltip)
        self._status_label.bind("<Leave>", self._hide_status_tooltip)

    def _set_status_text(self, text: str) -> None:
        self._status_full_text = str(text or "")
        self._refresh_status_display()

    def _refresh_status_display(self) -> None:
        if not hasattr(self, "_status_label") or not hasattr(self, "_status_var"):
            return
        text = getattr(self, "_status_full_text", "")
        available = self._status_label.winfo_width()
        if available <= 1:
            available = max(self.winfo_width() - 24, 520)
        available = max(available - 4, 80)
        if self._status_font.measure(text) <= available:
            self._status_truncated = False
            if self._status_var.get() != text:
                self._status_var.set(text)
            return
        ellipsis = "..."
        low, high = 1, len(text)
        while low < high:
            middle = (low + high + 1) // 2
            if self._status_font.measure(text[:middle] + ellipsis) <= available:
                low = middle
            else:
                high = middle - 1
        display = text[:low].rstrip() + ellipsis
        self._status_truncated = True
        if self._status_var.get() != display:
            self._status_var.set(display)

    def _show_status_tooltip(self, _event: Any = None) -> None:
        if getattr(self, "_status_tooltip", None) is not None:
            return
        full = getattr(self, "_status_full_text", "")
        if not full or not getattr(self, "_status_truncated", False):
            return
        try:
            tip = tk.Toplevel(self)
            tip.wm_overrideredirect(True)
            try:
                tip.attributes("-topmost", True)
            except tk.TclError:
                pass
            label = tk.Label(
                tip, text=full, justify="left", background="#FFFFE0", foreground="#222222",
                relief="solid", borderwidth=1, padx=6, pady=4, wraplength=520, font=self._status_font)
            label.pack()
            x = max(self._status_label.winfo_rootx(), 0)
            y = max(self._status_label.winfo_rooty() - 42, 0)
            tip.wm_geometry(f"+{x}+{y}")
            self._status_tooltip = tip
        except tk.TclError:
            self._status_tooltip = None

    def _hide_status_tooltip(self, _event: Any = None) -> None:
        tip = getattr(self, "_status_tooltip", None)
        if tip is not None:
            try:
                tip.destroy()
            except tk.TclError:
                pass
            self._status_tooltip = None

    def _build_log_card(self, parent: tk.Misc) -> None:
        card = ttk.Frame(parent)
        card.grid(row=0, column=0, sticky="nsew")
        parent.rowconfigure(0, weight=1)
        card.columnconfigure(0, weight=1)
        card.rowconfigure(0, weight=1)

        self._log_tabs = ttk.Notebook(card)
        self._log_tabs.grid(row=0, column=0, sticky="nsew")
        regular_card = ttk.Frame(self._log_tabs, padding=6)
        task_card = ttk.Frame(self._log_tabs, padding=6)
        self._log_tabs.add(regular_card, text="操作日志")
        self._log_tabs.add(task_card, text="任务日志")
        task_card.columnconfigure(0, weight=1)
        task_card.rowconfigure(0, weight=1)
        self._task_log_list = tk.Listbox(task_card, height=5, activestyle="none",
                                         font=("Microsoft YaHei UI", 9))
        self._task_log_list.grid(row=0, column=0, sticky="nsew")
        task_scroll = ttk.Scrollbar(task_card, orient="vertical", command=self._task_log_list.yview)
        task_scroll.grid(row=0, column=1, sticky="ns")
        self._task_log_list.configure(yscrollcommand=task_scroll.set)

        regular_card.columnconfigure(0, weight=1)
        regular_card.rowconfigure(0, weight=1)

        self._record_list = tk.Listbox(
            regular_card, height=8, activestyle="none", font=("Microsoft YaHei UI", 9)
        )
        self._record_list.grid(row=0, column=0, sticky="nsew", pady=(0, 6))
        record_scroll = ttk.Scrollbar(regular_card, orient="vertical", command=self._record_list.yview)
        record_scroll.grid(row=0, column=1, sticky="ns", pady=(0, 6))
        self._record_list.configure(yscrollcommand=record_scroll.set)
        buttons = ttk.Frame(card)
        buttons.grid(row=1, column=0, sticky="e")
        ttk.Button(buttons, text="复制日志", command=self._copy_log).pack(
            side="left", padx=(0, 8)
        )
        ttk.Button(buttons, text="退出助手", command=self._exit).pack(side="left")










    def _copy_log(self) -> None:
        """复制当前日志标签页的内容。"""
        active_log = (self._record_list, self._task_log_list)[self._log_tabs.index("current")]
        lines = list(active_log.get(0, tk.END))
        if not lines:
            messagebox.showinfo("复制日志", "当前没有日志可复制")
            return
        text = "\n".join(str(line) for line in lines)
        self.clipboard_clear()
        self.clipboard_append(text)
        self._set_status_text(f"已复制 {len(lines)} 条日志到剪贴板")
        self._status_label.config(foreground="#107C10")

    # ── 预设点位 / 自定义飞行点 ───────────────────────────────

    def _on_preset_selected(self, _event: Any = None) -> None:
        point = find_preset(self._preset_items, self._preset_var.get())
        if point is None:
            return
        self._coord_map_id = point.map_id
        self._x_var.set(f"{point.position[0]:.4f}")
        self._y_var.set(f"{point.position[1]:.4f}")
        self._z_var.set(f"{point.position[2]:.4f}")
        kind = {"flight": "自定义飞行点", "boss": "Boss"}.get(point.source, "NPC")
        self._preset_status_var.set(f"已选择：{point.name}（{kind}）")

    def _refresh_presets(
        self,
        map_id: int | None,
        phase: SessionPhase,
        *,
        force: bool = False,
        map_resource: str = "",
    ) -> None:
        if map_id is None:
            self._current_map_id = None
            self._current_map_resource = ""
            self._preset_items = ()
            self._preset_labels = {}
            self._preset_combo["values"] = []
            self._preset_var.set("当前地图暂无预设点位")
            self._preset_status_var.set("预设点位：等待地图识别")
            self._preset_combo.config(state="disabled")
            return
        if self._catalog is None:
            self._catalog = load_npc_catalog()
        resource = str(map_resource or "").strip().lower()
        if (
            map_id != self._current_map_id
            or resource != self._current_map_resource
            or force
            or not self._preset_items
        ):
            self._current_map_id = int(map_id)
            self._current_map_resource = resource
            if self._coord_map_id != int(map_id):
                self._coord_map_id = int(map_id)
            result = load_preset_points(
                int(map_id),
                catalog=self._catalog,
                map_resource=resource,
            )
            self._preset_items = result.points
            self._preset_labels = {point.label: point for point in result.points}
            labels = [point.label for point in result.points]
            self._preset_combo["values"] = labels
            if labels:
                current = self._preset_var.get()
                if current not in self._preset_labels:
                    self._preset_var.set(labels[0])
                point = find_preset(result.points, self._preset_var.get())
                if point is not None:
                    self._x_var.set(f"{point.position[0]:.4f}")
                    self._y_var.set(f"{point.position[1]:.4f}")
                    self._z_var.set(f"{point.position[2]:.4f}")
            else:
                self._preset_var.set("当前地图暂无预设点位")
            if result.error:
                self._preset_status_var.set(result.error)
            else:
                npc_count = sum(1 for point in result.points if point.source == "npc")
                boss_count = sum(1 for point in result.points if point.source == "boss")
                flight_count = sum(1 for point in result.points if point.source == "flight")
                self._preset_status_var.set(
                    f"预设点位：NPC {npc_count} + Boss {boss_count} + 自定义 {flight_count}，"
                    f"共 {len(result.points)} 个"
                )
        usable = phase == SessionPhase.READY and bool(self._preset_items)
        self._preset_combo.config(state="readonly" if usable else "disabled")
        self._preset_btn.config(state="normal" if usable else "disabled")

    def _refresh_flight_points_current(self) -> None:
        try:
            snapshot = self.session.snapshot()
        except Exception:
            return
        self._refresh_flight_points(snapshot)

    def _refresh_flight_points(self, snapshot: Any) -> None:
        map_id = getattr(snapshot, "map_id", None)
        tree = self._flight_tree
        children = tree.get_children()
        if children:
            tree.delete(*children)
        self._flight_rows = {}
        if map_id is None:
            self._flight_status_var.set("自定义飞行点：等待地图识别")
            self._flight_capture_btn.config(state="disabled")
            self._flight_teleport_btn.config(state="disabled")
            self._flight_delete_btn.config(state="disabled")
            return
        try:
            rows = iter_flight_points()
        except ValueError as exc:
            self._flight_status_var.set(f"自定义飞行点读取失败：{exc}")
            rows = []
        current = [row for row in rows if int(row.get("map_id") or 0) == int(map_id)]
        for index, row in enumerate(current):
            point_id = str(row.get("point_id") or "")
            iid = point_id if point_id and point_id not in self._flight_rows else f"row-{index}"
            position = " / ".join(f"{float(value):.4f}" for value in row.get("position") or [])
            self._flight_rows[iid] = row
            tree.insert(
                "",
                "end",
                iid=iid,
                values=(row.get("name") or "", position, row.get("updated_at") or ""),
            )
        self._flight_status_var.set(
            f"自定义飞行点：当前地图 {map_id} 共 {len(current)} 个"
        )
        usable = getattr(snapshot, "phase", None) == SessionPhase.READY
        self._flight_capture_btn.config(state="normal" if usable else "disabled")
        self._flight_teleport_btn.config(state="normal" if usable and current else "disabled")
        self._flight_delete_btn.config(state="normal" if current else "disabled")

    def _do_capture_flight_point(self) -> None:
        name = str(self._flight_name_var.get() or "").strip()
        if not name:
            messagebox.showerror("记录飞行点", "请先输入飞行点名称")
            return
        try:
            self.session.capture_flight_point(name)
        except Exception as exc:
            messagebox.showerror("记录飞行点", str(exc))
            return
        self._flight_status_var.set(f"正在记录飞行点“{name}”：读取当前地图与角色坐标…")

    def _do_delete_flight_point(self) -> None:
        selection = self._flight_tree.selection()
        if not selection:
            messagebox.showinfo("删除飞行点", "请先在列表中选择一个自定义飞行点")
            return
        row = self._flight_rows.get(str(selection[0]))
        if row is None:
            return
        name = str(row.get("name") or "")
        if not messagebox.askyesno("删除飞行点", f"确定删除当前地图的飞行点“{name}”吗？"):
            return
        try:
            result = delete_flight_point(
                str(row.get("point_id") or ""),
                map_id=int(row.get("map_id") or 0),
            )
        except Exception as exc:
            messagebox.showerror("删除飞行点", str(exc))
            return
        self._op_log("删除飞行点", f"{result.get('map_name')} / {name}")
        self._flight_status_var.set(f"已删除飞行点“{name}”")
        self._reload_points_after_change()

    def _do_flight_teleport(self) -> None:
        selection = self._flight_tree.selection()
        if not selection:
            messagebox.showinfo("飞行点瞬移", "请先在列表中选择一个自定义飞行点")
            return
        row = self._flight_rows.get(str(selection[0]))
        if row is None:
            return
        try:
            target = tuple(float(value) for value in row.get("position") or [])
        except (TypeError, ValueError):
            messagebox.showerror("飞行点瞬移", "该飞行点坐标无效")
            return
        # 飞行点是从角色当前位置记录的，碰撞网格可能只覆盖可行走区，跳过范围校验。
        self._teleport_tuple("飞行点瞬移", target, check_bounds=False)

























    def _set_task_progress(self, widget: ttk.Progressbar, rules: list[dict[str, Any]]) -> None:
        total = sum(max(0, int(row.get("target_count") or 0)) for row in rules)
        remaining = sum(max(0, int(row.get("remaining_count") or 0)) for row in rules)
        rule_ids = [row.get("rule_id") for row in rules]
        if not rules or not total or (getattr(widget, "_rule_ids", None) == rule_ids
                                      and remaining == getattr(widget, "_last_remaining", None)):
            return
        widget._rule_ids = tuple(rule_ids)
        widget._last_remaining = remaining
        widget["value"] = max(0.0, min(100.0, (total - remaining) * 100.0 / total))








    def _reload_points_after_change(self) -> None:
        try:
            snapshot = self.session.snapshot()
        except Exception:
            return
        self._refresh_presets(
            snapshot.map_id,
            snapshot.phase,
            force=True,
            map_resource=getattr(snapshot, "map_resource", ""),
        )
        self._refresh_flight_points(snapshot)

    # ── 事件泵 ────────────────────────────────────────────────

    def _poll_events(self) -> None:
        # 有些会话事件（尤其高频位置/状态）会在处理期间继续产生。每轮限量，
        # 防止 UI 线程一直清队列而无法响应点击、窗口消息和其他 after 回调。
        processed = 0
        deadline = time.perf_counter() + 0.012
        batch_limit = 100
        try:
            while processed < batch_limit and time.perf_counter() < deadline:
                kind, payload = self.session.events.get_nowait()
                processed += 1
                try:
                    if kind == "state":
                        self._on_state(payload)
                    elif kind == "position":
                        self._on_position(payload)
                    elif kind == "result":
                        self._mining_result(payload)
                        self._dungeon_result(payload)
                        self._on_result(payload)
                    elif kind == "notice":
                        self._on_result({"ok": True, "action": "提示", "message": str(payload)})
                    elif kind == "task_log" and isinstance(payload, dict):
                        stamp = time.strftime("%H:%M:%S")
                        self._task_log_records.append(f"[{stamp}] {payload.get('tag', '任务')}：{payload.get('message', '')}")
                        self._task_log_list.delete(0, tk.END)
                        for line in self._task_log_records:
                            self._task_log_list.insert(tk.END, line)
                        self._task_log_list.see(tk.END)
                    elif kind == "walk_status":
                        self.bigmap_set_status(str(payload))
                    elif kind == "tasks" and isinstance(payload, dict):
                        self._render_tasks(payload)
                    elif kind == "daily_tasks" and isinstance(payload, dict):
                        self._daily_task_event(payload)
                    elif kind == "dungeon_ticket" and isinstance(payload, dict):
                        self._dungeon_ticket_event(payload)
                    elif kind == "dungeon" and isinstance(payload, dict):
                        self._dungeon_event(payload)
                    elif kind == "mining" and isinstance(payload, dict):
                        self._mining_event(payload)
                    elif kind == "farm_stopped":
                        self._farm_enabled = False
                        self._farm_toggle_btn.config(text="开启挂机")
                        reason = payload.get("reason", "副本运行")
                        self._farm_status_var.set(f"{reason}，挂机已停止")
                        self._set_range_farm_panel_state(False, f"{reason}，范围挂机已停止")
                        # 微信开启的挂机被副本顶掉时，把这轮刷到的道具推过去。
                        for task in ("farm", "range_farm"):
                            self._clawbot_push_loot(self._clawbot_loot_finish(task))
                except Exception as exc:
                    # 单条事件渲染失败不能杀死事件泵，否则面板会永远停在旧状态。
                    disk_log_exception("面板事件", exc)
        except queue.Empty:
            pass
        try:
            if self.winfo_exists():
                # 队列仍有积压时尽快让出后续一轮处理，但每一轮都会回到 Tk，
                # 让窗口输入和其他回调获得调度机会。
                delay = 0 if not self.session.events.empty() else 100
                self.after(delay, self._poll_events)
        except tk.TclError:
            return

    def _write_instance_state(self) -> None:
        """把挂机运行状态写入运行时文件，供独立的聊天监听脚本判断是否告警。"""
        path = (local_root(Path(__file__).resolve().parents[2]) / "runtime" / "reports"
                / f"instance_state_{self.session.pid}.json")
        payload = {
            "pid": int(self.session.pid),
            "farm": bool(self._farm_enabled),
            "range_farm": bool(self._range_farm_enabled),
            "updated_at": time.time(),
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            disk_log_exception("实例状态", exc)

    def _poll_presence(self) -> None:
        """定时扫描附近玩家：关注名单/内置监测名的出现推送与就近避让。"""
        now = time.monotonic()
        if now < self._presence_next_at:
            return
        self._presence_next_at = now + 1.0
        try:
            from tools import clawbot
            binding = clawbot.load_binding()
            from tools.chat_listen import DEFAULT_WATCH_NAMES, any_farm_running
            watch_names = {str(name).strip() for name in (binding.get("watch_names") or [])
                           if str(name).strip()}
            rows = self.session.nearby_players()
            try:
                role = self.session.snapshot().role_name or ""
            except Exception:  # noqa: BLE001
                role = ""
        except Exception:  # noqa: BLE001
            return
        # 微信推送需要凭证；避让与推送解耦，没绑微信也要能站街/停手。
        push_enabled = bool(binding.get("notify_enabled", True)
                            and binding.get("context_token"))
        present: set[str] = set()
        closest: tuple[str, float] | None = None
        for row in rows:
            name = str(row.get("name") or "")
            if not name or (role and name == role):
                continue
            if not (name in watch_names
                    or any(word and word in name for word in DEFAULT_WATCH_NAMES)):
                continue
            present.add(name)
            distance = row.get("distance")
            if (isinstance(distance, (int, float))
                    and (closest is None or float(distance) < closest[1])):
                closest = (name, float(distance))
            if not push_enabled:
                continue
            if name not in self._presence_seen:
                self._presence_seen[name] = now
                if now - self._presence_last_push.get(name, 0.0) >= 60.0:
                    self._presence_last_push[name] = now
                    # 关注名单与内置监测词同样处理：挂机时都置顶窗口并响警示音。
                    alert = ((self._farm_enabled or self._range_farm_enabled
                              or any_farm_running())
                             and bool(binding.get("alert_on_anomaly", True)))
                    threading.Thread(target=self._push_presence,
                                     args=(role, name, distance, alert, False), daemon=True,
                                     name=f"presence-push-{self.session.pid}").start()
            # 停留检测：贴身 10 米内连续约 1 秒，再推一次。
            close = (isinstance(distance, (int, float))
                     and distance <= PRESENCE_CLOSE_METERS)
            if close:
                since = self._presence_close_since.setdefault(name, now)
                if (now - since >= PRESENCE_LINGER_SECONDS
                        and name not in self._presence_linger_sent):
                    self._presence_linger_sent.add(name)
                    threading.Thread(target=self._push_presence,
                                     args=(role, name, distance, False, True), daemon=True,
                                     name=f"presence-linger-{self.session.pid}").start()
            else:
                self._presence_close_since.pop(name, None)
                self._presence_linger_sent.discard(name)
        self._apply_watch_guard(binding, closest)
        if not push_enabled:
            self._presence_seen.clear()
            return
        for name in list(self._presence_seen):
            if name not in present:
                self._presence_seen.pop(name, None)
                self._presence_close_since.pop(name, None)
                self._presence_linger_sent.discard(name)

    def _apply_watch_guard(self, binding: dict, closest: tuple[str, float] | None) -> None:
        """名单/内置监测的人贴近时站街，读到提问文件时停手等用户处理。"""
        try:
            guard_on = bool(binding.get("watch_guard_enabled", True)
                            and (self._farm_enabled or self._range_farm_enabled))
        except Exception:  # noqa: BLE001
            return
        if not guard_on:
            self._presence_guard_missing_at = 0.0
            self.session.clear_watch_guard(reason="避让未启用")
            self._watch_guard_status_var.set("")
            return
        threshold = float(getattr(self.session, "_farm_remote_attack_range", 8.0) or 8.0)
        now = time.monotonic()
        if closest is not None and closest[1] <= threshold:
            self.session.set_watch_guard("near", name=closest[0], distance=closest[1])
            self._presence_guard_missing_at = 0.0
        elif self.session.watch_guard_state() == "near":
            if not self._presence_guard_missing_at:
                self._presence_guard_missing_at = now
            elif now - self._presence_guard_missing_at >= 5.0:
                # 连续 5 秒没有贴身目标才解除，避免在阈值边界反复切换。
                self._presence_guard_missing_at = 0.0
                self.session.clear_watch_guard("near", reason="监测对象已离开")
        else:
            self._presence_guard_missing_at = 0.0
        try:
            from tools.chat_listen import watch_alert_path
            alert = json.loads(watch_alert_path(self.session.pid).read_text(encoding="utf-8"))
            alert_at = float(alert.get("at") or 0)
        except (OSError, ValueError, TypeError):
            alert, alert_at = None, 0.0
        if alert and alert_at > self._watch_alert_seen and time.time() - alert_at <= 30.0:
            self._watch_alert_seen = alert_at
            self.session.set_watch_guard("question", name=str(alert.get("name") or ""))
        self._watch_guard_status_var.set(self.session.watch_guard_text())

    def _push_presence(self, role: str, name: str, distance: float | None,
                       alert: bool = False, linger: bool = False) -> None:
        if alert:
            try:
                from tools.chat_listen import alert_game_window, play_alert_sound
                alert_game_window(self.session.pid)
                play_alert_sound()
            except Exception as exc:  # noqa: BLE001
                disk_log_exception("出现告警", exc)
        shot = None
        try:
            from tools import clawbot, clawbot_shot
            binding = clawbot.load_binding()
            gap = f"{distance:g} 米" if isinstance(distance, (int, float)) else "未知"
            guard = self.session.watch_guard_state()
            fields = [("玩家", name), ("距离", gap)]
            if guard == "question":
                fields.append(("处理", "已暂停攻击，等你回来"))
            elif guard == "near":
                fields.append(("处理", "已暂停寻路，原地站街"))
            text = clawbot.format_notice("停留" if linger else "出现",
                                         role=role, fields=fields)
            if verbose_diagnostics() and bool(binding.get("watch_screenshot_enabled", True)):
                now = time.monotonic()
                if now - self._presence_shot_at >= 30.0:
                    self._presence_shot_at = now
                    shot = clawbot_shot.capture_shot(self.session.pid, tag="presence")
            if shot is not None:
                clawbot.send_text_and_image(text, shot, binding)
            else:
                clawbot.send_text(text, binding)
        except Exception as exc:  # noqa: BLE001
            disk_log_exception("出现推送", exc)

    def _sync_window_title(self) -> None:
        """把正在跑的任务同步到窗口标题，例如 [挂机中][挖矿中]。"""
        labels = []
        if getattr(self, "_task_enabled", False):
            labels.append("每日任务")
        if getattr(self, "_farm_enabled", False):
            labels.append("挂机中")
        if getattr(self, "_range_farm_enabled", False):
            labels.append("范围挂机中")
        if getattr(self, "_dungeon_active", False) or getattr(self, "_dungeon_pending", False):
            labels.append("副本中")
        if getattr(self, "_mining_active", False) or getattr(self, "_mining_pending", False):
            labels.append("挖矿中")
        base = f"侠义九州 · 功能面板 · PID {self.session.pid}"
        title = "".join(f"[{label}]" for label in labels) + (f" {base}" if labels else base)
        if title != getattr(self, "_window_title", ""):
            self._window_title = title
            self.title(title)

    def _poll_snapshot(self) -> None:
        """状态兜底：即使 state 事件丢失，也按会话快照修正头部与按钮。"""
        try:
            if self._state_events == 0 and not self._state_event_warned:
                if time.monotonic() - self._created_at > 5:
                    self._state_event_warned = True
                    disk_log("面板", "5 秒内未收到 state 事件，已改用会话快照兜底", level=logging.WARNING)
            self._apply_header(self.session.snapshot())
        except Exception as exc:
            disk_log_exception("面板状态", exc)
        self._write_instance_state()
        self._sync_window_title()
        self._poll_presence()
        try:
            self._task_schedule_tick()
        except Exception as exc:  # noqa: BLE001
            disk_log_exception("任务调度", exc)
        now = time.monotonic()
        if now >= self._listener_check_at:
            self._listener_check_at = now + 10.0
            try:
                self._start_chat_listener()
            except Exception as exc:  # noqa: BLE001
                disk_log_exception("聊天监听", exc)
        try:
            if self.winfo_exists():
                self.after(1000, self._poll_snapshot)
        except tk.TclError:
            pass

    def _on_position(self, position: Any) -> None:
        """高频坐标推送：只更新坐标标签，不做完整状态同步，避免滑块/按钮抖动。"""
        if position is None:
            return
        self._xyz_var.set(f"坐标：{self._fmt_pos(position)}")

    def _apply_header(self, snapshot: Any) -> None:
        """只同步头部状态与按钮可用性（轻量，可每秒兜底调用）。"""
        self._phase = snapshot.phase
        self._phase_label.config(
            text=f"● {phase_text(snapshot.phase.value)}",
            fg=phase_color(snapshot.phase.value),
        )
        role = snapshot.role_name or "角色读取中"
        self._role_var.set(f"角色：{role}")
        if snapshot.map_id is not None:
            map_text = f"{snapshot.map_name or '未知地图'}（{snapshot.map_id}）"
            self._map_var.set(f"地图：{map_text}")
        else:
            self._map_var.set("地图：未识别")
        if snapshot.position is not None:
            self._xyz_var.set(f"坐标：{self._fmt_pos(snapshot.position)}")
        self._speed_base_text = self._fmt_num(snapshot.speed_baseline)
        self._speed_target_var.set(self._speed_target_text(snapshot.speed_target))
        self._camera_base_text = self._fmt_num(snapshot.camera_baseline)
        self._camera_target_var.set(self._camera_target_text(snapshot.camera_target))
        usable = snapshot.phase == SessionPhase.READY
        for widget in (self._forward_btn, self._coord_btn):
            widget.config(state="normal" if usable else "disabled")
        self._line_btn.config(state="normal" if usable and not self._line_busy else "disabled")
        self._restore_btn.config(
            state="normal" if usable and snapshot.history_depth > 0 else "disabled"
        )
        self._restore_btn.config(
            text=f"复原坐标（{snapshot.history_depth}）" if snapshot.history_depth else "复原坐标"
        )
        self._speed_toggle_btn.config(
            text=(
                f"关闭加速（{float(snapshot.speed_target):g}）"
                if snapshot.speed_target is not None
                else "开启加速"
            ),
            state="normal" if usable else "disabled",
        )
        self._reset_camera_btn.config(
            state="normal" if usable and snapshot.camera_baseline is not None else "disabled"
        )
        self._camera_slider.config(state="normal" if usable else "disabled")
        self._speed_slider.config(state="normal" if usable else "disabled")
        self._flight_capture_btn.config(
            state="normal" if usable and snapshot.map_id is not None else "disabled"
        )
        self._farm_toggle_btn.config(
            state="normal" if usable or self._farm_enabled else "disabled"
        )
        self._range_farm_btn.config(
            state="normal" if usable or self._range_farm_enabled else "disabled"
        )
        self._quick_range_farm_btn.config(
            state="normal" if usable or self._range_farm_enabled or self._farm_enabled else "disabled"
        )
        self._refresh_range_farm_button_text()
        task_state = "normal" if usable or self._task_enabled else "disabled"
        self._task_refresh_btn.config(state=task_state)
        self._task_toggle_btn.config(state=task_state)
        self._dungeon_start_btn.config(
            state="normal" if (usable or self._dungeon_active) and not self._dungeon_pending else "disabled"
        )

    def _on_state(self, snapshot: Any) -> None:
        self._state_events += 1
        self._apply_header(snapshot)
        self._refresh_presets(
            snapshot.map_id,
            snapshot.phase,
            map_resource=getattr(snapshot, "map_resource", ""),
        )
        if snapshot.map_id != self._last_map_id:
            self._last_map_id = snapshot.map_id
            self._coord_map_id = snapshot.map_id
            if not self._preset_items and snapshot.position is not None:
                # 新地图没有预设时，至少把坐标框重置为玩家当前位置，避免旧图坐标残留。
                self._x_var.set(f"{float(snapshot.position[0]):.4f}")
                self._y_var.set(f"{float(snapshot.position[1]):.4f}")
                self._z_var.set(f"{float(snapshot.position[2]):.4f}")
            self._refresh_flight_points(snapshot)
        self._sync_speed_slider(snapshot)
        self._sync_camera_slider(snapshot)
        self._maybe_auto_apply_local_fashion(snapshot)

    def _speed_target_text(self, target: Any) -> str:
        """未开启时直接显示滑块当前刻度，开启后显示锁定值。"""
        value = target if target is not None else self.speed_value()
        shown = f"{float(value):g}" if value is not None else "未设置"
        return f"目标：{shown} / 原始：{self._speed_base_text}"

    def _camera_target_text(self, target: Any) -> str:
        """未写入时显示滑块当前刻度，写入后显示目标视高。"""
        value = target
        if value is None:
            try:
                value = float(self._camera_slider.get())
            except (TypeError, ValueError):
                value = None
        shown = f"{float(value):g}" if value is not None else "未设置"
        return f"视高：{shown} / 原始：{self._camera_base_text}"

    def _on_speed_slider(self, _value: Any = None) -> None:
        if self._syncing:
            return
        self._speed_target_var.set(self._speed_target_text(None))

    def _on_camera_slider(self, _value: Any = None) -> None:
        if self._syncing:
            return
        self._camera_target_var.set(self._camera_target_text(None))

    def _sync_speed_slider(self, snapshot: Any) -> None:
        self._syncing = True
        try:
            # 拖动过程中禁止被状态快照弹回，松手提交后才允许同步到目标值。
            if self._dragging != "speed":
                # 关闭加速时保留用户当前选择，不把滑块拉回原始移速。
                if snapshot.speed_target is not None:
                    self._speed_slider.set(min(SPEED_MAX, max(SPEED_MIN, float(snapshot.speed_target))))
        finally:
            self._syncing = False

    def _sync_camera_slider(self, snapshot: Any) -> None:
        """拖动过程中不回弹；其余时间把滑块同步到当前目标/基线视高。"""
        if self._dragging == "camera":
            return
        self._syncing = True
        try:
            value = snapshot.camera_target
            if value is None:
                value = snapshot.camera_baseline
            if value is not None:
                height = min(HEIGHT_MAX, max(HEIGHT_MIN, float(value)))
                self._camera_slider.set(height)
                self._camera_target_var.set(self._camera_target_text(snapshot.camera_target))
        finally:
            self._syncing = False

    def _render_records(self) -> None:
        """把本实例的操作记录刷到日志列表；只渲染自己的队列。"""
        self._record_list.delete(0, tk.END)
        for record_stamp, name, text in self._records:
            for line in _wrap_operation_log(f"[{record_stamp}] {name}：{text}"):
                self._record_list.insert(tk.END, line)
        self._record_list.see(tk.END)

    def _clawbot_log_command(self, text: str, reply: str) -> None:
        """微信指令记进目标号自己的操作日志，其他实例的面板看不到。"""
        stamp = time.strftime("%H:%M:%S")
        head = (reply or "").splitlines()[0] if reply else ""
        self._records.append((stamp, "微信指令", f"{text} → {head}" if head else text))
        self._render_records()

    def _on_result(self, payload: dict[str, Any]) -> None:
        action = str(payload.get("action") or "操作")
        message = str(payload.get("message") or "")
        ok = bool(payload.get("ok", True))
        stamp = time.strftime("%H:%M:%S")
        self._op_log(action, message or "(无消息)")
        # 挂机保障已由会话层记录失败，避免同一警告写两次。
        if not ok and not verbose_diagnostics() and not action.startswith("挂机保障·"):
            disk_log(action, f"{self._owner_label()}｜{message or '(无消息)'}", level=logging.WARNING)
        self._records.append((stamp, action, message))
        self._render_records()
        self._set_status_text(message)
        if action == "切换线路":
            self._line_busy = False
            self._line_btn.config(state="normal" if self._phase == SessionPhase.READY else "disabled")
        if action == "大地图瞬移":
            self.bigmap_set_status(("飞行完成：" if ok else "飞行已取消：") + message)
        if action in ("大地图标注", "清除地图标注", "清除旧地图标注"):
            self.bigmap_set_status(message)
        if ok and message:
            self._status_label.config(foreground="#107C10")
        elif message:
            self._status_label.config(foreground=ERROR)
        if ok and action == "记录飞行点":
            self._reload_points_after_change()
        if ok and action == "读取任务" and isinstance(payload.get("detail"), dict):
            self._render_tasks(payload["detail"], diagnose=True)

    # ── 数值格式化 ─────────────────────────────────────────────

    @staticmethod
    def _fmt_pos(position: Any) -> str:
        try:
            x, y, z = (float(value) for value in position)
        except Exception:
            return "--"
        return f"{x:.2f}, {y:.2f}, {z:.2f}"

    @staticmethod
    def _fmt_num(value: Any) -> str:
        if value is None:
            return "--"
        try:
            return f"{float(value):.2f}"
        except Exception:
            return "--"

    # ── 瞬移动作 ──────────────────────────────────────────────

    def _do_switch_line(self) -> None:
        try:
            line = int(self._line_var.get().strip())
            self.session.switch_line(line)
        except (ValueError, RuntimeError) as exc:
            messagebox.showerror("切换线路", str(exc) if str(exc) else "请输入有效的线路号")
            return
        self._line_busy = True
        self._line_btn.config(state="disabled")
        self._set_status_text(f"正在切换到 {line} 线，等待结果…")

    def _do_forward(self) -> None:
        try:
            distance = float(self._forward_var.get().strip())
        except ValueError:
            messagebox.showerror("向前传送", "请输入有效的数字距离")
            return
        try:
            self.session.teleport_forward(distance)
        except Exception as exc:
            messagebox.showerror("向前传送", str(exc))

    def _do_preset_teleport(self) -> None:
        point = find_preset(self._preset_items, self._preset_var.get())
        if point is None:
            messagebox.showinfo("预设点位", "请先选择一个预设点位")
            return
        if self._current_map_id is not None and point.map_id != self._current_map_id:
            self._refresh_flight_points_current()
            messagebox.showwarning(
                "预设点位",
                "该点位属于旧地图，已刷新列表；请重新选择当前地图的点位",
            )
            return
        self._on_preset_selected()
        if point.source == "npc":
            # NPC 可能站在碰撞网格外，这里不再做范围校验。
            try:
                self.session.teleport_to_npc(int(point.point_id))
            except (TypeError, ValueError) as exc:
                messagebox.showerror("预设点位瞬移", str(exc))
            return
        if point.source == "boss":
            try:
                self.session.teleport_near(point.position)
            except (TypeError, ValueError) as exc:
                messagebox.showerror("预设点位瞬移", str(exc))
            return
        self._teleport_tuple("预设点位瞬移", point.position, check_bounds=False)

    def _do_coordinates(self) -> None:
        if (
            self._coord_map_id is not None
            and self._current_map_id is not None
            and self._coord_map_id != self._current_map_id
        ):
            messagebox.showwarning(
                "瞬移到坐标",
                "坐标来自旧地图；地图已切换，请重新选择点位或输入坐标",
            )
            return
        try:
            target = (
                float(self._x_var.get().strip()),
                float(self._y_var.get().strip()),
                float(self._z_var.get().strip()),
            )
        except ValueError:
            messagebox.showerror("瞬移到坐标", "X / Y / Z 必须是数字")
            return
        self._teleport_tuple("瞬移到坐标", target)

    def _convert_world_to_local(self) -> None:
        """把当前地图的世界坐标换算成本地坐标并回填 X/Y/Z。"""
        map_id = self._current_map_id
        if not map_id:
            messagebox.showinfo("世界→本地", "当前地图尚未识别")
            return
        try:
            world = (
                float(self._x_var.get().strip()),
                float(self._y_var.get().strip()),
                float(self._z_var.get().strip()),
            )
        except ValueError:
            messagebox.showerror("世界→本地", "X / Y / Z 必须是数字")
            return
        try:
            from tools.wsp_adapter import world_to_local

            local, offset = world_to_local(int(map_id), world)
        except Exception as exc:
            messagebox.showerror("世界→本地", str(exc))
            return
        self._coord_map_id = int(map_id)
        self._x_var.set(f"{local[0]:.4f}")
        self._y_var.set(f"{local[1]:.4f}")
        self._z_var.set(f"{local[2]:.4f}")
        self._preset_status_var.set(
            f"世界→本地：地图 {map_id}，偏移 {offset[0]:.2f}/{offset[1]:.2f}/{offset[2]:.2f}"
        )

    def _teleport_tuple(
        self,
        title: str,
        target: tuple[float, float, float],
        *,
        check_bounds: bool = True,
    ) -> None:
        if len(target) != 3:
            messagebox.showerror(title, "坐标必须是三个数字")
            return
        if not all(abs(float(value)) <= 100_000 for value in target):
            messagebox.showerror(title, "坐标数值超出合理范围")
            return
        try:
            self.session.teleport_to_coordinates(
                (float(target[0]), float(target[1]), float(target[2])),
                check_bounds=check_bounds,
            )
        except Exception as exc:
            messagebox.showerror(title, str(exc))

    def _do_restore(self) -> None:
        try:
            self.session.restore_position()
        except Exception as exc:
            messagebox.showerror("复原坐标", str(exc))

    # ── 视高滑块 ──────────────────────────────────────────────

    def _start_camera_drag(self, _event: Any = None) -> None:
        self._dragging = "camera"

    def _camera_commit(self, _event: Any = None) -> None:
        """松手后写入一次视高并回读，避免拖动过程连续写内存。"""
        try:
            if self._syncing:
                return
            height = min(HEIGHT_MAX, max(HEIGHT_MIN, float(self._camera_slider.get())))
            self.session.set_camera_height(round(height))
        except Exception as exc:
            messagebox.showerror("应用视高", str(exc))
        finally:
            self._dragging = None

    def _reset_camera_height(self) -> None:
        try:
            self.session.reset_camera_height()
        except Exception as exc:
            messagebox.showerror("重置视高", str(exc))

    # ── 速度（步长 0.5，游戏覆盖时自动保持）──────────────────

    def _toggle_speed(self) -> None:
        """加速开关：开启时锁定滑块值，关闭时恢复原始移速。"""
        try:
            if self.session.snapshot().speed_target is not None:
                self.session.reset_speed()
            else:
                self.session.set_speed(self.speed_value())
        except Exception as exc:
            messagebox.showerror("加速开关", str(exc))

    def _start_speed_drag(self, _event: Any = None) -> None:
        self._dragging = "speed"

    def _speed_commit(self, _event: Any = None) -> None:
        """松开滑块：仅在加速已开启时更新锁定值，关闭时只记住选择。"""
        if self._syncing:
            return
        try:
            if self.session.snapshot().speed_target is not None:
                self.session.set_speed(self.speed_value())
        except Exception as exc:
            messagebox.showerror("应用速度", str(exc))
        finally:
            self._dragging = None

    # ── 生命周期 ──────────────────────────────────────────────

    def _reinitialize(self) -> None:
        try:
            self._on_reinitialize()
        except Exception as exc:
            messagebox.showerror("重新初始化", str(exc))

    def _exit(self) -> None:
        if not messagebox.askyesno(
            "退出助手",
            "将还原当前游戏的速度与视距并退出当前助手，是否继续？",
        ):
            return
        try:
            self._on_exit()
        except Exception as exc:
            messagebox.showerror("退出助手", str(exc))
