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
from typing import Any, Callable

from app.core.build_profile import verbose_diagnostics
from app.core.logging import disk_log, disk_log_exception, disk_operation_log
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
from tools.line_switch import DEFAULT_LINE_MAX
from tools.trading_bank import QUALITY_NAMES, SORT_TYPES, format_remaining, trading_categories, trading_category_names
from tools.trading_sweep import (KEYWORD_ITEM_MODE, load_rules, normalize_rule, save_rules, parse_sweep_interval,
                                 load_sweep_interval, load_sweep_lane_gap, parse_sweep_lane_gap, load_bid_lanes, parse_bid_lanes,
                                 save_sweep_interval, item_sync_price, load_sweep_profit_ratio, parse_profit_ratio,
                                 load_sweep_price_sync_minutes, parse_sweep_price_sync_minutes,
                                 DEFAULT_SWEEP_PROFIT_RATIO)
from tools.trading_resell import (DEFAULT_MIN_LIST_COUNT,
                                  load_rules as load_resell_rules,
                                  normalize_rule as normalize_resell_rule,
                                  save_rules as save_resell_rules,
                                  save_pending_listing as save_resell_pending_listing,
                                  listing_price as resell_listing_price,
                                  profit_preview as resell_profit_preview)
from common.paths import local_root

PANEL_WIDTH = 760
PANEL_HEIGHT = 500
TAB_MIN_WIDTH = 90
FORWARD_DEFAULT = 5.0
SPEED_DEFAULT = 10.0
HEIGHT_DEFAULT = 50
FARM_SETTINGS_PATH = local_root(Path(__file__).resolve().parents[2]) / "runtime" / "reports" / "farm_settings.json"
MAINTENANCE_SETTINGS_PATH = local_root(Path(__file__).resolve().parents[2]) / "runtime" / "reports" / "farm_maintenance.json"
TRADING_SWEEP_SETTINGS_PATH = local_root(Path(__file__).resolve().parents[2]) / "runtime" / "reports" / "trading_sweep_settings.json"
TRADING_SWEEP_OPTIONS_PATH = TRADING_SWEEP_SETTINGS_PATH.with_name("trading_sweep_options.json")
TRADING_RESELL_SETTINGS_PATH = TRADING_SWEEP_SETTINGS_PATH.with_name("trading_resell_settings.json")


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
            or death_line_switch is None or line_max is None):
        # 别的卡片保存时没带这些设置：保留文件里的值，别被重置。
        existing = _load_farm_settings()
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
        self._sweep_rules = load_rules(TRADING_SWEEP_SETTINGS_PATH)
        self._resell_rules = load_resell_rules(TRADING_RESELL_SETTINGS_PATH)
        self._resell_sales_stats: dict[str, Any] = {}
        self._sweep_interval = load_sweep_interval(TRADING_SWEEP_OPTIONS_PATH)
        self._sweep_lane_gap = load_sweep_lane_gap(TRADING_SWEEP_OPTIONS_PATH)
        self._bid_lanes = load_bid_lanes(TRADING_SWEEP_OPTIONS_PATH)
        self._sweep_profit_ratio = load_sweep_profit_ratio(TRADING_SWEEP_OPTIONS_PATH)
        self._sweep_price_sync_minutes = load_sweep_price_sync_minutes(TRADING_SWEEP_OPTIONS_PATH)
        self._sweep_remaining_to_submit: dict[int, int] = {}
        self._sweep_unknown_results: set[int] = set()
        self._sweep_refresh_config = None
        self._sweep_config_window = None
        self._resell_config_window = None
        self._resell_config_status_var = None
        self._trading_purchase_window = None
        self._refresh_trading_purchase_window = None
        self._trading_resell_window = None
        self._refresh_trading_resell_window = None
        self._sweep_enabled = False
        self._sweep_auto_pending = False
        self._resell_enabled = False
        self._delist_running = False
        self._sweep_stopping = False
        self._sweep_diagnostic_only = False
        self._sweep_round = 0
        self._sweep_log_records: deque[str] = deque(maxlen=300)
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

        self._trading_keyword_var = tk.StringVar(value="")
        self._trading_attribute_var = tk.StringVar(value="")
        self._trading_category_var = tk.StringVar(value="全部")
        self._trading_subcategory_var = tk.StringVar(value="全部")
        self._trading_grades_var = tk.StringVar(value="")
        self._trading_kind_var = tk.StringVar(value="道具")
        self._trading_quality_var = tk.StringVar(value="全部")
        self._trading_sort_var = tk.StringVar(value="价格升序")
        self._trading_page_var = tk.StringVar(value="1")
        self._trading_price_var = tk.StringVar(value="")
        self._trading_below_avg_var = tk.BooleanVar(value=False)
        self._trading_status_var = tk.StringVar(
            value="交易行：可在后台查询；若提示组件未就绪，请先打开交易行购买界面"
        )
        self._trading_rows: list[dict[str, Any]] = []
        self._trading_tree_map: dict[str, dict[str, Any]] = {}
        self._trading_busy = False
        self._trading_page = 1
        self._trading_total_page = 0
        self._trading_pages_read = 0
        self._trading_result_conditions = ""
        self._trading_pending_conditions = ""
        self._trading_pending_keyword = ""
        self._trading_result_keyword = ""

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
            trading_tabs = getattr(self, "_trading_tabs", None)
            if selected is getattr(self, "_trading_page", None) and trading_tabs is not None:
                children = [trading_tabs.nametowidget(tab) for tab in trading_tabs.tabs()]
                tallest_child = max((page.winfo_reqheight() for page in children), default=0)
                active_child = (trading_tabs.nametowidget(trading_tabs.select())
                                if trading_tabs.select() else None)
                if active_child is not None:
                    page_height -= tallest_child - active_child.winfo_reqheight()
            chrome = max(0, tabs.winfo_reqheight() - tallest)
            outer = max(0, self.winfo_reqheight() - tabs.winfo_reqheight())
            height = max(height, page_height + chrome + outer)
        # 留几像素余量，避免不同 DPI 下页脚/边框被裁掉。
        self.geometry(f"{width + 4}x{height + 8}")

    def _on_page_tab_changed(self, event: Any) -> None:
        """切页后按新页面重新适配窗口高度。"""
        if event.widget in (getattr(self, "_tabs", None), getattr(self, "_task_tabs", None),
                            getattr(self, "_trading_tabs", None)):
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
            ("扫货", "_sweep_enabled", "_sweep_status_var"),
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

    # ── 快捷键（Shift+W 向前传送 / Shift+T 速度开关）─────────

    def _bind_shortcuts(self) -> None:
        self.bind("<KeyPress>", self._on_panel_keypress)

    def _editing_input(self) -> bool:
        focus = self.focus_get()
        return isinstance(focus, (ttk.Entry, tk.Entry, ttk.Combobox, tk.Listbox, tk.Text))

    def _on_panel_keypress(self, event: Any) -> str | None:
        if self._editing_input() or self._hotkey_hook is None:
            return None
        from app.core.hotkey_config import parse
        state = int(getattr(event, "state", 0))
        mods = tuple(name for name, bit in (("CTRL", 0x0004), ("ALT", 0x0008), ("SHIFT", 0x0001)) if state & bit)
        vk = int(getattr(event, "keycode", 0))
        bindings = self._hotkey_hook.bindings()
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

    def _on_bigmap_annotations(self, *, clear: bool = False) -> None:
        try:
            self.session.annotate_bigmap(clear=clear)
        except RuntimeError as exc:
            self.bigmap_set_status(str(exc))
            return
        self.bigmap_set_status("正在清除采集点标注…" if clear else "正在标注当前地图…")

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
        common.columnconfigure(0, weight=3)
        common.columnconfigure(1, weight=4)
        common.rowconfigure(0, weight=1)
        common.rowconfigure(1, weight=1)

        pk = ttk.Frame(tabs, padding=8)
        tabs.add(pk, text="PK辅助")
        pk.columnconfigure(0, weight=1)

        points = ttk.Frame(tabs, padding=8)
        tabs.add(points, text="飞行点")
        points.columnconfigure(0, weight=1)
        points.rowconfigure(2, weight=1)

        trading = ttk.Frame(tabs, padding=8)
        tabs.add(trading, text="交易行")
        trading.columnconfigure(0, weight=1)
        trading.rowconfigure(0, weight=1)
        self._trading_page = trading
        trading_tabs = ttk.Notebook(trading)
        trading_tabs.grid(row=0, column=0, sticky="nsew")
        trading_tabs.bind("<<NotebookTabChanged>>", self._on_page_tab_changed, add="+")
        self._trading_tabs = trading_tabs
        trading_query_page = ttk.Frame(trading_tabs, padding=8)
        trading_task_page = ttk.Frame(trading_tabs, padding=8)
        trading_query_page.columnconfigure(0, weight=1)
        trading_query_page.rowconfigure(2, weight=1)
        trading_task_page.columnconfigure(0, weight=1)
        trading_tabs.add(trading_query_page, text="交易行查询")
        trading_tabs.add(trading_task_page, text="交易行任务（扫货关 / 转卖关）")
        self._trading_query_page = trading_query_page
        self._trading_task_page = trading_task_page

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
        self._build_teleport_card(common)
        self._build_camera_card(common)
        self._build_speed_card(common)
        ttk.Checkbutton(common, text="锁人", variable=self._pk_lock_var,
                        command=self._apply_pk).grid(row=2, column=0, sticky="w", pady=(6, 0))
        ttk.Checkbutton(common, text="自动反击", variable=self._counter_attack_var,
                        command=self._apply_counter_attack).grid(
            row=2, column=1, sticky="w", pady=(6, 0))
        ttk.Label(common, text="被攻击").grid(row=2, column=2, sticky="e", pady=(6, 0))
        ttk.Spinbox(common, from_=1, to=5, width=4, textvariable=self._counter_hits_var,
                    command=self._apply_counter_attack).grid(
            row=2, column=3, sticky="w", pady=(6, 0))
        ttk.Label(common, text="次后反击").grid(row=2, column=4, sticky="w", pady=(6, 0))
        ttk.Checkbutton(common, text="自动拾取掉落盒（自己的/队伍）",
                        variable=self._loot_drops_var,
                        command=self._apply_loot_drops).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self._build_flight_card(points)
        self._build_trading_card(trading_query_page)
        self._build_trading_tasks(trading_task_page)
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
        ttk.Button(model_row, text="补下载模型",
                   command=self._clawbot_download_model).pack(side="left", padx=(8, 0))
        ttk.Label(model_row, textvariable=self._clawbot_model_status_var,
                  foreground="#666").pack(side="left", padx=(8, 0))
        self._clawbot_command_var = tk.BooleanVar(
            value=bool(self._clawbot_binding.get("command_enabled", True)))
        ttk.Checkbutton(card, text="允许微信指令控制（状态/开关挂机、任务）",
                        variable=self._clawbot_command_var,
                        command=self._clawbot_toggle_command).grid(
            row=14, column=0, columnspan=2, sticky="w", pady=(2, 0))
        ttk.Label(card, text="绑定后请在微信给机器人发一条任意消息，再点“我已发消息，获取推送凭证”；"
                             "监听脚本随面板自动启停，日志见 runtime/reports。",
                  wraplength=620, foreground="#666").grid(
            row=15, column=0, columnspan=2, sticky="w", pady=(4, 0))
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
        if tool in ("farm", "range_farm", "task", "trade_sweep", "dungeon"):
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
        if tool == "trade_sweep":
            return self._clawbot_set_sweep(enabled)
        if tool == "dungeon":
            return self._clawbot_tracked_switch(tool, bool(enabled),
                                               self._clawbot_set_dungeon)
        if tool == "loot_stats":
            return self._clawbot_loot_stats()
        if tool == "sweep_stats":
            return self._clawbot_sweep_stats()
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
        """一次开关多个任务，例如“开挂机和扫货”。"""
        names = {"farm": "普通挂机", "range_farm": "范围挂机", "task": "自动任务",
                 "trade_sweep": "扫货", "dungeon": "副本"}
        enabled = bool(parsed.get("enabled"))
        tasks = [task for task in dict.fromkeys(parsed.get("tasks") or [])
                 if task in names]
        if not tasks:
            return "没识别出要开关的任务"
        setters = {
            "farm": self._clawbot_set_farm,
            "range_farm": self._clawbot_set_range_farm,
            "task": self._clawbot_set_task,
            "trade_sweep": self._clawbot_set_sweep,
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
                 "task": "自动任务", "trade_sweep": "扫货", "dungeon": "副本"}
        flags = {"farm": self._farm_enabled, "range_farm": self._range_farm_enabled,
                 "task": self._task_enabled, "trade_sweep": self._sweep_enabled,
                 "dungeon": self._dungeon_active}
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
                f"扫货 {'开' if panel._sweep_enabled else '关'} | "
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
        """通用多实例统计：kind 取 sweep/dungeon/status，targets 为空表示所有号。"""
        kind = str(parsed.get("kind") or "status").strip().lower()
        if kind not in ("sweep", "dungeon", "status"):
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
                if kind == "sweep":
                    body = panel._clawbot_sweep_stats()
                elif kind == "dungeon":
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
        # 只报变动：新增在前、减少排最后；绑定的道具名称后面加“(绑)”，不分类。
        gains: dict[str, int] = {}
        losses: dict[str, int] = {}
        for key, suffix in (("unbound", ""), ("bound", "(绑)")):
            current_group = current.get(key) or {}
            baseline_group = baseline.get(key) or {}
            for name in set(current_group) | set(baseline_group):
                diff = int(current_group.get(name, 0)) - int(baseline_group.get(name, 0))
                if diff > 0:
                    gains[f"{name}{suffix}"] = diff
                elif diff < 0:
                    losses[f"{name}{suffix}"] = -diff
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
    def _manual_loot_delta(label: str, items: dict[str, int]) -> str:
        """新增/减少明细；每行只列前 25 种，避免微信消息太长。"""
        sign = "+" if label == "新增" else "-"
        rows = sorted(items.items(), key=lambda pair: (-pair[1], pair[0]))
        lines = [f"{name} {sign}{count}" for name, count in rows[:25]]
        if len(rows) > 25:
            lines.append(f"…共 {len(rows)} 种")
        return (f"{label} {len(rows)} 种、共 {sum(items.values())} 个：\n"
                + "\n".join(lines))

    def _clawbot_loot_snapshot(self) -> dict[str, int] | None:
        """读一次当前背包道具；失败返回 None，统计跳过但不影响开关本身。"""
        try:
            return dict(self.session.bag_item_counts())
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


    def _clawbot_dungeon_tickets(self, snapshot: dict[str, int]) -> dict[str, int]:
        """当前副本的门票名和背包里张数；识别不到门票就返回空，不硬算次数。"""
        try:
            from app.core.dungeon import ticket_items
            names = {name for name in ticket_items(self._dungeon_profile()).values()
                     if not name.startswith("道具 ")}
        except Exception:  # noqa: BLE001
            return {}
        return {name: int(snapshot.get(name, 0)) for name in names}

    def _clawbot_loot_block(self, task: str, record: dict,
                            current: dict[str, int]) -> str:
        """对比基线只列新增道具，例如「生铁 +713」。"""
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
            spent = (sum(int(count) for count in tickets.values())
                     - sum(int(current.get(name, 0)) for name in tickets))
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
        gains: dict[str, int] = {}
        for name, count in current.items():
            added = int(count) - int(baseline.get(name, 0))
            if added > 0:
                gains[str(name)] = added
        if not gains:
            return f"{prefix}：暂时没刷到新道具"
        rows = sorted(gains.items(), key=lambda pair: (-pair[1], pair[0]))
        lines = [f"{name} +{count}" for name, count in rows[:20]]
        if len(rows) > 20:
            lines.append(f"…共 {len(rows)} 种")
        return (f"{prefix} 新增 {len(rows)} 种、共 +{sum(gains.values())}：\n"
                + "\n".join(lines))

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
            f"扫货 {'开启' if self._sweep_enabled else '关闭'} | "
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
        self._range_farm_enabled = enabled
        self._range_farm_btn.config(text="关闭范围挂机" if enabled else "开启范围挂机")
        self._range_farm_status_var.set(
            f"{'运行中' if enabled else '未开启'} · 半径 {radius:g}m")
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

    def _clawbot_set_sweep(self, enabled: bool | None) -> str:
        if enabled is None:
            enabled = not self._sweep_enabled
        if enabled == self._sweep_enabled:
            return f"扫货已经是{'开启' if enabled else '关闭'}状态"
        if enabled:
            if self._sweep_config_window is not None and self._sweep_config_window.winfo_exists():
                return "请先在面板保存并关闭扫货配置"
            if not self._sweep_rules:
                return "请先在面板配置至少一条扫货规则"
            try:
                save_rules(TRADING_SWEEP_SETTINGS_PATH, self._sweep_rules)
                self.session.start_trading_sweep(
                    self._sweep_rules, interval=self._sweep_interval,
                    lane_gap=self._sweep_lane_gap, bid_lanes=self._bid_lanes,
                    profit_ratio=self._sweep_profit_ratio,
                    price_sync_minutes=self._sweep_price_sync_minutes,
                    progress_path=TRADING_SWEEP_SETTINGS_PATH)
            except Exception as exc:  # noqa: BLE001
                return f"开启扫货失败：{exc}"
            self._sweep_remaining_to_submit.clear()
            self._sweep_unknown_results.clear()
            self._set_sweep_state(True)
            return "扫货已开启"
        try:
            self.session.stop_trading_sweep()
        except Exception as exc:  # noqa: BLE001
            return f"关闭扫货失败：{exc}"
        self._sweep_stopping = True
        self._sweep_toggle_btn.config(text="正在关闭…", state="disabled")
        self._sweep_status_var.set("扫货正在停止")
        return "扫货正在停止"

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
                           auto_enter=self._dungeon_auto_enter.get(),
                           auto_exit=self._dungeon_auto_exit.get(),
                           radius=float(self._dungeon_radius.get()),
                           display_order=self._dungeon_display_order,
                           mapwide_gate=self._dungeon_mapwide_gate.get())
                self.session.start_dungeon(
                    profile["map_id"], list(self._dungeon_ids),
                    auto_enter=self._dungeon_auto_enter.get(),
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
        "trade_sweep": "_clawbot_set_sweep",
    }

    def _task_schedule_flag(self, task: str) -> bool:
        """当前任务是否在跑（副本进门中也算在跑，避免调度重复启动）。"""
        flags = {
            "dungeon": bool(getattr(self, "_dungeon_active", False)
                            or getattr(self, "_dungeon_pending", False)),
            "farm": bool(getattr(self, "_farm_enabled", False)),
            "range_farm": bool(getattr(self, "_range_farm_enabled", False)),
            "task": bool(getattr(self, "_task_enabled", False)),
            "trade_sweep": bool(getattr(self, "_sweep_enabled", False)),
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

    def _clawbot_push_sweep_summary(self) -> None:
        try:
            summary = self._clawbot_sweep_stats()
        except Exception:  # noqa: BLE001
            return
        if not summary:
            return
        role = ""
        try:
            role = self.session.snapshot().role_name or ""
        except Exception:  # noqa: BLE001
            pass
        def worker() -> None:
            try:
                from tools import clawbot
                binding = clawbot.load_binding()
                if binding.get("context_token"):
                    clawbot.send_text(clawbot.format_notice(
                        "扫货汇总", role=role, body=summary))
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=worker, daemon=True,
                         name=f"clawbot-sweep-{self.session.pid}").start()

    def _clawbot_sweep_stats(self) -> str:
        """返回“本次扫货汇总”（与交易行购买记录里的汇总页一致）。"""
        history = getattr(self.session, "trading_purchase_history", None)
        started = None
        totals: dict[tuple, tuple[int, int]] = {}
        if history is not None:
            try:
                _entries, started, totals = history.snapshot(0)
            except Exception:  # noqa: BLE001
                totals = {}
        if started is None:
            return "本次启动后还没有开启过扫货"
        quantity = sum(count for count, _orders in totals.values())
        orders = sum(order_count for _count, order_count in totals.values())
        lines = [f"自 {started:%m-%d %H:%M:%S} 开启 · 成交 {quantity} 件，共 {orders} 笔"]
        for (is_equip, _config_id, name), (count, order_count) in sorted(
                totals.items(), key=lambda pair: (-pair[1][0], pair[0][2])):
            lines.append(f"{'装备' if is_equip else '道具'} {name} · "
                         f"成交 {count} 件 / {order_count} 笔")
        if not totals:
            lines.append("暂无成交")
        return "\n".join(lines)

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
            self._clawbot_model_status_var.set("缺少 llama.cpp 运行时：请安装 win-avx2-x64 zip")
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
        self._clawbot_model_status_var.set("正在下载决策模型，请稍候…")

        def worker() -> None:
            try:
                llm_decision.download_model()
                llm_decision.warm_up()
            except Exception as exc:  # noqa: BLE001
                self.after(0, lambda error=exc: self._clawbot_model_status_var.set(
                    f"下载/启动失败：{error}"))
                return
            self.after(0, self._clawbot_refresh_model_status)
        threading.Thread(target=worker, daemon=True,
                         name=f"clawbot-model-{self.session.pid}").start()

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

    def _build_teleport_card(self, parent: tk.Misc) -> None:
        card = ttk.LabelFrame(parent, text="瞬移", style="Card.TLabelframe", padding=5)
        card.grid(row=0, column=0, rowspan=2, sticky="nsew", padx=(0, 6))
        card.columnconfigure(1, weight=1)
        card.columnconfigure(3, weight=1)
        card.columnconfigure(5, weight=1)

        ttk.Label(card, text="向前距离").grid(row=0, column=0, sticky="w", pady=(2, 6))
        self._forward_var = tk.StringVar(value="5")
        ttk.Entry(
            card, textvariable=self._forward_var, width=8, style="Uniform.TEntry"
        ).grid(row=0, column=1, sticky="w", pady=(2, 6), padx=(0, 8))
        self._forward_btn = ttk.Button(
            card, text="传送", style="Uniform.TButton", command=self._do_forward
        )
        self._forward_btn.grid(row=0, column=5, sticky="e", pady=(2, 6))

        ttk.Label(card, text="预设点位").grid(row=1, column=0, sticky="w", pady=4)
        self._preset_combo = ttk.Combobox(
            card,
            textvariable=self._preset_var,
            state="disabled",
            width=20,
            style="Uniform.TCombobox",
        )
        self._preset_combo.grid(row=1, column=1, columnspan=4, sticky="ew", pady=4, padx=(0, 8))
        self._preset_combo.bind("<<ComboboxSelected>>", self._on_preset_selected)
        self._preset_btn = ttk.Button(
            card,
            text="瞬移",
            style="Uniform.TButton",
            command=self._do_preset_teleport,
            state="disabled",
        )
        self._preset_btn.grid(row=1, column=5, sticky="e", pady=4)

        ttk.Label(card, text="X").grid(row=2, column=0, sticky="w")
        ttk.Entry(card, textvariable=self._x_var, width=8, style="Uniform.TEntry").grid(
            row=2, column=1, sticky="w", padx=(0, 4)
        )
        ttk.Label(card, text="Y").grid(row=2, column=2, sticky="w", padx=(4, 2))
        ttk.Entry(card, textvariable=self._y_var, width=8, style="Uniform.TEntry").grid(
            row=2, column=3, sticky="w", padx=(0, 4)
        )
        ttk.Label(card, text="Z").grid(row=2, column=4, sticky="w", padx=(4, 2))
        ttk.Entry(card, textvariable=self._z_var, width=8, style="Uniform.TEntry").grid(
            row=2, column=5, sticky="w"
        )

        self._coord_btn = ttk.Button(
            card,
            text="瞬移到坐标",
            style="Uniform.TButton",
            command=self._do_coordinates,
            state="disabled",
        )
        self._coord_btn.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(8, 4))
        self._restore_btn = ttk.Button(
            card,
            text="复原坐标",
            command=self._do_restore,
            state="disabled",
        )
        self._restore_btn.grid(row=3, column=3, columnspan=3, sticky="ew", pady=(8, 4), padx=(6, 0))
        sep = ttk.Separator(card, orient="horizontal")
        sep.grid(row=5, column=0, columnspan=6, sticky="ew", pady=(4, 3))
        ttk.Checkbutton(
            card,
            text="是否双击飞行",
            variable=self._bigmap_var,
            command=self._on_bigmap_toggle,
        ).grid(row=6, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(
            card,
            text="双击寻路",
            variable=self._walk_click_var,
            command=self._on_walk_click_toggle,
        ).grid(row=6, column=2, columnspan=2, sticky="w", padx=(8, 0))
        self._bigmap_refresh_btn = ttk.Button(
            card, text="重新识别地图", command=self._on_bigmap_refresh
        )
        self._bigmap_refresh_btn.grid(row=6, column=4, columnspan=2, sticky="e")
        _wrap_label(
            ttk.Label(
                card,
                textvariable=self._bigmap_status_var,
                style="Muted.TLabel",
            ),
            initial=300,
            maximum=560,
        ).grid(row=7, column=0, columnspan=4, sticky="ew", pady=(4, 0))
        ttk.Button(card, text="停止寻路", command=self._stop_walk).grid(
            row=7, column=4, columnspan=2, sticky="e", pady=(4, 0))

        ttk.Button(card, text="标注采集点", command=self._on_bigmap_annotations).grid(
            row=8, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Button(card, text="清除标注", command=lambda: self._on_bigmap_annotations(clear=True)).grid(
            row=8, column=4, columnspan=2, sticky="e", pady=(4, 0))
        ttk.Separator(card, orient="horizontal").grid(row=9, column=0, columnspan=6, sticky="ew", pady=(4, 3))
        ttk.Label(card, text="目标线路").grid(row=10, column=0, sticky="w")
        self._line_var = tk.StringVar(value="37")
        ttk.Entry(card, textvariable=self._line_var, width=8, style="Uniform.TEntry").grid(
            row=10, column=1, sticky="w", padx=(0, 8)
        )
        self._line_btn = ttk.Button(card, text="切换线路", command=self._do_switch_line, state="disabled")
        self._line_btn.grid(row=10, column=5, sticky="e")

    def _build_camera_card(self, parent: tk.Misc) -> None:
        card = ttk.LabelFrame(parent, text="视高", style="Card.TLabelframe", padding=8)
        card.grid(row=0, column=1, sticky="nsew", pady=(0, 6))
        card.columnconfigure(0, weight=1)

        _wrap_label(
            ttk.Label(card, textvariable=self._camera_target_var, style="Muted.TLabel"),
            initial=250,
            maximum=330,
        ).grid(row=0, column=0, columnspan=2, sticky="ew")

        self._camera_slider = ttk.Scale(
            card,
            from_=HEIGHT_MIN,
            to=HEIGHT_MAX,
            orient="horizontal",
            style="Slim.Horizontal.TScale",
            command=self._on_camera_slider,
        )
        self._camera_slider.set(HEIGHT_DEFAULT)
        self._camera_slider.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 4))
        self._camera_slider.bind("<ButtonPress-1>", self._start_camera_drag)
        self._camera_slider.bind("<ButtonRelease-1>", self._camera_commit)

        self._reset_camera_btn = ttk.Button(
            card,
            text="重置视高",
            style="Uniform.TButton",
            command=self._reset_camera_height,
            state="disabled",
        )
        self._reset_camera_btn.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(4, 4))
        _wrap_label(
            ttk.Label(
                card,
                text="滑块 10–100；拖动松手后自动写入并保持。",
                style="Muted.TLabel",
            ),
            initial=250,
            maximum=330,
        ).grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 0))

    def _build_speed_card(self, parent: tk.Misc) -> None:
        card = ttk.LabelFrame(parent, text="速度调节", style="Card.TLabelframe", padding=8)
        card.grid(row=1, column=1, sticky="nsew")
        card.columnconfigure(0, weight=1)
        card.columnconfigure(1, weight=1)

        self._speed_target_var = tk.StringVar(value="目标：未设置 / 原始：--")
        _wrap_label(
            ttk.Label(card, textvariable=self._speed_target_var, style="Muted.TLabel"),
            initial=220,
            maximum=330,
        ).grid(row=0, column=0, columnspan=2, sticky="ew")

        self._speed_slider = ttk.Scale(
            card,
            from_=SPEED_MIN,
            to=SPEED_MAX,
            orient="horizontal",
            style="Slim.Horizontal.TScale",
            command=self._on_speed_slider,
        )
        self._speed_slider.set(SPEED_DEFAULT)
        self._speed_slider.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 4))
        self._speed_slider.bind("<ButtonPress-1>", self._start_speed_drag)
        self._speed_slider.bind("<ButtonRelease-1>", self._speed_commit)

        self._speed_toggle_btn = ttk.Button(
            card,
            text="开启加速",
            style="Uniform.TButton",
            command=self._toggle_speed,
            state="disabled",
        )
        self._speed_toggle_btn.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        _wrap_label(
            ttk.Label(
                card, text="拖动选择速度；快捷键可在设置中修改。",
                style="Muted.TLabel",
            ),
            initial=220,
            maximum=330,
        ).grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 0))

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

    def _build_trading_card(self, parent: tk.Misc) -> None:
        """交易行：按名称/品质/页码查询，并读取客户端已解析的在售列表。"""
        query = ttk.LabelFrame(parent, text="交易行查询", style="Card.TLabelframe", padding=8)
        query.grid(row=0, column=0, sticky="ew")
        query.columnconfigure(3, weight=1)

        ttk.Label(query, text="类型").grid(row=0, column=0, sticky="w")
        kinds = ttk.Frame(query)
        kinds.grid(row=0, column=1, sticky="w", padx=(4, 12))
        ttk.Radiobutton(
            kinds, text="道具", value="道具", variable=self._trading_kind_var,
            command=self._trading_switch_kind
        ).pack(side="left")
        ttk.Radiobutton(
            kinds, text="装备", value="装备", variable=self._trading_kind_var,
            command=self._trading_switch_kind
        ).pack(side="left", padx=(8, 0))

        ttk.Label(query, text="名称").grid(row=0, column=2, sticky="w")
        keyword_entry = ttk.Entry(
            query, textvariable=self._trading_keyword_var, style="Uniform.TEntry", width=16
        )
        keyword_entry.grid(row=0, column=3, sticky="ew", padx=(4, 12))
        keyword_entry.bind("<Return>", lambda _event: self._do_trading_search())
        self._trading_attribute_frame = ttk.Frame(query)
        self._trading_attribute_frame.grid(row=0, column=4, sticky="w", padx=(0, 8))
        ttk.Label(self._trading_attribute_frame, text="词条").pack(side="left")
        attr_entry = ttk.Entry(self._trading_attribute_frame, textvariable=self._trading_attribute_var, width=12)
        attr_entry.pack(side="left", padx=(4, 0))
        attr_entry.bind("<Return>", lambda _event: self._do_trading_search())
        self._update_trading_kind()
        ttk.Label(query, text="页码").grid(row=0, column=5, sticky="w")
        ttk.Entry(
            query, textvariable=self._trading_page_var, width=5, style="Uniform.TEntry"
        ).grid(row=0, column=6, sticky="w", padx=(4, 8))
        self._trading_search_btn = ttk.Button(
            query, text="查询", style="Uniform.TButton", command=self._do_trading_search, width=6
        )
        self._trading_search_btn.grid(row=0, column=7, padx=(0, 6))
        self._trading_all_btn = ttk.Button(
            query, text="全部页", style="Uniform.TButton", command=self._do_trading_search_all, width=7
        )
        self._trading_all_btn.grid(row=0, column=8)

        filters = ttk.Frame(query)
        filters.grid(row=1, column=0, columnspan=9, sticky="ew", pady=(8, 0))
        quality_group = ttk.Frame(filters)
        ttk.Label(quality_group, text="品质").pack(side="left")
        ttk.Combobox(
            quality_group,
            textvariable=self._trading_quality_var,
            values=list(QUALITY_NAMES.values()),
            state="readonly",
            width=6,
        ).pack(side="left", padx=(4, 0))
        sort_group = ttk.Frame(filters)
        ttk.Label(sort_group, text="排序").pack(side="left")
        ttk.Combobox(
            sort_group,
            textvariable=self._trading_sort_var,
            values=list(SORT_TYPES.keys()),
            state="readonly",
            width=9,
        ).pack(side="left", padx=(4, 0))
        price_group = ttk.Frame(filters)
        ttk.Label(price_group, text="单价≤").pack(side="left")
        ttk.Entry(
            price_group, textvariable=self._trading_price_var, width=8
        ).pack(side="left", padx=(4, 0))
        average_group = ttk.Frame(filters)
        ttk.Checkbutton(
            average_group,
            text="只看≤均价",
            variable=self._trading_below_avg_var,
            command=self._apply_trading_filter,
        ).pack(side="left")

        category_group = ttk.Frame(filters)
        ttk.Label(category_group, text="分类/部位").pack(side="left")
        self._trading_categories = trading_categories()
        self._trading_category_box = ttk.Combobox(category_group, textvariable=self._trading_category_var, width=9,
                     values=("全部", *trading_category_names(False)), state="readonly")
        self._trading_category_box.pack(side="left", padx=(4, 0))
        subcategory_group = ttk.Frame(filters)
        ttk.Label(subcategory_group, text="职业/子类").pack(side="left")
        self._trading_subcategory_box = ttk.Combobox(subcategory_group, textvariable=self._trading_subcategory_var, width=9)
        self._trading_subcategory_box.pack(side="left", padx=(4, 0))
        self._trading_category_box.bind("<<ComboboxSelected>>", self._trading_category_changed)
        self._trading_grade_frame = ttk.Frame(filters)
        ttk.Label(self._trading_grade_frame, text="品级（逗号多选，如 4品,5品）").pack(side="left")
        ttk.Entry(self._trading_grade_frame, textvariable=self._trading_grades_var, width=16).pack(side="left", padx=4)
        self._trading_filter_groups = (quality_group, sort_group, price_group, average_group,
                                       category_group, subcategory_group, self._trading_grade_frame)
        self._trading_filters_frame = filters
        filters.grid_propagate(False)
        filters.bind("<Configure>", self._layout_trading_filters)
        self._update_trading_kind()

        tree_frame = ttk.Frame(parent)
        tree_frame.grid(row=2, column=0, sticky="nsew")
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        self._trading_tree = ttk.Treeview(
            tree_frame,
            columns=("name", "attributes", "price", "count", "avg", "remain", "quality"),
            show="headings",
            selectmode="browse",
            height=8,
        )
        for key, label, width, anchor in (
            ("name", "物品", 200, "w"),
            ("attributes", "附加词条", 145, "w"),
            ("price", "单价", 70, "e"),
            ("count", "数量", 60, "e"),
            ("avg", "均价", 80, "e"),
            ("remain", "剩余", 95, "center"),
            ("quality", "品质", 60, "center"),
        ):
            self._trading_tree.heading(key, text=label)
            self._trading_tree.column(key, width=width, anchor=anchor)
        self._trading_tree.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(tree_frame, orient="vertical", command=self._trading_tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self._trading_tree.configure(yscrollcommand=scrollbar.set)
        self._trading_menu = tk.Menu(self._trading_tree, tearoff=False)
        self._trading_menu.add_command(label="购买此商品…", command=self._do_trading_buy)
        self._trading_menu.add_command(label="快速购买", command=self._do_trading_quick_buy)
        self._trading_menu.add_command(label="添加道具到扫货…", command=self._add_trading_item_to_sweep)
        self._trading_menu.add_command(label="添加到低吸高抛…", command=self._add_trading_row_to_resell)
        self._trading_menu.add_command(label="设置整组关键词道具…", command=self._configure_keyword_item_group)
        self._trading_tree.bind("<Button-3>", self._trading_context_menu)

        footer = ttk.Frame(parent)
        footer.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        ttk.Button(footer, text="设置整组关键词道具…", command=self._configure_keyword_item_group).pack(side="right")
        ttk.Label(footer, textvariable=self._trading_status_var, style="Muted.TLabel").pack(side="left")

    def _build_trading_tasks(self, parent: tk.Misc) -> None:
        """两个交易行后台任务共享监听和查询客户端，但各自独立启停。"""
        parent.columnconfigure(0, weight=1)
        ttk.Label(
            parent,
            text="两个任务可以同时运行；关闭其中一个不会中断另一个，手动交易行查询仍可使用。",
            style="Muted.TLabel",
        ).grid(row=0, column=0, sticky="w", pady=(0, 6))

        sweep_card = ttk.LabelFrame(parent, text="商品扫货", style="Card.TLabelframe", padding=8)
        sweep_card.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        sweep_card.columnconfigure(4, weight=1)
        self._sweep_toggle_btn = ttk.Button(sweep_card, text="开启扫货", style="Uniform.TButton",
                                            command=self._toggle_trading_sweep)
        self._sweep_toggle_btn.grid(row=0, column=0)
        self._sweep_config_btn = ttk.Button(sweep_card, text="扫货配置…", style="Uniform.TButton",
                                            command=self._manage_trading_sweep_rules)
        self._sweep_config_btn.grid(row=0, column=1, padx=(10, 0))
        self._sweep_status_var = tk.StringVar(value=f"扫货配置：{len(self._sweep_rules)} 条")
        sweep_status = ttk.Label(sweep_card, textvariable=self._sweep_status_var, style="Muted.TLabel")
        sweep_status.grid(row=0, column=2, padx=(10, 0))
        self._sweep_diagnostic_menu = tk.Menu(sweep_status, tearoff=False)
        self._sweep_diagnostic_menu.add_command(
            label="只读对照：桥工作线程", command=lambda: self._start_trading_serial_diagnostic("worker"))
        self._sweep_diagnostic_menu.add_command(
            label="只读对照：游戏主线程", command=lambda: self._start_trading_serial_diagnostic("main"))
        sweep_status.bind("<Button-3>", lambda event: self._sweep_diagnostic_menu.tk_popup(event.x_root, event.y_root))
        # Keep the task cards visually aligned.  These bars stay visible
        # even while stopped so each task always exposes its latest progress.
        ttk.Style(self).configure("Task.Horizontal.TProgressbar", thickness=20)
        self._sweep_progress = ttk.Progressbar(
            sweep_card, mode="determinate", maximum=100, length=165,
            style="Task.Horizontal.TProgressbar")
        self._sweep_progress.grid(row=0, column=3, sticky="w", padx=(10, 0))
        self._sweep_latest_text = "查看购买记录"
        self._sweep_latest_var = tk.StringVar(value=self._sweep_latest_text)
        style = ttk.Style(self)
        self._sweep_latest_font = tkfont.Font(
            root=self, font=style.lookup("Muted.TLabel", "font") or "TkDefaultFont")
        self._sweep_latest_font.configure(underline=True)
        self._sweep_latest_label = ttk.Label(
            sweep_card, textvariable=self._sweep_latest_var, font=self._sweep_latest_font,
            foreground="#1d5b9a", width=1, anchor="w", cursor="hand2", takefocus=True)
        self._sweep_latest_label.grid(row=0, column=4, sticky="ew", padx=(10, 0))
        self._sweep_latest_label.bind("<Configure>", self._resize_sweep_latest)
        for event in ("<Button-1>", "<Return>", "<space>"):
            self._sweep_latest_label.bind(event, self._show_trading_purchase_history)
        self._sweep_summary_var = tk.StringVar(value=self._sweep_summary_text())
        ttk.Label(sweep_card, textvariable=self._sweep_summary_var,
                  style="Muted.TLabel").grid(
            row=1, column=0, columnspan=5, sticky="w", pady=(6, 0))

        resell_card = ttk.LabelFrame(parent, text="低吸高抛", style="Card.TLabelframe", padding=8)
        resell_card.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        resell_card.columnconfigure(4, weight=1)
        self._resell_toggle_btn = ttk.Button(resell_card, text="开启低吸高抛", style="Uniform.TButton",
                                             command=self._toggle_trading_resell)
        self._resell_toggle_btn.grid(row=0, column=0)
        self._resell_config_btn = ttk.Button(resell_card, text="转卖配置…", style="Uniform.TButton",
                                             command=self._manage_trading_resell_rules)
        self._resell_config_btn.grid(row=0, column=1, padx=(10, 0))
        self._resell_status_var = tk.StringVar(value=f"转卖配置：{len(self._resell_rules)} 条")
        ttk.Label(resell_card, textvariable=self._resell_status_var, style="Muted.TLabel").grid(
            row=0, column=2, sticky="w", padx=(10, 0))
        self._resell_progress = ttk.Progressbar(
            resell_card, mode="determinate", maximum=100, length=165,
            style="Task.Horizontal.TProgressbar")
        self._resell_progress.grid(row=0, column=3, sticky="w", padx=(10, 0))
        self._resell_history_font = tkfont.Font(
            root=self, font=style.lookup("Muted.TLabel", "font") or "TkDefaultFont")
        self._resell_history_font.configure(underline=True)
        self._resell_history_label = ttk.Label(
            resell_card, text="查看售出记录", font=self._resell_history_font,
            foreground="#1d5b9a", cursor="hand2", takefocus=True)
        self._resell_history_label.grid(row=0, column=4, sticky="w", padx=(10, 0))
        for event in ("<Button-1>", "<Return>", "<space>"):
            self._resell_history_label.bind(event, self._show_trading_resell_history)
        self._resell_summary_var = tk.StringVar(value=self._resell_summary_text())
        ttk.Label(resell_card, textvariable=self._resell_summary_var, style="Muted.TLabel").grid(
            row=1, column=0, columnspan=5, sticky="w", pady=(6, 0))

        common_card = ttk.LabelFrame(parent, text="常用操作", style="Card.TLabelframe", padding=8)
        common_card.grid(row=3, column=0, sticky="ew")
        self._common_takeout_btn = ttk.Button(
            common_card, text="批量提取", style="Uniform.TButton", state="disabled",
            command=self._takeout_all_once)
        self._common_takeout_btn.grid(row=0, column=0)
        self._common_delist_btn = ttk.Button(
            common_card, text="全部下架", style="Uniform.TButton", command=self._delist_all_once)
        self._common_delist_btn.grid(row=0, column=1, padx=(10, 0))
        ttk.Label(common_card, text="全部下架只回收挂单，不会自动重新上架",
                  style="Muted.TLabel").grid(row=1, column=0, columnspan=2, pady=(4, 0), sticky="w")
        self._common_takeout_status_var = tk.StringVar(value="")
        ttk.Label(common_card, textvariable=self._common_takeout_status_var,
                  style="Muted.TLabel", wraplength=500).grid(
            row=2, column=0, columnspan=2, pady=(4, 0), sticky="w")

        self._set_task_progress(self._sweep_progress, self._sweep_rules)
        self._set_task_progress(self._resell_progress, self._resell_rules)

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

        ttk.Checkbutton(right, text="打坐回血", variable=self._farm_meditate_var,
                        command=self._toggle_farm_meditation).grid(row=0, column=0, columnspan=2, sticky="w", pady=2)
        threshold_row = ttk.Frame(right)
        threshold_row.grid(row=1, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Label(threshold_row, text="打完怪后血量低于").pack(side="left")
        threshold_entry = ttk.Entry(threshold_row, textvariable=self._farm_meditation_threshold_var,
                                    width=5, style="Uniform.TEntry")
        threshold_entry.pack(side="left", padx=(6, 2))
        ttk.Label(threshold_row, text="% 时打坐").pack(side="left")
        threshold_entry.bind("<FocusOut>", lambda _event: self._apply_farm_meditation_threshold())
        threshold_entry.bind("<Return>", lambda _event: self._apply_farm_meditation_threshold())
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
            text="开启范围挂机",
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

    def _apply_guaji_place(self) -> None:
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

    def _toggle_farm(self) -> None:
        enabled = not self._farm_enabled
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
                enabled,
                name_filter=str(self._farm_name_var.get() or ""),
                elite_mode=elite_mode,
                hate_radius=hate_radius,
            )
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("挂机", str(exc))
            return
        self._farm_enabled = enabled
        self._farm_toggle_btn.config(text="关闭挂机" if enabled else "开启挂机")
        name = str(self._farm_name_var.get() or "").strip() or "全部"
        elite_note = FARM_ELITE_LABELS.get(elite_mode, "不处理")
        status = f"{'运行中' if enabled else '未开启'} · 目标={name}"
        if enabled and elite_mode != "ignore":
            status += f" · 精英={elite_note}"
        self._farm_status_var.set(status)
        self._save_farm_current()
        if not enabled:
            # 面板手动停止微信开启的挂机时，也把这轮统计推过去。
            self._clawbot_push_loot(self._clawbot_loot_finish("farm"))
        if enabled and self._guaji_place_var.get():
            # 面板重启后复选框保留上次状态，开启挂机时同步给会话。
            self._apply_guaji_place()
        self._op_log(
            "挂机",
            f"{'开启' if enabled else '关闭'} 普通挂机 名称={name} 精英={elite_note} 仇恨={hate_radius:g}m",
        )

    def _toggle_range_farm(self) -> None:
        enabled = not self._range_farm_enabled
        try:
            radius = float(str(self._range_farm_var.get() or "25").strip())
        except ValueError:
            messagebox.showerror("范围挂机", "范围必须是数字")
            return
        if not 5.0 <= radius <= 100.0:
            messagebox.showerror("范围挂机", "范围必须在 5 到 100 米之间")
            return
        try:
            hate_radius = float(str(self._farm_hate_var.get() or "20").strip())
        except ValueError:
            messagebox.showerror("范围挂机", "仇恨范围必须是数字")
            return
        if not 5 <= hate_radius <= 60:
            messagebox.showerror("范围挂机", "仇恨范围必须在 5 到 60 米之间")
            return
        elite_mode = FARM_ELITE_CHOICES.get(self._farm_elite_var.get(), "ignore")
        try:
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
            messagebox.showerror("范围挂机", str(exc))
            return
        self._range_farm_enabled = enabled
        self._range_farm_btn.config(
            text="关闭范围挂机" if enabled else "开启范围挂机"
        )
        self._range_farm_status_var.set(
            f"{'运行中' if enabled else '未开启'} · 半径 {radius:g}m"
        )
        self._range_farm_var.set(f"{radius:g}")
        self._save_farm_current()
        if not enabled:
            self._clawbot_push_loot(self._clawbot_loot_finish("range_farm"))
        if enabled and self._guaji_place_var.get():
            self._apply_guaji_place()
        self._op_log(
            "范围挂机",
            f"{'开启' if enabled else '关闭'} 半径={radius:g}m",
        )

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

    def auto_start_sweep(self) -> None:
        """账号登录后先同步扫货采购价并保存，再自动开启扫货；失败只记录，不弹窗。"""
        if self._sweep_auto_pending or self._sweep_enabled:
            return
        if not self._sweep_rules:
            self._op_log("扫货", "登录后自动开启：没有扫货规则")
            disk_log("扫货", f"PID {self.session.pid} 登录后自动开启未执行：没有扫货规则")
            return
        if self._sweep_config_window is not None and self._sweep_config_window.winfo_exists():
            self._op_log("扫货", "登录后自动开启：扫货配置窗口未关闭，跳过")
            disk_log("扫货", f"PID {self.session.pid} 登录后自动开启已跳过：扫货配置窗口未关闭")
            return
        self._sweep_auto_pending = True
        try:
            self.after(300, self._run_auto_start_sweep)
        except tk.TclError:
            self._sweep_auto_pending = False

    def _run_auto_start_sweep(self) -> None:
        try:
            exists = bool(self.winfo_exists())
        except tk.TclError:
            exists = False
        if not exists or self._sweep_enabled:
            self._sweep_auto_pending = False
            return
        if self._sweep_config_window is not None and self._sweep_config_window.winfo_exists():
            self._sweep_auto_pending = False
            self._op_log("扫货", "登录后自动开启：扫货配置窗口未关闭，跳过")
            disk_log("扫货", f"PID {self.session.pid} 登录后自动开启已跳过：扫货配置窗口未关闭")
            return
        snapshot = [dict(rule) for rule in self._sweep_rules]
        threading.Thread(
            target=self._sync_sweep_prices_for_auto_start,
            args=(snapshot, self._sweep_profit_ratio),
            name=f"xyjz-sweep-autostart-{self.session.pid}",
            daemon=True,
        ).start()

    def _sync_sweep_prices_for_auto_start(
        self, rules: list[dict[str, Any]], default_profit_ratio: Any
    ) -> None:
        from app.core.session import _trading_duplicate_key
        from tools.trading_sweep import item_sync_price

        synced = [dict(rule) for rule in rules]
        results: list[str] = []
        client = None
        stop_remaining = False
        for rule in synced:
            name = rule.get('keyword') or '未选商品'
            if rule.get('kind') != '道具' or rule.get('price_mode') == 'fixed':
                continue
            try:
                if stop_remaining:
                    raise RuntimeError('前一条遇到游戏内部 Key: 0，已跳过')
                if not rule.get('config_id') or rule.get('money_type') is None:
                    raise ValueError('未选定商品或缺少货币类型')
                if client is None:
                    client = self.session._trading_client_or_create()
                listing = self.session.lookup_sweep_item_aggregate(
                    client, rule, source='登录后同步采购价', log_record=False)
                old_price = rule['price_limit']
                new_price, detail = item_sync_price(
                    rule, listing, default_profit_ratio=default_profit_ratio)
                if new_price != old_price:
                    rule['price_limit'] = new_price
                    self.session._sweep_log(
                        f"登录后同步采购价：{name} {detail}；"
                        f"{self.session._sweep_trade_record(listing)}")
                    results.append(f"{name}：{detail}")
            except Exception as exc:  # noqa: BLE001
                self.session._sweep_log(f"登录后同步采购价：{name} 未同步（{exc}），保留原价")
                if _trading_duplicate_key(exc) == 0:
                    stop_remaining = True
        try:
            self.after(0, self._finish_auto_start_sweep, synced, results)
        except tk.TclError:
            pass

    def _finish_auto_start_sweep(
        self, synced: list[dict[str, Any]], results: list[str]
    ) -> None:
        self._sweep_auto_pending = False
        try:
            exists = bool(self.winfo_exists())
        except tk.TclError:
            exists = False
        if not exists or self._sweep_enabled:
            return
        if self._sweep_config_window is not None and self._sweep_config_window.winfo_exists():
            self._op_log("扫货", "登录后自动开启：扫货配置窗口未关闭，跳过")
            disk_log("扫货", f"PID {self.session.pid} 登录后自动开启已跳过：扫货配置窗口未关闭")
            return
        if [rule.get('rule_id') for rule in self._sweep_rules] != [
            rule.get('rule_id') for rule in synced
        ]:
            self._op_log("扫货", "登录后自动开启：扫货规则已被修改，放弃本次自动启动")
            disk_log("扫货", f"PID {self.session.pid} 登录后自动开启已放弃：扫货规则已修改")
            return
        by_id = {rule['rule_id']: rule for rule in synced}
        for rule in self._sweep_rules:
            updated = by_id.get(rule.get('rule_id'))
            if updated is not None:
                rule['price_limit'] = updated['price_limit']
        try:
            save_rules(TRADING_SWEEP_SETTINGS_PATH, self._sweep_rules)
        except (OSError, ValueError) as exc:
            self._op_log("扫货", f"登录后自动开启失败：保存扫货配置失败（{exc}）")
            disk_log("扫货", f"PID {self.session.pid} 登录后自动同步采购价保存失败：{exc}", level=logging.ERROR)
            return
        if results:
            self._op_log("扫货", f"登录后同步采购价：{len(results)} 条价格已更新并保存")
        status = self._clawbot_set_sweep(True)
        self._op_log("扫货", f"登录后自动开启：{status}")
        if status != "扫货已开启":
            disk_log("扫货", f"PID {self.session.pid} 登录后自动开启未成功：{status}", level=logging.WARNING)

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
        sweep_card = ttk.Frame(self._log_tabs, padding=6)
        task_card = ttk.Frame(self._log_tabs, padding=6)
        self._log_tabs.add(regular_card, text="操作日志")
        self._log_tabs.add(sweep_card, text="扫货日志")
        self._log_tabs.add(task_card, text="任务日志")
        task_card.columnconfigure(0, weight=1)
        task_card.rowconfigure(0, weight=1)
        self._task_log_list = tk.Listbox(task_card, height=5, activestyle="none",
                                         font=("Microsoft YaHei UI", 9))
        self._task_log_list.grid(row=0, column=0, sticky="nsew")
        task_scroll = ttk.Scrollbar(task_card, orient="vertical", command=self._task_log_list.yview)
        task_scroll.grid(row=0, column=1, sticky="ns")
        self._task_log_list.configure(yscrollcommand=task_scroll.set)
        sweep_card.columnconfigure(0, weight=1)
        sweep_card.rowconfigure(0, weight=1)
        self._sweep_log_list = tk.Listbox(sweep_card, height=5, activestyle="none",
                                          font=("Microsoft YaHei UI", 9))
        self._sweep_log_list.grid(row=0, column=0, sticky="nsew")
        sweep_scroll = ttk.Scrollbar(sweep_card, orient="vertical", command=self._sweep_log_list.yview)
        sweep_scroll.grid(row=0, column=1, sticky="ns")
        self._sweep_log_list.configure(yscrollcommand=sweep_scroll.set)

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

    def _manage_trading_sweep_rules(self, initial_item: dict[str, Any] | None = None) -> None:
        if self._sweep_config_window is not None and self._sweep_config_window.winfo_exists():
            self._sweep_config_window.lift()
            return
        window = tk.Toplevel(self)
        self._sweep_config_window = window
        window.title("扫货配置")
        window.transient(self)
        window.resizable(True, False)
        window.withdraw()
        window.minsize(540, 370)
        window.columnconfigure(0, weight=1)
        ttk.Label(window, text=("同组规则从上到下查询，靠前的先查。停止扫货后可调整顺序。\n"
                                "出价每轮间隔为设置值的一半（最低 0.5 秒）；固定价格不参与同步。-1 表示不限数量。"),
                  style="Muted.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", padx=10, pady=(10, 6))
        rows = tk.Listbox(window, height=10, activestyle="none", exportselection=False,
                          selectmode="extended", font=("Microsoft YaHei UI", 9))
        rows.grid(row=1, column=0, sticky="nsew", padx=(10, 0), pady=4)
        window.rowconfigure(1, weight=1)
        scrollbar = ttk.Scrollbar(window, orient="vertical", command=rows.yview)
        scrollbar.grid(row=1, column=1, sticky="ns", padx=(0, 10), pady=4)
        rows.configure(yscrollcommand=scrollbar.set)

        interval_row = ttk.Frame(window)
        interval_row.grid(row=2, column=0, columnspan=2, sticky="w", padx=10, pady=(6, 0))
        interval_var = tk.StringVar(value=self._sweep_interval)
        lane_gap_var = tk.StringVar(value=self._sweep_lane_gap)
        profit_ratio_var = tk.StringVar(value=self._sweep_profit_ratio)
        price_sync_minutes_var = tk.StringVar(value=self._sweep_price_sync_minutes)
        bid_lanes_var = tk.StringVar(value=str(self._bid_lanes))
        timing_state = "disabled" if self._sweep_enabled else "normal"
        for row, (label, value, hint) in enumerate((
            ("轮询间隔（秒）：", interval_var, "例如 0.5 或 0.5-1（随机）"),
            ("组内串行间隔（秒）：", lane_gap_var, "同组两笔查询之间的等待，两组仍可同时查"),
            ("统一利润比（%）：", profit_ratio_var, "默认 80%，先按当前最低挂单价的 20% 算，再用挂卖指导价托底。单品优先"),
            ("价格同步间隔（分钟）：", price_sync_minutes_var, "默认 1 分钟，支持小数；价格有变化才写日志"),
            ("出价路数：", bid_lanes_var, "0、1 或无效输入按原顺序排队；2–100 路可同时等回执，同商品排队"),
        )):
            ttk.Label(interval_row, text=label).grid(row=row, column=0, sticky="w", pady=2)
            ttk.Entry(interval_row, textvariable=value, width=10, state=timing_state).grid(
                row=row, column=1, sticky="w", pady=2)
            ttk.Label(interval_row, text=hint, style="Muted.TLabel").grid(row=row, column=2, sticky="w", padx=8)

        def display(index: int, rule: dict[str, Any]) -> str:
            name = rule["keyword"] or rule["attribute"]
            if rule["attribute"] and rule["keyword"]:
                name += f" / {rule['attribute']}"
            labels = "/".join(value for value in rule["labels"][:2] if value != "全部")
            grades = ",".join(rule["grades"])
            min_grade = f"{rule['min_grade']}品及以上" if rule.get('min_grade') else ""
            min_quality = f"{QUALITY_NAMES[rule['min_quality']]}及以上" if rule.get('min_quality') else ""
            professions = ""
            if rule['kind'] == '装备':
                only = ",".join(rule.get('buy_professions', ()))
                excluded = ",".join(rule.get('exclude_professions', ()))
                professions = "、".join(value for value in (f"只买{only}" if only else "", f"排除{excluded}" if excluded else "") if value)
            condition = "、".join(value for value in (labels, grades, min_grade, min_quality, professions) if value)
            target = "不限" if rule["target_count"] == -1 else str(rule["target_count"])
            item_status = (f" · 商品编号 {rule['config_id']}" if rule.get("config_id") else " · 未选商品") if rule["kind"] == "道具" else ""
            remaining = self._sweep_remaining_to_submit.get(index, rule.get("remaining_count", rule["target_count"]))
            if index in self._sweep_unknown_results:
                progress = f"剩余待确认（上次确认剩余 {'不限' if remaining == -1 else remaining}）"
            elif remaining == -1:
                progress = "剩余不限"
            else:
                progress = f"剩余 {remaining}"
            minimum = (f" · 每次 {rule.get('bid_count', 1)}" if rule.get("mode") == "出价" else f" · 起购门槛 {rule.get('min_available', 1)}") if rule['kind'] == '道具' else ""
            if rule.get('mode') == KEYWORD_ITEM_MODE:
                return (f"{index + 1}. {KEYWORD_ITEM_MODE} · {name} · 搜索 {rule['search_keyword']} · "
                        f"最低价<{rule['price_limit']} · 每次 1 件 · 目标 {target} · {progress}")
            price_text = f"单价≤{rule['price_limit']}"
            if rule['kind'] == '道具':
                if rule.get('price_mode') == 'fixed':
                    price_text += ' · 固定价格（手填）'
                else:
                    ratio = rule.get('profit_ratio')
                    price_text += f" · 利润比 {ratio:g}%（单品）" if ratio is not None else ' · 利润比跟随统一'
            return f"{index + 1}. {rule['kind']} · {rule.get('mode', '扫货')} · {name}{item_status} · {condition or '全部'} · {price_text}{minimum} · 目标 {target} · {progress}"

        def update_order_buttons(_event=None) -> None:
            selected = rows.curselection()
            can_move = bool(selected) and not self._sweep_enabled and not syncing[0]
            up_button.configure(state="normal" if can_move and selected[0] > 0 else "disabled")
            down_button.configure(state="normal" if can_move and selected[0] < rows.size() - 1 else "disabled")

        def refresh(selection: int | None = None) -> None:
            selected = rows.curselection()
            if selection is None and selected:
                selection = selected[0]
            rows.delete(0, tk.END)
            for index, rule in enumerate(self._sweep_rules):
                rows.insert(tk.END, display(index, rule))
            if selection is not None and selection < rows.size():
                rows.selection_set(selection)
                rows.activate(selection)
                rows.see(selection)
            update_order_buttons()

        def edit_rule(existing: dict[str, Any] | None = None) -> dict[str, Any] | None:
            editor = tk.Toplevel(window)
            editor.title("编辑扫货规则" if existing else "新增扫货规则")
            editor.transient(window)
            editor.resizable(False, False)
            editor.withdraw()
            values = existing or {"kind": "道具", "keyword": "", "attribute": "", "labels": ("全部", "全部", "全部"),
                                  "grades": (), "quality": 0, "price_limit": 1, "target_count": 1}
            vars_ = {key: tk.StringVar(value=value) for key, value in {
                "kind": KEYWORD_ITEM_MODE if values.get("mode") == KEYWORD_ITEM_MODE else values["kind"],
                "mode": values.get("mode", "扫货") if values.get("mode") != KEYWORD_ITEM_MODE else "扫货",
                "bid_count": str(values.get("bid_count", 1)), "keyword": values["keyword"], "attribute": values["attribute"],
                "search_keyword": values.get("search_keyword") or self._trading_result_keyword,
                "category": values["labels"][0], "subcategory": values["labels"][1],
                "grades": ",".join(values["grades"]), "quality": QUALITY_NAMES.get(values["quality"], "全部"),
                "min_grade": str(values.get("min_grade", 0) or "不限"),
                "min_quality": QUALITY_NAMES.get(values.get("min_quality", 0), "全部"),
                "buy_professions": ",".join(values.get("buy_professions", ())),
                "exclude_professions": ",".join(values.get("exclude_professions", ())),
                "price": str(values["price_limit"]), "target": str(values["target_count"]),
                "price_mode": '固定价格（手填）' if values.get('price_mode') == 'fixed' else '利润比同步',
                "profit_ratio": f"{values['profit_ratio']:g}" if values.get('profit_ratio') is not None else '跟随统一',
                "min_available": str(values.get("min_available", 1)),
                "remaining": str(values.get("remaining_count", values["target_count"])),
            }.items()}
            categories = self._trading_categories
            fields = [("类型", "kind"), ("采购模式", "mode"), ("每次出价数量", "bid_count"), ("装备名称（模糊匹配）", "keyword"), ("装备词条", "attribute"),
                      ("选定道具（先在交易行查询）", "product"), ("汇总页搜索关键词", "search_keyword"),
                      ("分类/部位", "category"), ("职业/子类", "subcategory"),
                      ("装备品级（逗号多选）", "grades"), ("最低品级（含）", "min_grade"),
                      ("品质（精确）", "quality"), ("最低品质（含）", "min_quality"),
                      ("只买职业（逗号多选）", "buy_professions"), ("排除职业（逗号多选）", "exclude_professions"),
                      ("价格模式", "price_mode"), ("单价上限", "price"), ("利润比（%）", "profit_ratio"), ("采购数量（-1 不限）", "target"),
                      ("最少可买数量（合计）", "min_available"), ("剩余采购数量（-1 不限）", "remaining")]
            subcategory_box = None
            category_box = None
            products: dict[str, tuple[int, str, int | None]] = {}
            if not getattr(self, "_trading_result_is_equip", False):
                for item in self._trading_rows:
                    config_id = int(item.get("config_id") or 0)
                    name = str(item.get("name") or "").strip()
                    if config_id > 0 and name and item.get("name_resolved", True):
                        price_type = item.get("price_type")
                        products[f"{name}（编号 {config_id}）"] = (config_id, name, int(price_type) if price_type is not None else None)
            saved_id = int(values.get("config_id") or 0)
            if saved_id and values["keyword"]:
                key = f"{values['keyword']}（编号 {saved_id}）"
                products.setdefault(key, (saved_id, values["keyword"], values.get("money_type")))
            vars_["product"] = tk.StringVar(value=(f"{values['keyword']}（编号 {saved_id}）" if saved_id else ""))
            field_widgets: dict[str, tuple[ttk.Label, ttk.Widget]] = {}
            for row_index, (label, key) in enumerate(fields):
                label_widget = ttk.Label(editor, text=label)
                label_widget.grid(row=row_index, column=0, sticky="w", padx=10, pady=4)
                if key == "kind":
                    widget = ttk.Combobox(editor, textvariable=vars_[key], values=("道具", "装备", KEYWORD_ITEM_MODE),
                                          state="readonly", width=28)
                elif key == "mode":
                    widget = ttk.Combobox(editor, textvariable=vars_[key], values=("扫货", "出价"), state="readonly", width=28)
                elif key == "product":
                    widget = ttk.Combobox(editor, textvariable=vars_[key], values=tuple(products), state="readonly", width=28)
                    widget.bind("<<ComboboxSelected>>", lambda _event: vars_["keyword"].set(products[vars_["product"].get()][1]))
                elif key in ("quality", "min_quality"):
                    widget = ttk.Combobox(editor, textvariable=vars_[key], values=list(QUALITY_NAMES.values()), state="readonly", width=28)
                elif key == "min_grade":
                    widget = ttk.Combobox(editor, textvariable=vars_[key], values=("不限", *map(str, range(1, 10))), state="readonly", width=28)
                elif key == 'profit_ratio':
                    widget = ttk.Combobox(editor, textvariable=vars_[key],
                                          values=('跟随统一', '100', '75', '50', '25'), width=28)
                elif key == 'price_mode':
                    widget = ttk.Combobox(editor, textvariable=vars_[key],
                                          values=('利润比同步', '固定价格（手填）'), state='readonly', width=28)
                elif key == "category":
                    widget = ttk.Combobox(editor, textvariable=vars_[key],
                                          values=("全部", *trading_category_names(vars_["kind"].get() == "装备")),
                                          state="readonly", width=28)
                    category_box = widget
                elif key == "subcategory":
                    current = categories.get(vars_["category"].get(), ())
                    widget = ttk.Combobox(editor, textvariable=vars_[key], values=("全部", *current), width=28)
                    subcategory_box = widget
                else:
                    widget = ttk.Entry(editor, textvariable=vars_[key], width=31)
                widget.grid(row=row_index, column=1, sticky="ew", padx=10, pady=4)
                field_widgets[key] = (label_widget, widget)
            profit_hint = ttk.Label(editor, text=('默认跟随统一设置；填写百分数可单独设置，选“跟随统一”可恢复。\n'
                                                  '当前最低挂单价 ×（100% − 利润比），向下取整，再用游戏挂卖指导价托底。\n'
                                                  '挂卖指导价由交易行均价 × 物品 PriceFloor 比例向下取整得出。\n'
                                                  '利润比 100% 时直接用游戏挂卖指导价。'),
                                    style='Muted.TLabel', wraplength=390)
            profit_hint.grid(row=len(fields), column=0, columnspan=2, sticky='w', padx=10, pady=4)
            fixed_hint = ttk.Label(editor, text='固定价格只使用上方手填的单价上限；手动和自动价格同步都跳过本条规则。',
                                   style='Muted.TLabel', wraplength=390)
            fixed_hint.grid(row=len(fields), column=0, columnspan=2, sticky='w', padx=10, pady=4)
            keyword_hint = ttk.Label(editor, text='汇总页最低价不高于预设值时下单 1 件。可从交易行查询结果一次设置整组价格。',
                                     style='Muted.TLabel', wraplength=390)
            keyword_hint.grid(row=len(fields), column=0, columnspan=2, sticky='w', padx=10, pady=4)
            def category_changed(_event: Any = None) -> None:
                options = categories.get(vars_["category"].get(), ())
                subcategory_box.configure(values=("全部", *options))
                if vars_["subcategory"].get() not in options and vars_["subcategory"].get() != "全部":
                    vars_["subcategory"].set("全部")
            editor.grid_columnconfigure(1, weight=1)
            subcategory_box.bind("<<ComboboxSelected>>", category_changed)
            vars_["category"].trace_add("write", lambda *_args: category_changed())
            def update_kind_fields(*_args: Any) -> None:
                equipment = vars_["kind"].get() == "装备"
                keyword_item = vars_["kind"].get() == KEYWORD_ITEM_MODE
                field_widgets["price"][0].configure(text="预设单价（低于才买）" if keyword_item else "单价上限")
                for widget in (*field_widgets["search_keyword"], keyword_hint):
                    if keyword_item:
                        widget.grid()
                    else:
                        widget.grid_remove()
                choices = ("全部", *trading_category_names(equipment))
                category_box.configure(values=choices)
                if _args and vars_["category"].get() not in choices:
                    vars_["category"].set("全部")
                for key in ("keyword", "attribute", "grades", "min_grade", "category", "subcategory", "quality", "min_quality", "buy_professions", "exclude_professions"):
                    for widget in field_widgets[key]:
                        if equipment:
                            widget.grid()
                        else:
                            widget.grid_remove()
                for widget in field_widgets["product"]:
                    if equipment:
                        widget.grid_remove()
                    else:
                        widget.grid()
                fixed_price = vars_['price_mode'].get() == '固定价格（手填）'
                for widget in field_widgets['price_mode']:
                    if equipment or keyword_item:
                        widget.grid_remove()
                    else:
                        widget.grid()
                for widget in (*field_widgets['profit_ratio'], profit_hint):
                    if equipment or keyword_item or fixed_price:
                        widget.grid_remove()
                    else:
                        widget.grid()
                if not equipment and not keyword_item and fixed_price:
                    fixed_hint.grid()
                else:
                    fixed_hint.grid_remove()
                for widget in field_widgets["mode"]:
                    if equipment or keyword_item:
                        widget.grid_remove()
                    else:
                        widget.grid()
                for widget in field_widgets["bid_count"]:
                    if equipment or keyword_item or vars_["mode"].get() != "出价":
                        widget.grid_remove()
                    else:
                        widget.grid()
                for widget in field_widgets["min_available"]:
                    if equipment or keyword_item or vars_["mode"].get() == "出价":
                        widget.grid_remove()
                    else:
                        widget.grid()
                if _args:
                    _center_dialog(editor, self)
            vars_["kind"].trace_add("write", update_kind_fields)
            vars_["mode"].trace_add("write", update_kind_fields)
            vars_["price_mode"].trace_add("write", update_kind_fields)
            update_kind_fields()
            outcome: list[dict[str, Any] | None] = [None]
            def accept() -> None:
                try:
                    quality_index = list(QUALITY_NAMES.values()).index(vars_["quality"].get())
                    kind = vars_["kind"].get()
                    keyword_item = kind == KEYWORD_ITEM_MODE
                    product = products.get(vars_["product"].get()) if kind != "装备" else None
                    if kind != "装备" and not product:
                        raise ValueError("请先在交易行查询道具，再从查询结果中选定商品")
                    target = int(vars_["target"].get())
                    remaining = int(vars_["remaining"].get())
                    if target != values["target_count"] and remaining == values.get("remaining_count", values["target_count"]):
                        remaining = target
                    outcome[0] = normalize_rule({
                        "rule_id": values.get("rule_id"), "remaining_count": remaining,
                        "kind": "道具" if keyword_item else kind,
                        "mode": KEYWORD_ITEM_MODE if keyword_item else vars_["mode"].get() if product else "扫货",
                        "search_keyword": vars_["search_keyword"].get(),
                        "bid_count": vars_["bid_count"].get(), "keyword": product[1] if product else vars_["keyword"].get(),
                        "attribute": vars_["attribute"].get(),
                        "labels": (vars_["category"].get(), vars_["subcategory"].get(), "全部") if not product else ("全部", "全部", "全部"),
                        "grades": vars_["grades"].get(), "quality": quality_index if not product else 0,
                        "min_grade": 0 if product or vars_["min_grade"].get() == "不限" else int(vars_["min_grade"].get()),
                        "min_quality": 0 if product else list(QUALITY_NAMES.values()).index(vars_["min_quality"].get()),
                        "buy_professions": vars_["buy_professions"].get() if not product else "",
                        "exclude_professions": vars_["exclude_professions"].get() if not product else "",
                        "price_limit": vars_["price"].get(), "target_count": vars_["target"].get(),
                        "price_mode": 'fixed' if keyword_item or vars_['price_mode'].get() == '固定价格（手填）' else 'profit',
                        "profit_ratio": vars_["profit_ratio"].get() if product else None,
                        "min_available": vars_["min_available"].get() if product else 1,
                        "config_id": product[0] if product else 0,
                        "money_type": product[2] if product else None,
                    })
                except (ValueError, IndexError) as exc:
                    messagebox.showerror("扫货配置", str(exc), parent=editor)
                    return
                editor.destroy()
            buttons = ttk.Frame(editor)
            buttons.grid(row=len(fields) + 1, column=0, columnspan=2, sticky="e", padx=10, pady=8)
            ttk.Button(buttons, text="取消", command=editor.destroy).pack(side="right", padx=(6, 0))
            ttk.Button(buttons, text="保存", command=accept).pack(side="right")
            _center_dialog(editor, self)
            editor.deiconify()
            editor.grab_set()
            editor.wait_window()
            return outcome[0]

        def append_rule(rule: dict[str, Any]) -> None:
            if self._sweep_enabled:
                try:
                    save_rules(TRADING_SWEEP_SETTINGS_PATH, self._sweep_rules + [rule], preserve_progress=True)
                    self.session.append_trading_sweep_rule(rule)
                except Exception as exc:
                    messagebox.showerror("扫货配置", str(exc), parent=window)
                    return
            self._sweep_rules.append(rule)
            if not self._sweep_enabled:
                self._sweep_remaining_to_submit.clear()
                self._sweep_unknown_results.clear()
            refresh()

        def add() -> None:
            rule = edit_rule()
            if rule:
                append_rule(rule)

        def edit() -> None:
            selected = rows.curselection()
            if not selected:
                return
            rule = edit_rule(self._sweep_rules[selected[0]])
            if rule:
                self._sweep_rules[selected[0]] = rule
                self._sweep_remaining_to_submit.clear()
                self._sweep_unknown_results.clear()
                refresh()
                rows.selection_set(selected[0])

        def delete() -> None:
            selected = rows.curselection()
            if selected:
                del self._sweep_rules[selected[0]]
                self._sweep_remaining_to_submit.clear()
                self._sweep_unknown_results.clear()
                refresh()

        def move_rule(direction: int) -> None:
            selected = rows.curselection()
            if not selected or self._sweep_enabled or syncing[0]:
                return
            index = selected[0]
            target = index + direction
            if not 0 <= target < len(self._sweep_rules):
                return
            rules = self._sweep_rules
            rules[index], rules[target] = rules[target], rules[index]
            swapped = {index: target, target: index}
            self._sweep_remaining_to_submit = {
                swapped.get(i, i): count for i, count in self._sweep_remaining_to_submit.items()}
            self._sweep_unknown_results = {swapped.get(i, i) for i in self._sweep_unknown_results}
            refresh(target)

        def add_selected_to_resell() -> None:
            if self._resell_enabled:
                messagebox.showinfo("添加到倒卖", "请先停止低吸高抛，再修改转卖配置。", parent=window)
                return
            selected = rows.curselection()
            if not selected:
                messagebox.showinfo("添加到倒卖", "请先选中要添加的扫货规则。", parent=window)
                return
            ratios = {float(rule["price_ratio"]) for rule in self._resell_rules
                      if rule.get("price_mode") == "market"}
            ratio = next(iter(ratios)) if len(ratios) == 1 else 100.0
            existing = {(int(rule["config_id"]), int(rule["money_type"]))
                        for rule in self._resell_rules}
            added: list[str] = []
            skipped: list[str] = []
            for index in selected:
                rule = self._sweep_rules[index]
                name = str(rule.get("keyword") or "").strip()
                if rule.get("kind") != "道具" or int(rule.get("config_id") or 0) <= 0 or not name:
                    skipped.append(name or f"第 {index + 1} 条（非道具或未选商品）")
                    continue
                config_id = int(rule["config_id"])
                money_type = int(rule.get("money_type") or 0)
                if money_type <= 0:
                    skipped.append(f"{name}（缺少货币类型）")
                    continue
                if (config_id, money_type) in existing:
                    skipped.append(f"{name}（已在转卖配置）")
                    continue
                try:
                    resell_rule = normalize_resell_rule({
                        "kind": "道具", "name": name, "config_id": config_id,
                        "money_type": money_type, "price_mode": "market",
                        "price_ratio": ratio, "target_count": -1,
                    })
                except (TypeError, ValueError) as exc:
                    skipped.append(f"{name}（{exc}）")
                    continue
                self._resell_rules.append(resell_rule)
                existing.add((config_id, money_type))
                added.append(name)
            if not added:
                messagebox.showinfo(
                    "添加到倒卖", "没有可添加的道具规则：" + "、".join(skipped), parent=window)
                return
            save_resell_rules(TRADING_RESELL_SETTINGS_PATH, self._resell_rules)
            self._resell_status_var.set(f"转卖配置：{len(self._resell_rules)} 条")
            self._resell_summary_var.set(self._resell_summary_text())
            self._set_task_progress(self._resell_progress, self._resell_rules)
            if self._resell_config_window is not None and self._resell_config_window.winfo_exists():
                self._resell_config_window.event_generate("<<ResellRulesChanged>>")
            message = f"已添加 {len(added)} 条到倒卖：" + "、".join(added)
            if skipped:
                message += "\n已跳过：" + "、".join(skipped)
            messagebox.showinfo("添加到倒卖", message, parent=window)

        buttons = ttk.Frame(window)
        buttons.grid(row=3, column=0, columnspan=2, sticky="e", padx=10, pady=8)
        edit_state = "disabled" if self._sweep_enabled else "normal"
        add_button = ttk.Button(buttons, text="新增", command=add)
        add_button.pack(side="left")
        edit_button = ttk.Button(buttons, text="编辑", command=edit, state=edit_state)
        edit_button.pack(side="left", padx=6)
        delete_button = ttk.Button(buttons, text="删除", command=delete, state=edit_state)
        delete_button.pack(side="left")
        up_button = ttk.Button(buttons, text="上移", width=6, command=lambda: move_rule(-1))
        up_button.pack(side="left", padx=(8, 0))
        down_button = ttk.Button(buttons, text="下移", width=6, command=lambda: move_rule(1))
        down_button.pack(side="left", padx=(4, 0))
        ttk.Button(buttons, text="添加到倒卖", command=add_selected_to_resell).pack(
            side="left", padx=(12, 0))
        syncing = [False]
        rows.bind("<<ListboxSelect>>", update_order_buttons)

        def sync_purchase_prices() -> None:
            item_rules = [(i, dict(rule)) for i, rule in enumerate(self._sweep_rules)
                          if rule['kind'] == '道具']
            if not item_rules:
                messagebox.showinfo("同步采购价", "没有已选定商品的道具规则。", parent=window)
                return
            try:
                default_profit_ratio = (parse_profit_ratio(profit_ratio_var.get())
                                        if any(rule.get('price_mode') != 'fixed' for _, rule in item_rules)
                                        else DEFAULT_SWEEP_PROFIT_RATIO)
            except ValueError as exc:
                messagebox.showerror('同步采购价', str(exc), parent=window)
                return
            syncing[0] = True
            update_order_buttons()
            for button in (add_button, edit_button, delete_button, sync_button, close_button):
                button.configure(state="disabled")
            sync_button.configure(text="查询采购价中…")
            def work() -> None:
                updates, results = [], []
                try:
                    client = None
                    for index, rule in item_rules:
                        name = rule['keyword'] or '未选商品'
                        old_price = rule['price_limit']
                        try:
                            if rule.get('price_mode') == 'fixed':
                                _, detail = item_sync_price(rule, None)
                                results.append(f"{name}：{detail}")
                                continue
                            if not rule.get('config_id') or rule.get('money_type') is None:
                                raise ValueError("未选定商品或缺少货币类型")
                            if client is None:
                                client = self.session._trading_client_or_create()
                            listing = self.session.lookup_sweep_item_aggregate(
                                client, rule, source='手动同步采购价', log_record=False)
                            new_price, detail = item_sync_price(rule, listing, default_profit_ratio=default_profit_ratio)
                            if new_price != old_price:
                                log = f"手动同步采购价：{name} {detail}；{self.session._sweep_trade_record(listing)}"
                                updates.append((index, rule['rule_id'], new_price, log))
                            results.append(f"{name}：{detail}")
                        except Exception as exc:
                            results.append(f"{name}：原价 {old_price}，未同步（{exc}）")
                            self.session._sweep_log(f"手动同步采购价：{name} 未同步（{exc}），保留原价")
                except Exception as exc:
                    results.extend(f"{rule['keyword'] or '未选商品'}：原价 {rule['price_limit']}，未同步（{exc}）"
                                   for _, rule in item_rules)
                    self.session._sweep_log(f"手动同步采购价：未同步（{exc}），保留原价")
                def finish() -> None:
                    syncing[0] = False
                    for button in (add_button, edit_button, delete_button, sync_button, close_button):
                        button.configure(state="normal")
                    sync_button.configure(text="同步采购价")
                    for index, rule_id, new_price, log in updates:
                        if self._sweep_rules[index]['rule_id'] == rule_id:
                            self._sweep_rules[index]['price_limit'] = new_price
                            self.session._sweep_log(log)
                    refresh()
                    result_window = tk.Toplevel(window)
                    result_window.title("同步采购价结果")
                    result_window.transient(window)
                    result_window.withdraw()
                    result_window.geometry("640x320")
                    result_window.columnconfigure(0, weight=1)
                    result_window.rowconfigure(1, weight=1)
                    ttk.Label(result_window, text=f"共 {len(item_rules)} 条道具规则，更新 {len(updates)} 条；保存并关闭配置后生效。", padding=10).grid(row=0, column=0, columnspan=2, sticky="w")
                    result_text = tk.Text(result_window, wrap="word", height=10, font=("Microsoft YaHei UI", 9))
                    result_text.grid(row=1, column=0, sticky="nsew", padx=(10, 0))
                    result_scroll = ttk.Scrollbar(result_window, orient="vertical", command=result_text.yview)
                    result_scroll.grid(row=1, column=1, sticky="ns", padx=(0, 10))
                    result_text.configure(yscrollcommand=result_scroll.set)
                    result_text.insert("1.0", "\n".join(results))
                    result_text.configure(state="disabled")
                    ttk.Button(result_window, text="确定", command=result_window.destroy).grid(row=2, column=0, columnspan=2, pady=10)
                    _center_dialog(result_window, window)
                    result_window.deiconify()
                    result_window.grab_set()
                self.after(0, finish)
            threading.Thread(target=work, name="sweep-average-sync", daemon=True).start()
        sync_button = ttk.Button(buttons, text="同步采购价", command=sync_purchase_prices, state=edit_state)
        sync_button.pack(side="left", padx=(6, 0))
        def close() -> None:
            if syncing[0]:
                return
            try:
                parse_sweep_interval(interval_var.get())
                parse_sweep_lane_gap(lane_gap_var.get())
                default_profit_ratio = parse_profit_ratio(profit_ratio_var.get())
                price_sync_minutes = parse_sweep_price_sync_minutes(price_sync_minutes_var.get())
                save_rules(TRADING_SWEEP_SETTINGS_PATH, self._sweep_rules, preserve_progress=self._sweep_enabled)
                save_sweep_interval(TRADING_SWEEP_OPTIONS_PATH, interval_var.get(), lane_gap=lane_gap_var.get(),
                                    profit_ratio=default_profit_ratio, price_sync_minutes=price_sync_minutes,
                                    bid_lanes=bid_lanes_var.get())
                self._sweep_interval = interval_var.get().strip()
                self._sweep_lane_gap = lane_gap_var.get().strip()
                self._bid_lanes = parse_bid_lanes(bid_lanes_var.get())
                self._sweep_profit_ratio = format(default_profit_ratio, '.15g')
                self._sweep_price_sync_minutes = format(price_sync_minutes, '.15g')
            except (OSError, ValueError) as exc:
                messagebox.showerror("扫货配置", f"保存失败：{exc}", parent=window)
                return
            if not self._sweep_enabled:
                self._sweep_status_var.set(f"扫货配置：{len(self._sweep_rules)} 条")
            if self._sweep_refresh_config is refresh:
                self._sweep_refresh_config = None
            self._sweep_config_window = None
            window.destroy()
        close_button = ttk.Button(buttons, text="保存并关闭", command=close)
        close_button.pack(side="left", padx=(10, 0))
        window.protocol("WM_DELETE_WINDOW", close)
        refresh()
        self._sweep_refresh_config = refresh
        _center_dialog(window, self)
        window.deiconify()
        if initial_item is not None:
            rule = edit_rule(initial_item)
            if rule:
                append_rule(rule)

    def _start_trading_serial_diagnostic(self, diagnostic_thread: str | None = None) -> None:
        if self._sweep_enabled:
            return
        if self._sweep_config_window is not None and self._sweep_config_window.winfo_exists():
            messagebox.showinfo("串行诊断", "请先保存并关闭扫货配置。", parent=self)
            return
        try:
            self.session.start_trading_sweep(self._sweep_rules, interval=self._sweep_interval,
                                             lane_gap=self._sweep_lane_gap, diagnostic_only=True,
                                             profit_ratio=self._sweep_profit_ratio,
                                             price_sync_minutes=self._sweep_price_sync_minutes,
                                             diagnostic_thread=diagnostic_thread)
        except Exception as exc:
            messagebox.showerror("串行诊断", str(exc), parent=self)
            return
        self._sweep_diagnostic_only = True
        self._set_sweep_state(True)

    def _toggle_trading_sweep(self) -> None:
        if not self._sweep_enabled:
            if self._sweep_config_window is not None and self._sweep_config_window.winfo_exists():
                messagebox.showinfo("扫货", "请先保存并关闭扫货配置，再开启扫货。")
                return
            if not self._sweep_rules:
                messagebox.showerror("扫货", "请先配置至少一条扫货规则")
                return
            summary = "\n".join(
                f"{rule['mode'] if rule.get('mode') == KEYWORD_ITEM_MODE else rule['kind']} {rule['keyword'] or rule['attribute']}"
                f"{'（名称模糊匹配）' if rule['keyword'] and rule['kind'] == '装备' else ''}："
                f"{'最低价<' if rule.get('mode') == KEYWORD_ITEM_MODE else '单价≤'}{rule['price_limit']}，"
                f"{'固定价格（手填），' if rule.get('price_mode') == 'fixed' else ''}"
                f"目标{'不限' if rule['target_count'] == -1 else rule['target_count']}，"
                f"剩余{'不限' if rule.get('remaining_count', rule['target_count']) == -1 else rule.get('remaining_count', rule['target_count'])}"
                f"{'，每次 1 件' if rule.get('mode') == KEYWORD_ITEM_MODE else '，最少可买数量 ' + str(rule.get('min_available', 1)) if rule['kind'] == '道具' else ''}"
                for rule in self._sweep_rules
            )
            if not messagebox.askyesno("开启自动扫货", f"符合条件时会自动提交购买，请核对规则：\n\n{summary}\n\n运行中每 {self._sweep_price_sync_minutes} 分钟同步道具采购价。按当前最低挂单价计算利润比，用游戏挂卖指导价托底，100% 时直接用挂卖指导价。统一利润比 {self._sweep_profit_ratio}%，单品设置优先。固定价格始终使用手填上限。采购数量按购买回执中的实际成交数量扣减。回执超时后可能重试，存在重复购买的可能。\n\n是否开启？", parent=self):
                return
            try:
                save_rules(TRADING_SWEEP_SETTINGS_PATH, self._sweep_rules)
                self.session.start_trading_sweep(self._sweep_rules, interval=self._sweep_interval,
                                                 profit_ratio=self._sweep_profit_ratio,
                                                 price_sync_minutes=self._sweep_price_sync_minutes,
                                                 lane_gap=self._sweep_lane_gap, bid_lanes=self._bid_lanes,
                                                 progress_path=TRADING_SWEEP_SETTINGS_PATH)
            except Exception as exc:
                messagebox.showerror("扫货", str(exc))
                return
            self._sweep_remaining_to_submit.clear()
            self._sweep_unknown_results.clear()
            self._set_sweep_state(True)
        else:
            try:
                self.session.stop_trading_sweep()
            except Exception as exc:
                messagebox.showerror("扫货", str(exc))
                return
            self._sweep_stopping = True
            self._sweep_toggle_btn.config(text="正在关闭…", state="disabled")
            self._sweep_status_var.set("只读诊断正在停止" if self._sweep_diagnostic_only else "扫货正在停止")

    def _set_sweep_state(self, enabled: bool) -> None:
        if enabled and self._sweep_stopping:
            return
        if not enabled:
            self._sweep_stopping = False
            self._sweep_diagnostic_only = False
        was_enabled = self._sweep_enabled
        self._sweep_enabled = enabled
        if was_enabled and not enabled:
            self._clawbot_push_sweep_summary()
        stop_label = "结束诊断" if self._sweep_diagnostic_only else "关闭扫货"
        self._sweep_toggle_btn.config(text=stop_label if enabled else "开启扫货", state="normal")
        self._sweep_config_btn.config(state="disabled" if self._sweep_diagnostic_only else "normal")
        trade_state = "disabled" if self._trading_busy else "normal"
        self._trading_search_btn.config(state=trade_state)
        self._trading_all_btn.config(state=trade_state)
        if enabled and not was_enabled:
            self._sweep_round = 0
        label = "只读诊断" if self._sweep_diagnostic_only else "扫货"
        self._sweep_status_var.set(f"{label}运行中（第 {self._sweep_round} 轮）" if enabled else f"扫货配置：{len(self._sweep_rules)} 条")
        self._sweep_summary_var.set(self._sweep_summary_text())
        if enabled:
            try:
                self._sweep_progress.configure(mode="indeterminate")
                self._sweep_progress.start(15)
            except tk.TclError:
                pass
        else:
            try:
                self._sweep_progress.stop()
            except tk.TclError:
                pass
            self._sweep_progress.configure(mode="determinate")
            self._set_task_progress(self._sweep_progress, self._sweep_rules)
        if self._sweep_refresh_config is not None and enabled != was_enabled:
            self._sweep_refresh_config()
        self._update_trading_task_tab()

    def _resize_sweep_latest(self, event: Any = None) -> None:
        width = (event.width if event is not None else self._sweep_latest_label.winfo_width()) - 4
        text = self._sweep_latest_text
        font = self._sweep_latest_font
        if font.measure(text) > width:
            ellipsis = "…"
            if font.measure(ellipsis) > width:
                text = ""
            else:
                low, high = 0, len(text)
                while low < high:
                    mid = (low + high + 1) // 2
                    if font.measure(text[:mid] + ellipsis) <= width:
                        low = mid
                    else:
                        high = mid - 1
                text = text[:low] + ellipsis
        self._sweep_latest_var.set(text)

    def _set_sweep_round(self, round_number: int) -> None:
        if self._sweep_enabled and not self._sweep_stopping and round_number > 0:
            self._sweep_round = round_number
            label = "只读诊断" if self._sweep_diagnostic_only else "扫货"
            self._sweep_status_var.set(f"{label}运行中（第 {round_number} 轮）")

    def _set_sweep_latest_purchase(self, payload: dict[str, Any]) -> None:
        self._sweep_latest_text = (f"{payload['time']} 扫货 {payload['name']} ×{int(payload['count'])}"
                                   f"，单价≤{int(payload['price_limit'])}")
        self._resize_sweep_latest()

    def _show_trading_purchase_history(self, _event: Any = None) -> None:
        if self._trading_purchase_window is not None and self._trading_purchase_window.winfo_exists():
            self._trading_purchase_window.lift()
            self._trading_purchase_window.focus_set()
            return
        from app.ui.trading_history_dialog import show_purchase_history

        window, refresh = show_purchase_history(self, self.session.trading_purchase_history)
        self._trading_purchase_window = window
        self._refresh_trading_purchase_window = refresh
        _center_dialog(window, self)
        window.deiconify()
        window.focus_set()

    def _show_trading_resell_history(self, _event: Any = None) -> None:
        if self._trading_resell_window is not None and self._trading_resell_window.winfo_exists():
            self._trading_resell_window.lift()
            self._trading_resell_window.focus_set()
            return
        from app.ui.trading_history_dialog import show_resell_history

        window, refresh = show_resell_history(self, self.session.trading_resell_history)
        self._trading_resell_window = window
        self._refresh_trading_resell_window = refresh
        _center_dialog(window, self)
        window.deiconify()
        window.focus_set()

    def _copy_log(self) -> None:
        """复制当前日志标签页的内容。"""
        active_log = (self._record_list, self._sweep_log_list, self._task_log_list)[self._log_tabs.index("current")]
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

    # ── 交易行动作 ────────────────────────────────────────────

    def _trading_switch_kind(self) -> None:
        self._trading_category_var.set("全部")
        self._trading_category_changed()
        self._update_trading_kind()

    def _layout_trading_filters(self, event: Any = None) -> None:
        frame = getattr(self, "_trading_filters_frame", None)
        if frame is None:
            return
        width = max(1, int(event.width if event is not None else frame.winfo_width()))
        x = y = row_height = 0
        for group in self._trading_filter_groups:
            if group is self._trading_grade_frame and self._trading_kind_var.get() != "装备":
                group.place_forget()
                continue
            size = group.winfo_reqwidth() + 10
            if x and x + size > width:
                y += row_height + 5
                x = 0
                row_height = 0
            group.place(x=x, y=y)
            x += size
            row_height = max(row_height, group.winfo_reqheight())
        height = y + row_height + 5
        if int(frame.cget("height")) != height:
            frame.configure(height=height)

    def _update_trading_kind(self) -> None:
        is_equip = self._trading_kind_var.get() == "装备"
        if (getattr(self, "_trading_rows", None) and hasattr(self, "_trading_tree")
                and is_equip != getattr(self, "_trading_result_is_equip", False)):
            self._clear_trading_results()
            self._trading_status_var.set("交易行：类型已切换，请重新查询")
        frame = self._trading_attribute_frame
        if self._trading_kind_var.get() == "装备":
            frame.grid()
        else:
            frame.grid_remove()
        if hasattr(self, "_trading_category_box"):
            self._trading_category_box.configure(values=("全部", *trading_category_names(self._trading_kind_var.get() == "装备")))
            self._layout_trading_filters()

    def _trading_category_changed(self, _event: Any = None) -> None:
        self._trading_subcategory_var.set("全部")
        values = self._trading_categories.get(self._trading_category_var.get(), ())
        self._trading_subcategory_box.configure(values=("全部", *values))

    @staticmethod
    def _trading_condition_text(params: dict[str, Any]) -> str:
        parts = ["装备" if params["is_equip"] else "道具"]
        if params.get("keyword"):
            parts.append("名称：" + params["keyword"])
        if params.get("attribute"):
            parts.append("词条：" + params["attribute"])
        for value in params.get("labels", ()):
            if value and value != "全部":
                parts.append(value)
        if params.get("grades"):
            parts.append("品级：" + "、".join(params["grades"]))
        return " / ".join(parts)

    def _trading_params(self) -> dict[str, Any] | None:
        keyword = str(self._trading_keyword_var.get() or "").strip()
        try:
            page = int(str(self._trading_page_var.get() or "1").strip())
        except ValueError:
            messagebox.showerror("交易行", "页码必须是数字")
            return None
        if not 1 <= page <= 9999:
            messagebox.showerror("交易行", "页码必须在 1 到 9999 之间")
            return None
        quality_text = str(self._trading_quality_var.get() or "全部")
        quality_names = list(QUALITY_NAMES.values())
        quality = quality_names.index(quality_text) if quality_text in quality_names else 0
        is_equip = str(self._trading_kind_var.get() or "道具") == "装备"
        return {
            "keyword": keyword,
            "attribute": str(self._trading_attribute_var.get() or "").strip() if is_equip else "",
            "is_equip": is_equip,
            "labels": (self._trading_category_var.get().strip() or "全部",
                       self._trading_subcategory_var.get().strip() or "全部", "全部"),
            "grades": tuple(dict.fromkeys(v.strip() for v in self._trading_grades_var.get().replace("，", ",").split(",") if v.strip())) if is_equip else (),
            "quality": quality,
            "page": page,
            "sort_type": SORT_TYPES.get(str(self._trading_sort_var.get() or "默认"), 0),
        }

    def _do_trading_search(self) -> None:
        if self._trading_busy:
            return
        params = self._trading_params()
        if params is None:
            return
        page = int(params.pop("page"))
        self._trading_pending_conditions = self._trading_condition_text(params)
        self._trading_pending_keyword = str(params["keyword"]).strip()
        try:
            self.session.trading_search(page=page, **params)
        except Exception as exc:
            messagebox.showerror("交易行", str(exc))
            return
        self._trading_page = page
        self._set_trading_busy(True, f"交易行：正在后台查询 {self._trading_pending_conditions}，第 {page} 页…")

    def _do_trading_search_all(self) -> None:
        if self._trading_busy:
            return
        params = self._trading_params()
        if params is None:
            return
        params.pop("page", None)
        self._trading_pending_conditions = self._trading_condition_text(params)
        self._trading_pending_keyword = str(params["keyword"]).strip()
        try:
            self.session.trading_search_all(**params)
        except Exception as exc:
            messagebox.showerror("交易行", str(exc))
            return
        self._set_trading_busy(True, f"交易行：正在后台逐页查询 {self._trading_pending_conditions}…")

    def _set_trading_busy(self, busy: bool, text: str = "") -> None:
        self._trading_busy = bool(busy)
        state = "disabled" if self._trading_busy else "normal"
        for widget in (self._trading_search_btn, self._trading_all_btn):
            widget.config(state=state)
        self._update_takeout_button()
        if text:
            self._trading_status_var.set(text)

    def _trading_context_menu(self, event: Any) -> None:
        iid = self._trading_tree.identify_row(event.y)
        if not iid or iid not in self._trading_tree_map:
            return
        self._trading_tree.selection_set(iid)
        self._trading_tree.focus(iid)
        state = "disabled" if self._trading_busy else "normal"
        row = self._trading_tree_map[iid]
        if not row.get("name_resolved", True):
            state = "disabled"
        self._trading_menu.entryconfigure(0, state=state)
        is_item = not getattr(self, "_trading_result_is_equip", False)
        self._trading_menu.entryconfigure(1, state=state if int(row.get("price") or 0) > 0 else "disabled")
        self._trading_menu.entryconfigure(2, state="normal" if is_item and row.get("name_resolved", True) and int(row.get("config_id") or 0) > 0 else "disabled")
        self._trading_menu.entryconfigure(
            3, state=(state if is_item and row.get("name_resolved", True)
                      and int(row.get("config_id") or 0) > 0
                      and row.get("price_type") is not None else "disabled"))
        self._trading_menu.entryconfigure(
            4, state="normal" if is_item and self._trading_result_keyword and not self._trading_busy else "disabled")
        try:
            self._trading_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._trading_menu.grab_release()

    def _selected_trading_row(self) -> dict[str, Any] | None:
        selected = self._trading_tree.selection()
        row = self._trading_tree_map.get(selected[0]) if selected else None
        return dict(row) if row else None

    def _do_trading_quick_buy(self) -> None:
        row = self._selected_trading_row()
        is_equip = getattr(self, "_trading_result_is_equip", False)
        if not row or self._trading_busy:
            return
        try:
            price = int(row.get("price") or 0)
            if price <= 0:
                raise ValueError("当前单价无效，请重新查询")
            self.session.trading_buy(row, is_equip=is_equip, count=1, price_limit=price)
        except Exception as exc:
            messagebox.showerror("交易行购买", str(exc))
            return
        self._set_trading_busy(True, f"交易行：正在提交 {row.get('name') or '商品'} ×1，单价上限 {price}…")

    def _add_trading_item_to_sweep(self) -> None:
        row = self._selected_trading_row()
        if not row or getattr(self, "_trading_result_is_equip", False):
            return
        if not row.get("name_resolved", True) or int(row.get("config_id") or 0) <= 0 or not str(row.get("name") or "").strip():
            messagebox.showerror("扫货配置", "商品信息不完整，请重新查询")
            return
        if self._sweep_config_window is not None and self._sweep_config_window.winfo_exists():
            messagebox.showinfo("扫货配置", "请先关闭当前扫货配置，再从查询结果添加商品")
            return
        self._manage_trading_sweep_rules({"kind": "道具", "keyword": str(row["name"]).strip(),
            "config_id": int(row["config_id"]), "money_type": row.get("price_type"), "attribute": "", "labels": ("全部", "全部", "全部"),
            "grades": (), "quality": 0, "price_limit": max(1, int(row.get("price") or 0)), "target_count": 1})

    def _configure_keyword_item_group(self) -> None:
        title = "整组关键词道具"
        if self._trading_busy:
            return
        keyword = self._trading_result_keyword
        if not keyword or not self._trading_rows or self._trading_result_is_equip:
            messagebox.showinfo(title, "请先用关键词查询交易行道具，再设置这一组商品。", parent=self)
            return
        if self._sweep_enabled:
            messagebox.showinfo(title, "请先停止扫货，再修改整组价格。", parent=self)
            return
        if self._sweep_config_window is not None and self._sweep_config_window.winfo_exists():
            messagebox.showinfo(title, "请先保存并关闭当前扫货配置。", parent=self)
            return

        def is_group_rule(rule: dict[str, Any]) -> bool:
            return rule.get("mode") == KEYWORD_ITEM_MODE and rule.get("search_keyword") == keyword

        def rule_key(rule: dict[str, Any]) -> tuple[int, int]:
            return rule["config_id"], rule["money_type"]

        saved = {}
        for rule in self._sweep_rules:
            if is_group_rule(rule):
                saved.setdefault(rule_key(rule), rule)

        products: dict[tuple[int, int], tuple[str, int | None, int]] = {}
        for item in self._trading_rows:
            name = str(item.get("name") or "").strip()
            config_id = int(item.get("config_id") or 0)
            currency = item.get("price_type")
            if not (name and item.get("name_resolved", True) and config_id > 0 and currency is not None):
                continue
            key = (config_id, int(currency))
            price = int(item.get("price") or 0)
            average = int(item.get("average_price") or 0)
            if not 0 < average <= 0x7FFFFFFF:
                average = 0
            previous = products.get(key)
            if previous is None:
                products[key] = (name, price if price > 0 else None, average)
            else:
                previous_name, lowest_price, previous_average = previous
                if price > 0 and (lowest_price is None or price < lowest_price):
                    products[key] = (name, price, average or previous_average)
                elif average and not previous_average:
                    products[key] = (previous_name, lowest_price, average)
        for key, rule in saved.items():
            products.setdefault(key, (rule["keyword"], None, 0))
        if not products:
            messagebox.showinfo(title, "本次查询没有识别到可设置的道具。", parent=self)
            return

        dialog = tk.Toplevel(self)
        dialog.title(f"整组关键词道具 · {keyword}")
        dialog.transient(self)
        dialog.withdraw()
        dialog.minsize(500, 220)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(1, weight=1)
        hint = "新商品默认填交易行均价，可以修改。最低价不高于预设时下单 1 件，留空则跳过。"
        if self._trading_pages_read < self._trading_total_page:
            hint += "\n当前只读取了部分页面。需要加入其他页的商品时，可先点“全部页”查询。"
        ttk.Label(dialog, text=hint, wraplength=490).grid(row=0, column=0, sticky="w", padx=12, pady=8)
        table = ttk.Frame(dialog)
        table.grid(row=1, column=0, sticky="nsew", padx=12)
        content, canvas = self._scrollable_frame(table)
        canvas.configure(width=460, height=min(300, (len(products) + 1) * 29 + 6))
        content.columnconfigure(0, weight=1)
        for col, text in enumerate(("商品", "当前最低价", "预设价")):
            ttk.Label(content, text=text).grid(row=0, column=col, sticky="w", padx=(4, 14), pady=4)
        prices = {}
        name_counts: dict[str, int] = {}
        for name, _, _ in products.values():
            name_counts[name] = name_counts.get(name, 0) + 1
        for row, (key, (name, current_price, average)) in enumerate(products.items(), 1):
            label = name if name_counts[name] == 1 else f"{name}（编号 {key[0]}，货币 {key[1]}）"
            ttk.Label(content, text=label).grid(row=row, column=0, sticky="w", padx=4, pady=3)
            ttk.Label(content, text=str(current_price) if current_price is not None else "—").grid(
                row=row, column=1, sticky="w", padx=4, pady=3)
            threshold = saved[key]["price_limit"] if key in saved else average
            price = tk.StringVar(dialog, value=str(threshold) if threshold else "")
            ttk.Entry(content, textvariable=price, width=12).grid(row=row, column=2, sticky="w", padx=4, pady=3)
            prices[key] = price
        self._bind_wheel(table, canvas)

        def save_group() -> None:
            if self._sweep_enabled:
                messagebox.showinfo(title, "请先停止扫货，再修改整组价格。", parent=dialog)
                return
            updated_group = {}
            for key, value in prices.items():
                threshold = value.get().strip()
                if not threshold:
                    continue
                name = products[key][0]
                try:
                    updated_group[key] = normalize_rule({
                        **saved.get(key, {}), "kind": "道具", "mode": KEYWORD_ITEM_MODE,
                        "search_keyword": keyword, "keyword": name,
                        "config_id": key[0], "money_type": key[1], "price_limit": threshold,
                        "target_count": saved.get(key, {}).get("target_count", 1),
                    })
                except ValueError as exc:
                    messagebox.showerror(title, f"{name}：{exc}", parent=dialog)
                    return
            count = len(updated_group)
            updated_rules = []
            for rule in self._sweep_rules:
                if is_group_rule(rule):
                    replacement = updated_group.pop(rule_key(rule), None)
                    if replacement is not None:
                        updated_rules.append(replacement)
                else:
                    updated_rules.append(rule)
            updated_rules.extend(updated_group.values())
            try:
                save_rules(TRADING_SWEEP_SETTINGS_PATH, updated_rules)
            except (OSError, ValueError) as exc:
                messagebox.showerror(title, f"保存失败：{exc}", parent=dialog)
                return
            self._sweep_rules[:] = updated_rules
            self._sweep_remaining_to_submit.clear()
            self._sweep_unknown_results.clear()
            self._sweep_status_var.set(f"扫货配置：{len(updated_rules)} 条")
            self._sweep_summary_var.set(self._sweep_summary_text())
            self._set_task_progress(self._sweep_progress, self._sweep_rules)
            self._trading_status_var.set(f"「{keyword}」已保存 {count} 个商品的价格")
            dialog.destroy()

        actions = ttk.Frame(dialog)
        actions.grid(row=2, column=0, sticky="e", padx=12, pady=10)
        ttk.Button(actions, text="保存整组", command=save_group).pack(side="right")
        ttk.Button(actions, text="取消", command=dialog.destroy).pack(side="right", padx=(0, 8))
        _center_dialog(dialog, self)
        dialog.deiconify()
        dialog.grab_set()

    def _add_trading_row_to_resell(self) -> None:
        row = self._selected_trading_row()
        if getattr(self, "_trading_result_is_equip", False):
            messagebox.showinfo("低吸高抛", "低吸高抛当前只支持道具，请切换到道具查询后选择商品。", parent=self)
            return
        if (not row or not row.get("name_resolved", True)
                or not str(row.get("name") or "").strip()
                or int(row.get("config_id") or 0) <= 0
                or row.get("price_type") is None):
            messagebox.showerror("低吸高抛", "商品信息不完整，请重新查询")
            return
        if self._resell_config_window is not None and self._resell_config_window.winfo_exists():
            messagebox.showinfo("低吸高抛", "请先关闭当前转卖配置，再从查询结果添加商品")
            return
        self._manage_trading_resell_rules({
            "kind": "道具", "name": str(row["name"]).strip(),
            "config_id": int(row.get("config_id") or 0), "money_type": row.get("price_type") or 0,
            "price_mode": "market",
            "target_count": DEFAULT_MIN_LIST_COUNT, "price": int(row.get("price") or 0),
        })

    def _manage_trading_resell_rules(self, initial_item: dict[str, Any] | None = None) -> None:
        if self._resell_enabled:
            messagebox.showinfo("低吸高抛配置", "请先停止低吸高抛，再修改转卖配置。", parent=self)
            return
        if self._resell_config_window is not None and self._resell_config_window.winfo_exists():
            self._resell_config_window.lift()
            return
        window = tk.Toplevel(self)
        self._resell_config_window = window
        window.title("低吸高抛配置")
        window.transient(self)
        window.resizable(True, False)
        window.withdraw()
        window.minsize(620, 360)
        window.columnconfigure(0, weight=1)
        ttk.Label(
            window,
            text="转卖商品可从交易行道具查询结果右键“添加到低吸高抛”，或在扫货配置选中规则“添加到倒卖”；"
                 "也可以在这里新增。启动后批量提取交易行物品、领取邮件，再处理背包内符合规则的可售商品。"
                 "上架结果不明时规则会标记待确认，右键规则可核对后清除。",
            style="Muted.TLabel", wraplength=590,
        ).grid(row=0, column=0, columnspan=2, sticky="ew", padx=10, pady=(10, 5))
        market_ratios = {f"{float(rule['price_ratio']):g}" for rule in self._resell_rules
                         if rule.get("price_mode") == "market"}
        unified_ratio_var = tk.StringVar(
            window, value=next(iter(market_ratios)) if len(market_ratios) == 1 else "100")
        ratio_row = ttk.Frame(window)
        ratio_row.grid(row=1, column=0, columnspan=2, sticky="ew", padx=10, pady=(0, 4))
        ttk.Label(ratio_row, text="统一挂单比例（%）：").pack(side="left")
        ttk.Entry(ratio_row, textvariable=unified_ratio_var, width=8).pack(side="left")
        ttk.Label(ratio_row, text="明细最低挂单价 × 比例，新规则默认沿用此值",
                  style="Muted.TLabel").pack(side="left", padx=8)
        apply_ratio_btn = ttk.Button(ratio_row, text="应用到全部规则")
        apply_ratio_btn.pack(side="right")
        rows = tk.Listbox(window, height=10, activestyle="none", exportselection=False,
                          font=("Microsoft YaHei UI", 9))
        rows.grid(row=2, column=0, sticky="nsew", padx=(10, 0), pady=4)
        window.rowconfigure(2, weight=1)
        scroll = ttk.Scrollbar(window, orient="vertical", command=rows.yview)
        scroll.grid(row=2, column=1, sticky="ns", padx=(0, 10), pady=4)
        rows.configure(yscrollcommand=scroll.set)
        config_status_var = tk.StringVar(window, value="")
        self._resell_config_status_var = config_status_var
        ttk.Label(window, textvariable=config_status_var, style="Muted.TLabel").grid(
            row=3, column=0, columnspan=2, sticky="ew", padx=10, pady=(0, 2))
        buttons = ttk.Frame(window)
        buttons.grid(row=4, column=0, columnspan=2, sticky="ew", padx=10, pady=(4, 10))

        def products(include: dict[str, Any] | None = None) -> dict[str, tuple[int, str, int]]:
            found: dict[str, tuple[int, str, int]] = {}
            if not getattr(self, "_trading_result_is_equip", False):
                for item in self._trading_rows:
                    config_id = int(item.get("config_id") or 0)
                    name = str(item.get("name") or "").strip()
                    money_type = item.get("price_type")
                    if config_id > 0 and name and money_type is not None and item.get("name_resolved", True):
                        found[f"{name}（编号 {config_id}）"] = (config_id, name, int(money_type))
            if include and int(include.get("config_id") or 0) > 0 and str(include.get("name") or "").strip():
                config_id = int(include["config_id"])
                name = str(include["name"]).strip()
                money_type = int(include.get("money_type") or 0)
                found[f"{name}（编号 {config_id}，已保存）"] = (config_id, name, money_type)
            return found

        references: dict[tuple[int, int], dict[str, Any]] = {}

        def preview(rule: dict[str, Any]) -> str:
            detail = references.get((rule['config_id'], rule['money_type']))
            gap = detail.get('low_price_gap') if detail else None
            if rule['price_mode'] == 'market':
                if detail is None:
                    return "点击“刷新明细”查看最低挂单价和估价。上架时重新校价。"
                if gap:
                    return f"低价断层 {gap[0]} → {gap[1]}，自动转卖本轮跳过，下一轮重新查价。"
                ref = detail['reference_price']
                label = f"明细最低挂单价 {ref}，预估上架"
                ask = resell_listing_price(rule, ref)
            else:
                label = "手动上架"
                ask = rule['fixed_price']
            net = resell_profit_preview(ask_price=ask, cost_price=0)['net_after_tax']
            text = f"{label} {ask}，税后到手 {net}/件。"
            if gap:
                text += f" 明细低价断层 {gap[0]} → {gap[1]}，保留手动填价。"
            return text

        def display(rule: dict[str, Any]) -> str:
            remaining = "不限" if rule["remaining_count"] == -1 else str(rule["remaining_count"])
            target = "不限" if rule["target_count"] == -1 else str(rule["target_count"])
            price_text = (f"手动 {rule['fixed_price']}" if rule["price_mode"] == "fixed"
                          else f"最低挂单价 × {rule['price_ratio']:g}%")
            pending = " · 待确认上架" if rule.get("pending_listing") else ""
            return (f"{rule['name']} · {price_text} · 起挂≥{rule['min_list_count']}"
                    f" · 目标 {target} / 剩余 {remaining}"
                    f"{pending}")

        def refresh(selection: int | None = None) -> None:
            if selection is None and rows.curselection():
                selection = rows.curselection()[0]
            rows.delete(0, tk.END)
            for rule in self._resell_rules:
                rows.insert(tk.END, display(rule))
            if selection is not None and selection < rows.size():
                rows.selection_set(selection)
                rows.activate(selection)
                rows.see(selection)

        def save_current() -> None:
            save_resell_rules(TRADING_RESELL_SETTINGS_PATH, self._resell_rules)
            self._resell_status_var.set(f"转卖配置：{len(self._resell_rules)} 条")
            self._resell_summary_var.set(self._resell_summary_text())
            self._set_task_progress(self._resell_progress, self._resell_rules)
            refresh()

        def apply_unified_ratio() -> None:
            if not any(rule.get("price_mode") == "market" for rule in self._resell_rules):
                messagebox.showinfo("统一挂单比例", "当前没有按最低挂单价比例定价的规则。", parent=window)
                return
            try:
                updated = [
                    normalize_resell_rule({**rule, "price_ratio": unified_ratio_var.get()})
                    if rule.get("price_mode") == "market" else rule
                    for rule in self._resell_rules
                ]
            except (TypeError, ValueError) as exc:
                messagebox.showerror("统一挂单比例", str(exc), parent=window)
                return
            self._resell_rules[:] = updated
            save_current()
            config_status_var.set(f"已统一挂单比例为 {unified_ratio_var.get().strip()}%")

        apply_ratio_btn.configure(command=apply_unified_ratio)

        def edit_rule(existing: dict[str, Any] | None = None,
                      seed: dict[str, Any] | None = None) -> None:
            editor = tk.Toplevel(window)
            editor.title("编辑转卖商品" if existing else "新增转卖商品")
            editor.transient(window)
            editor.resizable(False, False)
            editor.withdraw()
            content = ttk.Frame(editor, padding=12)
            content.grid(sticky="nsew")
            values = existing or seed or {}
            choices = products(values)
            product_var = tk.StringVar(
                editor, value=(f"{values.get('name')}（编号 {values.get('config_id')}，已保存）"
                               if existing else ""))
            mode_var = tk.StringVar(
                editor, value="手动填写" if values.get("price_mode") == "fixed" else "最低挂单价比例")
            ratio_var = tk.StringVar(
                editor, value=str(values.get("price_ratio", unified_ratio_var.get())))
            min_list_count_var = tk.StringVar(
                editor, value=str(values.get("min_list_count", DEFAULT_MIN_LIST_COUNT)))
            fixed_var = tk.StringVar(editor, value=str(values.get("fixed_price", values.get("price", 1))))
            target_var = tk.StringVar(editor, value=str(values.get("target_count", DEFAULT_MIN_LIST_COUNT)))
            remaining_var = tk.StringVar(
                editor, value=str(values.get("remaining_count", values.get("target_count", DEFAULT_MIN_LIST_COUNT))))
            preview_var = tk.StringVar()
            fields = (
                ("转卖商品（交易行查询结果）", ttk.Combobox(
                    content, textvariable=product_var, values=tuple(choices),
                    state="readonly", width=38)),
                ("定价方式", ttk.Combobox(
                    content, textvariable=mode_var, values=("最低挂单价比例", "手动填写"),
                    state="readonly", width=20)),
                ("最低挂单价比例（%）", ttk.Entry(content, textvariable=ratio_var, width=22)),
                ("起挂数量（低于不挂）", ttk.Entry(content, textvariable=min_list_count_var, width=22)),
            )
            for index, (label, widget) in enumerate(fields):
                ttk.Label(content, text=label).grid(row=index, column=0, sticky="w", pady=3)
                widget.grid(row=index, column=1, sticky="ew", padx=(10, 0), pady=3)
            fixed_label = ttk.Label(content, text="手动上架单价")
            fixed_row = ttk.Frame(content)
            fixed_entry = ttk.Entry(fixed_row, textvariable=fixed_var, width=18)
            fixed_entry.pack(side="left", fill="x", expand=True)
            sync_btn = ttk.Button(content, text="刷新明细", width=10)
            sync_btn.grid(row=2, column=2, padx=(6, 0))
            fixed_row_index = len(fields)
            fixed_label.grid(row=fixed_row_index, column=0, sticky="w", pady=3)
            fixed_row.grid(row=fixed_row_index, column=1, sticky="ew", padx=(10, 0), pady=3)
            target_row_start = fixed_row_index + 1
            for offset, (label, widget) in enumerate((
                    ("上架目标数量（-1 不限）", ttk.Entry(content, textvariable=target_var, width=22)),
                    ("剩余目标数量（-1 不限）", ttk.Entry(content, textvariable=remaining_var, width=22))),
                    start=target_row_start):
                ttk.Label(content, text=label).grid(row=offset, column=0, sticky="w", pady=3)
                widget.grid(row=offset, column=1, sticky="ew", padx=(10, 0), pady=3)
            preview_row = target_row_start + 2
            ttk.Label(content, textvariable=preview_var, style="Muted.TLabel",
                      wraplength=430).grid(row=preview_row, column=0, columnspan=2,
                                          sticky="w", pady=(7, 3))

            def values_for_normalize() -> dict[str, Any]:
                product = choices.get(product_var.get())
                if product is None:
                    raise ValueError("请先从交易行道具查询结果中选定商品")
                return {
                    "rule_id": (existing or {}).get("rule_id"),
                    "kind": "道具", "name": product[1], "config_id": product[0],
                    "money_type": product[2], "attributes": (),
                    "price_mode": "fixed" if mode_var.get() == "手动填写" else "market",
                    "price_ratio": ratio_var.get(), "fixed_price": fixed_var.get(),
                    "min_list_count": min_list_count_var.get(),
                    "target_count": target_var.get(),
                    "remaining_count": remaining_var.get(),
                    "pending_listing": (existing or {}).get("pending_listing"),
                }

            def update_preview(*_args: Any) -> None:
                try:
                    preview_var.set(preview(normalize_resell_rule(values_for_normalize())))
                except (TypeError, ValueError):
                    preview_var.set("选择商品并填写价格后显示价格概览。")

            def sync_fixed_visibility(*_args: Any) -> None:
                if mode_var.get() == "手动填写":
                    fixed_label.grid()
                    fixed_row.grid()
                else:
                    fixed_label.grid_remove()
                    fixed_row.grid_remove()

            def accept_reference(detail: dict[str, Any]) -> None:
                # 查询期间可能切换商品或定价模式，仅更新仍匹配的输入。
                product = choices.get(product_var.get())
                if product != (detail['config_id'], detail['name'], detail['money_type']):
                    return
                references[(product[0], product[2])] = detail
                if mode_var.get() == '手动填写' and detail['fill_fixed'] and not detail.get('low_price_gap'):
                    fixed_var.set(str(detail['reference_price']))
                update_preview()

            def sync_current_price() -> None:
                product = choices.get(product_var.get())
                if product is None:
                    messagebox.showerror("刷新价格", "请先从交易行道具查询结果中选定商品",
                                         parent=editor)
                    return
                config_id, name, money_type = product
                if config_id <= 0 or money_type <= 0:
                    messagebox.showerror("刷新价格", "商品信息不完整，请重新查询", parent=editor)
                    return
                self._resell_price_query_context = {
                    "editor": editor, "window": window,
                    "config_id": int(config_id), "money_type": int(money_type),
                    "name": str(name), "accept": accept_reference,
                    "fill_fixed": mode_var.get() == "手动填写",
                    "sync_button": sync_btn,
                }
                sync_btn.config(state="disabled", text="查询中…")
                try:
                    self.session.query_resell_price(
                        config_id=int(config_id), money_type=int(money_type), name=str(name))
                except Exception as exc:
                    self._resell_price_query_context = None
                    sync_btn.config(state="normal", text="刷新明细")
                    messagebox.showerror("刷新价格", str(exc), parent=editor)

            sync_btn.config(command=sync_current_price)
            for variable in (product_var, mode_var, ratio_var, min_list_count_var,
                             fixed_var, target_var, remaining_var):
                variable.trace_add("write", update_preview)
            mode_var.trace_add("write", sync_fixed_visibility)
            sync_fixed_visibility()
            update_preview()

            def commit() -> None:
                try:
                    rule = normalize_resell_rule(values_for_normalize())
                    if existing:
                        index = next(i for i, value in enumerate(self._resell_rules)
                                     if value["rule_id"] == existing["rule_id"])
                        self._resell_rules[index] = rule
                    else:
                        if any(value["config_id"] == rule["config_id"]
                               and value["money_type"] == rule["money_type"]
                               for value in self._resell_rules):
                            raise ValueError("该商品已经在转卖配置中")
                        self._resell_rules.append(rule)
                    save_current()
                except Exception as exc:
                    messagebox.showerror("低吸高抛配置", str(exc), parent=editor)
                    return
                editor.destroy()

            action_row = ttk.Frame(content)
            action_row.grid(row=preview_row + 1, column=0, columnspan=2,
                            sticky="e", pady=(8, 0))
            ttk.Button(action_row, text="取消", command=editor.destroy).pack(side="right")
            ttk.Button(action_row, text="保存", command=commit).pack(side="right", padx=(0, 8))
            _center_dialog(editor, window)
            editor.deiconify()
            editor.grab_set()

        def selected_index() -> int | None:
            selected = rows.curselection()
            return int(selected[0]) if selected else None

        def add() -> None:
            edit_rule(seed=initial_item)

        def edit() -> None:
            index = selected_index()
            if index is not None:
                edit_rule(dict(self._resell_rules[index]))

        def delete() -> None:
            index = selected_index()
            if index is None:
                return
            if self._resell_rules[index].get("pending_listing"):
                messagebox.showerror("低吸高抛配置", "该规则有待确认上架结果，请先右键该规则核对并清除待确认记录。",
                                     parent=window)
                return
            del self._resell_rules[index]
            save_current()

        def clear_pending() -> None:
            index = selected_index()
            if index is None or not self._resell_rules[index].get("pending_listing"):
                return
            if not messagebox.askyesno(
                    "核对上架结果",
                    "请先在游戏中确认该物品是否已上架。清除后若实际上架失败，规则可能下一次再次提交。"
                    "\n\n已完成核对并清除待确认状态？", parent=window):
                return
            rule = self._resell_rules[index]
            try:
                save_resell_pending_listing(TRADING_RESELL_SETTINGS_PATH, rule["rule_id"], None)
            except (OSError, RuntimeError, ValueError) as exc:
                messagebox.showerror("核对上架结果", f"未能清除待确认记录：{exc}", parent=window)
                return
            rule["pending_listing"] = None
            self._resell_summary_var.set(self._resell_summary_text())
            refresh(index)

        context_menu = tk.Menu(window, tearoff=False)
        context_menu.add_command(label="核对后清除待确认", command=clear_pending)

        def open_context_menu(event: Any) -> str:
            index = rows.nearest(event.y)
            if index < 0:
                return "break"
            rows.selection_clear(0, tk.END)
            rows.selection_set(index)
            rows.activate(index)
            pending = bool(self._resell_rules[index].get("pending_listing"))
            context_menu.entryconfigure(0, state="normal" if pending else "disabled")
            context_menu.tk_popup(event.x_root, event.y_root)
            return "break"

        rows.bind("<Button-3>", open_context_menu)
        window.bind("<<ResellRulesChanged>>", lambda _event: refresh(), add="+")

        def move(offset: int) -> None:
            index = selected_index()
            target = index + offset if index is not None else -1
            if index is None or not 0 <= target < len(self._resell_rules):
                return
            self._resell_rules[index], self._resell_rules[target] = (
                self._resell_rules[target], self._resell_rules[index])
            save_current()
            refresh(target)

        ttk.Button(buttons, text="新增", command=add).pack(side="left")
        ttk.Button(buttons, text="编辑", command=edit).pack(side="left", padx=4)
        ttk.Button(buttons, text="删除", command=delete).pack(side="left")
        ttk.Button(buttons, text="上移", command=lambda: move(-1)).pack(side="left", padx=(12, 4))
        ttk.Button(buttons, text="下移", command=lambda: move(1)).pack(side="left")
        ttk.Button(buttons, text="关闭", command=window.destroy).pack(side="right")
        window.protocol("WM_DELETE_WINDOW", window.destroy)
        window.bind("<Destroy>", lambda event: setattr(self, "_resell_config_window", None)
                    if event.widget is window else None)
        window.bind("<Destroy>", lambda event: setattr(self, "_resell_config_status_var", None)
                    if event.widget is window else None, add="+")
        refresh()
        _center_dialog(window, self)
        window.deiconify()
        if initial_item is not None:
            edit_rule(seed=initial_item)

    def _toggle_trading_resell(self) -> None:
        if self._resell_enabled:
            self.session.stop_trading_resell()
            self._resell_status_var.set("低吸高抛正在停止…")
            self._resell_toggle_btn.config(text="正在关闭…", state="disabled")
            return
        if self._resell_config_window is not None and self._resell_config_window.winfo_exists():
            messagebox.showinfo("低吸高抛", "请先保存并关闭转卖配置，再开启低吸高抛。")
            return
        if not self._resell_rules:
            messagebox.showerror("低吸高抛", "请先配置至少一件要转卖的商品。")
            return
        lines = []
        for rule in self._resell_rules:
            price = (f"明细最低挂单价 × {rule['price_ratio']:g}%" if rule["price_mode"] == "market"
                     else f"手动单价 {rule['fixed_price']}")
            target = "不限" if rule["target_count"] == -1 else str(rule["target_count"])
            remaining = "不限" if rule["remaining_count"] == -1 else str(rule["remaining_count"])
            lines.append(f"{rule['kind']} {rule['name']}：{price}，起挂≥{rule['min_list_count']}，"
                         f"目标 {target}，剩余 {remaining}")
        warning = ("启动后会请求批量提取当前交易行挂单，并按每日任务的邮件领取流程收取未领取附件；"
                   "之后只上架配置匹配、且背包变化能确认的物品。上架请求结果不明时会停止并保留待确认记录，不自动重试。\n\n")
        if not messagebox.askyesno("开启低吸高抛", warning + "\n".join(lines) + "\n\n是否开启？", parent=self):
            return
        try:
            save_resell_rules(TRADING_RESELL_SETTINGS_PATH, self._resell_rules)
            self.session.start_trading_resell(self._resell_rules, progress_path=TRADING_RESELL_SETTINGS_PATH)
        except Exception as exc:
            messagebox.showerror("低吸高抛", str(exc), parent=self)
            return
        self._set_resell_state(True, "准备中")

    def _update_takeout_button(self) -> None:
        if hasattr(self, "_common_takeout_btn"):
            can_takeout = (self._phase == SessionPhase.READY and not self._trading_busy
                           and not self._resell_enabled and not self._delist_running)
            self._common_takeout_btn.config(state="normal" if can_takeout else "disabled")

    def _takeout_all_once(self) -> None:
        try:
            self.session.trading_takeout_all()
        except Exception as exc:
            self._common_takeout_status_var.set(str(exc))
            return
        self._common_takeout_status_var.set("正在批量提取交易行物品…")
        self._set_trading_busy(True)

    def _delist_all_once(self) -> None:
        if self._resell_enabled:
            messagebox.showinfo("全部下架", "低吸高抛正在运行，请先关闭后再执行全部下架。", parent=self)
            return
        if not messagebox.askyesno(
                "全部下架",
                "将下架并回收交易行中本人全部在售挂单，不会自动重新上架。\n\n是否继续？",
                parent=self):
            return
        try:
            self.session.start_trading_delist_all()
        except Exception as exc:
            messagebox.showerror("全部下架", str(exc), parent=self)
            return
        self._set_delist_state(True)

    def _set_delist_state(self, enabled: bool) -> None:
        if not hasattr(self, "_common_delist_btn"):
            return
        self._delist_running = bool(enabled)
        self._update_takeout_button()
        self._resell_toggle_btn.config(state="disabled" if enabled else "normal")
        self._common_delist_btn.config(
            text="下架中…" if enabled else "全部下架",
            state="disabled" if enabled or self._resell_enabled else "normal")

    def _set_resell_state(self, enabled: bool, text: str = "") -> None:
        self._resell_enabled = enabled
        self._update_takeout_button()
        self._resell_toggle_btn.config(text="关闭低吸高抛" if enabled else "开启低吸高抛",
                                       state="disabled" if self._delist_running else "normal")
        self._resell_config_btn.config(state="disabled" if enabled else "normal")
        if hasattr(self, "_common_delist_btn"):
            self._common_delist_btn.config(
                state="disabled" if enabled or getattr(self, "_delist_running", False) else "normal")
        if enabled:
            label = str(text or "运行中").strip() or "运行中"
            if len(label) > 14:
                label = label[:13] + "…"
            self._resell_status_var.set(label)
            self._resell_progress.grid()
            try:
                self._resell_progress.configure(mode="indeterminate")
                self._resell_progress.start(15)
            except tk.TclError:
                pass
        else:
            self._resell_status_var.set(f"转卖配置：{len(self._resell_rules)} 条")
            try:
                self._resell_progress.stop()
            except tk.TclError:
                pass
            self._resell_progress.configure(mode="determinate")
            self._set_task_progress(self._resell_progress, self._resell_rules)
            self._resell_progress.grid()
        self._resell_summary_var.set(self._resell_summary_text())
        self._update_trading_task_tab()

    def _sweep_summary_text(self) -> str:
        rules = getattr(self, "_sweep_rules", [])
        remaining_map = getattr(self, "_sweep_remaining_to_submit", {})
        targets = sum(row["target_count"] for row in rules if row["target_count"] != -1)
        remaining = sum(
            remaining_map.get(index, row.get("remaining_count", row["target_count"]))
            for index, row in enumerate(rules) if row["target_count"] != -1)
        unlimited = sum(row["target_count"] == -1 for row in rules)
        unknown = len(getattr(self, "_sweep_unknown_results", ()))
        pieces = [f"{len(rules)} 条规则", f"计划 {targets} 件", f"剩余 {remaining} 件"]
        if unlimited:
            pieces.append(f"{unlimited} 条不限量")
        if unknown:
            pieces.append(f"{unknown} 条结果待确认")
        return " · ".join(pieces)

    def _resell_summary_text(self) -> str:
        rules = getattr(self, "_resell_rules", [])
        targets = sum(row["target_count"] for row in rules if row["target_count"] != -1)
        remaining = sum(row["remaining_count"] for row in rules if row["target_count"] != -1)
        unlimited = sum(row["target_count"] == -1 for row in rules)
        pieces = [f"{len(rules)} 条规则", f"计划 {targets} 件", f"剩余 {remaining} 件"]
        if unlimited:
            pieces.append(f"{unlimited} 条不限量")
        pending = sum(bool(row.get("pending_listing")) for row in rules)
        if pending:
            pieces.append(f"{pending} 条待确认")
        stats = getattr(self, "_resell_sales_stats", None) or {}
        sold_count = int(stats.get("item_count") or 0)
        income_total = int(stats.get("income_total") or 0)
        if sold_count or income_total:
            pieces.append(f"已售 {sold_count} 件 · 通宝 {income_total}")
        return " · ".join(pieces)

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

    def _update_trading_task_tab(self) -> None:
        tabs = getattr(self, "_trading_tabs", None)
        page = getattr(self, "_trading_task_page", None)
        if tabs is None or page is None:
            return
        sweep = "开" if getattr(self, "_sweep_enabled", False) else "关"
        resell = "开" if getattr(self, "_resell_enabled", False) else "关"
        try:
            tabs.tab(page, text=f"交易行任务（扫货{sweep} / 转卖{resell}）")
        except tk.TclError:
            pass

    def _do_trading_buy(self) -> None:
        if self._trading_busy:
            return
        selected = self._trading_tree.selection()
        row = self._trading_tree_map.get(selected[0]) if selected else None
        if not row:
            messagebox.showerror("交易行购买", "请先选择商品")
            return
        row = dict(row)
        is_equip = getattr(self, "_trading_result_is_equip", False)
        dialog = tk.Toplevel(self)
        dialog.title("购买商品")
        dialog.transient(self)
        dialog.resizable(False, False)
        dialog.withdraw()
        content = ttk.Frame(dialog, padding=12)
        content.grid(sticky="nsew")
        ttk.Label(content, text=f"商品：{row.get('name') or '未知商品'}").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        ttk.Label(content, text=f"当前单价：{row.get('price') or '--'}").grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 6))
        count_var = tk.StringVar(dialog, value="1")
        limit_var = tk.StringVar(dialog, value=str(row.get("price") or ""))
        if not is_equip:
            ttk.Label(content, text="购买数量").grid(row=2, column=0, sticky="w", pady=4)
            ttk.Entry(content, textvariable=count_var, width=15).grid(row=2, column=1, sticky="ew", padx=(10, 0), pady=4)
        else:
            ttk.Label(content, text="装备购买数量：1 件").grid(row=2, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Label(content, text="单价上限").grid(row=3, column=0, sticky="w", pady=4)
        ttk.Entry(content, textvariable=limit_var, width=15).grid(row=3, column=1, sticky="ew", padx=(10, 0), pady=4)
        total_var = tk.StringVar(dialog)
        def update_total(*_args: Any) -> None:
            try:
                count = 1 if is_equip else int(count_var.get())
                limit = int(limit_var.get())
                total = str(count * limit) if 1 <= count <= 0x7fffffff and 1 <= limit <= 0x7fffffff else "--"
            except ValueError:
                total = "--"
            total_var.set(f"最高总额：{total}")
        count_var.trace_add("write", update_total)
        limit_var.trace_add("write", update_total)
        update_total()
        ttk.Label(content, textvariable=total_var).grid(row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(content, text="提交后将显示购买回执中的实际成交数量。", style="Muted.TLabel").grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(6, 4))

        def submit() -> None:
            if self._trading_busy:
                messagebox.showerror("交易行购买", "另一笔手动交易行操作正在执行，请稍后再试", parent=dialog)
                return
            try:
                count = 1 if is_equip else int(count_var.get())
                limit = int(limit_var.get())
                if not 1 <= count <= 0x7fffffff or not 1 <= limit <= 0x7fffffff:
                    raise ValueError("数量和单价上限必须是有效的正整数")
            except ValueError as exc:
                messagebox.showerror("交易行购买", str(exc), parent=dialog)
                return
            try:
                self.session.trading_buy(row, is_equip=is_equip, count=count, price_limit=limit)
            except Exception as exc:
                messagebox.showerror("交易行购买", str(exc), parent=dialog)
                return
            dialog.destroy()
            self._set_trading_busy(True, "交易行：正在后台提交购买请求…")

        buttons = ttk.Frame(content)
        buttons.grid(row=6, column=0, columnspan=2, sticky="e", pady=(8, 0))
        ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="提交购买", command=submit).pack(side="left")
        _center_dialog(dialog, self)
        dialog.deiconify()
        dialog.grab_set()

    def _clear_trading_results(self) -> None:
        self._trading_rows = []
        children = self._trading_tree.get_children()
        if children:
            self._trading_tree.delete(*children)
        self._trading_tree_map.clear()
        self._trading_total_page = 0

    def _render_trading_result(self, detail: dict[str, Any]) -> None:
        rows = [row for row in (detail.get("listings") or []) if isinstance(row, dict)]
        self._trading_rows = rows
        self._trading_result_is_equip = bool(detail.get("is_equip"))
        self._trading_result_conditions = self._trading_pending_conditions
        self._trading_result_keyword = self._trading_pending_keyword
        self._trading_page = int(detail.get("page") or 1)
        self._trading_total_page = int(detail.get("total_page") or 0)
        self._trading_single_page_per_grade = bool(detail.get("single_page_per_grade"))
        pages_read = int(detail.get("pages_read") or 1)
        self._trading_pages_read = pages_read
        if pages_read > 1:
            extra = (
                f"（已达单次上限，仅前 {pages_read} 页）"
                if self._trading_total_page > pages_read
                else ""
            )
            self._trading_status_var.set(
                f"交易行：已读取 {pages_read}/{self._trading_total_page} 页，"
                f"共 {len(rows)} 条{extra}"
            )
        self._apply_trading_filter()

    def _price_cap(self) -> int | None:
        text = str(self._trading_price_var.get() or "").strip()
        if not text:
            return None
        try:
            value = int(text)
        except ValueError:
            return None
        return value if value >= 0 else None

    def _apply_trading_filter(self) -> None:
        rows = list(self._trading_rows)
        cap = self._price_cap()
        if cap is not None:
            rows = [row for row in rows if int(row.get("price") or 0) <= cap]
        if self._trading_below_avg_var.get():
            rows = [
                row
                for row in rows
                if int(row.get("average_price") or 0) > 0
                and int(row.get("price") or 0) <= int(row.get("average_price") or 0)
            ]
        rows.sort(key=lambda row: (int(row.get("price") or 0), -int(row.get("count") or 0)))
        children = self._trading_tree.get_children()
        if children:
            self._trading_tree.delete(*children)
        self._trading_tree_map.clear()
        now_ms = int(time.time() * 1000)
        for row in rows:
            price = int(row.get("price") or 0)
            max_price = int(row.get("max_price") or 0)
            price_text: Any = f"{price}~{max_price}" if max_price > price > 0 else price
            name = str(row.get("name") or f"配置{row.get('config_id') or '?'}")
            if self._trading_result_is_equip and row.get("sealed") is True:
                name = f"{name}（封）"
            iid = self._trading_tree.insert(
                "",
                tk.END,
                values=(
                    name,
                    "、".join(row.get("attributes") or ()) if row.get("attributes_readable") else "--",
                    price_text,
                    int(row.get("count") or 0),
                    int(row.get("average_price") or 0) or "--",
                    format_remaining(int(row.get("expire_time") or 0), now_ms=now_ms),
                    str(row.get("quality_name") or row.get("quality") or ""),
                ),
            )
            self._trading_tree_map[iid] = row
        prices = [int(row.get("price") or 0) for row in rows if int(row.get("price") or 0) > 0]
        minimum = min(prices) if prices else None
        if getattr(self, "_trading_single_page_per_grade", False):
            shown = f"各品级第 {self._trading_page} 页，共查询 {self._trading_pages_read} 个品级"
        elif self._trading_pages_read > 1:
            shown = f"已读取 {self._trading_pages_read}/{self._trading_total_page} 页"
        else:
            shown = f"第 {self._trading_page}/{self._trading_total_page or '?'} 页"
        self._trading_status_var.set(
            f"交易行：{self._trading_result_conditions}；共 {len(self._trading_rows)} 条 → 筛选后 {len(rows)} 条，"
            f"最低单价 {minimum if minimum is not None else '--'}（{shown}）"
        )

    def _select_cheapest_trading(self) -> None:
        rows = [row for row in self._trading_rows if int(row.get("price") or 0) > 0]
        if not rows:
            messagebox.showinfo("交易行", "当前没有可用的查询结果")
            return
        best = min(
            rows,
            key=lambda row: (int(row.get("price") or 0), -int(row.get("count") or 0)),
        )
        self._trading_price_var.set(str(int(best.get("price") or 0)))
        self._apply_trading_filter()
        for iid, row in self._trading_tree_map.items():
            if int(row.get("record_id") or 0) == int(best.get("record_id") or 0):
                self._trading_tree.selection_set(iid)
                self._trading_tree.see(iid)
                break
        self._trading_status_var.set(
            "交易行：最低单价 {}，物品 {}，剩余 {} 条".format(
                int(best.get("price") or 0),
                best.get("name") or f"配置{best.get('config_id')}",
                len(self._trading_tree_map),
            )
        )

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
                    elif kind == "sweep_log":
                        stamp = time.strftime("%H:%M:%S")
                        self._sweep_log_records.append(f"[{stamp}] {payload}")
                        self._sweep_log_list.delete(0, tk.END)
                        for line in self._sweep_log_records:
                            self._sweep_log_list.insert(tk.END, line)
                        self._sweep_log_list.see(tk.END)
                    elif kind == "task_log" and isinstance(payload, dict):
                        stamp = time.strftime("%H:%M:%S")
                        self._task_log_records.append(f"[{stamp}] {payload.get('tag', '任务')}：{payload.get('message', '')}")
                        self._task_log_list.delete(0, tk.END)
                        for line in self._task_log_records:
                            self._task_log_list.insert(tk.END, line)
                        self._task_log_list.see(tk.END)
                    elif kind == "walk_status":
                        self.bigmap_set_status(str(payload))
                    elif kind == "sweep_state" and isinstance(payload, dict):
                        self._set_sweep_state(bool(payload.get("enabled")))
                    elif kind == "resell_state" and isinstance(payload, dict):
                        self._set_resell_state(bool(payload.get("enabled")), str(payload.get("text") or ""))
                    elif kind == "delist_state" and isinstance(payload, dict):
                        self._set_delist_state(bool(payload.get("enabled")))
                    elif kind == "resell_sales" and isinstance(payload, dict):
                        self._resell_sales_stats = payload
                        self._resell_summary_var.set(self._resell_summary_text())
                    elif kind == "resell_progress" and isinstance(payload, dict):
                        for rule in self._resell_rules:
                            if rule["rule_id"] == payload.get("rule_id"):
                                rule["remaining_count"] = int(payload.get("remaining_count", rule["remaining_count"]))
                                rule["pending_listing"] = None
                                break
                        self._resell_summary_var.set(self._resell_summary_text())
                        self._set_task_progress(self._resell_progress, self._resell_rules)
                    elif kind == "resell_pending" and isinstance(payload, dict):
                        for rule in self._resell_rules:
                            if rule["rule_id"] == payload.get("rule_id"):
                                rule["pending_listing"] = payload.get("pending_listing")
                                break
                        self._resell_summary_var.set(self._resell_summary_text())
                        if self._resell_config_window is not None and self._resell_config_window.winfo_exists():
                            self._resell_config_window.event_generate("<<ResellRulesChanged>>")
                    elif kind == "sweep_round" and isinstance(payload, dict):
                        self._set_sweep_round(int(payload.get("round") or 0))
                    elif kind == "sweep_purchase" and isinstance(payload, dict):
                        self._set_sweep_latest_purchase(payload)
                    elif kind == "trading_purchase_history" and self._trading_purchase_window is not None:
                        if self._trading_purchase_window.winfo_exists():
                            self._refresh_trading_purchase_window()
                        else:
                            self._trading_purchase_window = self._refresh_trading_purchase_window = None
                    elif kind == "trading_resell_history" and self._trading_resell_window is not None:
                        if self._trading_resell_window.winfo_exists():
                            self._refresh_trading_resell_window()
                        else:
                            self._trading_resell_window = self._refresh_trading_resell_window = None
                    elif kind == "sweep_price" and isinstance(payload, dict):
                        for rule in self._sweep_rules:
                            if rule['rule_id'] == payload.get('rule_id'):
                                rule['price_limit'] = int(payload['price_limit'])
                                break
                        if self._sweep_refresh_config is not None:
                            self._sweep_refresh_config()
                    elif kind == "sweep_progress" and isinstance(payload, dict):
                        index = int(payload["index"])
                        if 0 <= index < len(self._sweep_rules):
                            self._sweep_remaining_to_submit[index] = int(payload["remaining_to_submit"])
                            if not payload.get("unknown"):
                                self._sweep_rules[index]["remaining_count"] = int(payload["remaining_to_submit"])
                            if payload.get("unknown"):
                                self._sweep_unknown_results.add(index)
                            else:
                                self._sweep_unknown_results.discard(index)
                            if self._sweep_refresh_config is not None:
                                self._sweep_refresh_config()
                            self._sweep_summary_var.set(self._sweep_summary_text())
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
                        self._range_farm_enabled = False
                        self._farm_toggle_btn.config(text="开启挂机")
                        self._range_farm_btn.config(text="开启范围挂机")
                        reason = payload.get("reason", "副本运行")
                        self._farm_status_var.set(f"{reason}，挂机已停止")
                        self._range_farm_status_var.set(f"{reason}，范围挂机已停止")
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
        if getattr(self, "_sweep_enabled", False):
            labels.append("扫货中")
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
        trade_state = "normal" if usable and not self._trading_busy else "disabled"
        self._update_takeout_button()
        self._trading_search_btn.config(state=trade_state)
        self._trading_all_btn.config(state=trade_state)
        self._farm_toggle_btn.config(
            state="normal" if usable or self._farm_enabled else "disabled"
        )
        self._range_farm_btn.config(
            state="normal" if usable or self._range_farm_enabled else "disabled"
        )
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
        if action in ("交易行搜索", "交易行全页搜索"):
            self._set_trading_busy(False)
            detail = payload.get("detail")
            if ok and isinstance(detail, dict):
                if bool(detail.get("is_equip")) != (self._trading_kind_var.get() == "装备"):
                    self._clear_trading_results()
                    self._trading_status_var.set("交易行：类型已切换，请重新查询")
                else:
                    self._render_trading_result(detail)
            elif not ok:
                self._clear_trading_results()
                self._trading_status_var.set(f"交易行：{message or '查询失败'}")
        if action == "转卖现价查询":
            context = getattr(self, "_resell_price_query_context", None)
            if context is not None:
                self._resell_price_query_context = None
                editor = context.get("editor")
                if editor is not None and editor.winfo_exists():
                    context["sync_button"].config(state="normal", text="刷新明细")
                    detail = payload.get("detail")
                    if (ok and isinstance(detail, dict)
                            and int(detail.get("config_id") or 0) == context["config_id"]
                            and int(detail.get("money_type") or 0) == context["money_type"]
                            and str(detail.get("name") or "") == context["name"]):
                        price = int(detail.get("reference_price") or 0)
                        if price > 0:
                            context["accept"]({**detail, "fill_fixed": context["fill_fixed"]})
                    elif not ok and message:
                        messagebox.showerror("刷新价格", message, parent=editor)
        if action == "交易行购买":
            self._set_trading_busy(False, f"交易行：{message}")
        if action == "交易行批量提取":
            self._set_trading_busy(False)
            self._common_takeout_status_var.set(message)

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
