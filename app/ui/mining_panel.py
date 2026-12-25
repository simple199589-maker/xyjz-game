"""任务下的野矿配置页。"""
import tkinter as tk
from tkinter import ttk, messagebox

from tools.mining_catalog import mineral_categories, load_settings, save_settings


class MiningPanelMixin:
    def _build_mining_card(self, parent):
        settings = load_settings(float(self._line_interval_var.get() or 120))
        self._mining_active = self._mining_pending = False
        self._mining_names = {}
        self._mining_widgets = []
        self._mining_line_auto = tk.BooleanVar(value=settings["line_auto"])
        self._mining_interval = tk.StringVar(value=f"{settings['interval_min']:g}")
        self._mining_line_max = tk.StringVar(value=str(settings["line_max"]))
        self._mining_status = tk.StringVar(value="未开启")
        self._mining_stats = tk.StringVar(value="采集完成 0 · 被占 0 · 空点 0 · 寻路失败 0")
        parent.columnconfigure(0, weight=1)
        categories = mineral_categories()
        card = ttk.LabelFrame(parent, text="选择矿物品类", padding=8)
        card.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        for column, advanced in enumerate((False, True)):
            group = ttk.LabelFrame(card, text="高级矿" if advanced else "普通矿", padding=6)
            group.grid(row=0, column=column, sticky="nsew", padx=(0, 10))
            card.columnconfigure(column, weight=1)
            for index, name in enumerate(n for n in categories if n.startswith("高级") == advanced):
                var = tk.BooleanVar(value=name in settings["names"])
                self._mining_names[name] = var
                widget = ttk.Checkbutton(group, text=name, variable=var, command=self._save_mining)
                widget.grid(row=index // 3, column=index % 3, sticky="w", padx=6, pady=3)
                self._mining_widgets.append(widget)
        buttons = ttk.Frame(parent)
        buttons.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        for label, value in (("全选", True), ("全不选", False)):
            widget = ttk.Button(buttons, text=label, command=lambda v=value: self._select_mining(v))
            widget.pack(side="left", padx=(0, 6))
            self._mining_widgets.append(widget)
        line = ttk.LabelFrame(parent, text="线路", padding=8)
        line.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        check = ttk.Checkbutton(line, text="自动换线", variable=self._mining_line_auto, command=self._save_mining)
        check.pack(side="left")
        ttk.Label(line, text="每").pack(side="left", padx=(12, 4))
        entry = ttk.Entry(line, textvariable=self._mining_interval, width=7)
        entry.pack(side="left")
        entry.bind("<FocusOut>", lambda _e: self._save_mining())
        ttk.Label(line, text="分钟，最大线路").pack(side="left", padx=(4, 2))
        line_max_entry = ttk.Entry(line, textvariable=self._mining_line_max, width=5)
        line_max_entry.pack(side="left")
        line_max_entry.bind("<FocusOut>", lambda _e: self._save_mining())
        ttk.Label(line, text="（5～720 分钟，2～999 线）；当前这次挖完再切").pack(side="left", padx=4)
        self._mining_widgets.extend((check, entry, line_max_entry))
        self._mining_button = ttk.Button(parent, text="开启野矿", command=self._toggle_mining)
        self._mining_button.grid(row=3, column=0, sticky="w", pady=6)
        ttk.Label(parent, textvariable=self._mining_status, wraplength=650).grid(row=4, column=0, sticky="w", pady=6)
        ttk.Label(parent, textvariable=self._mining_stats).grid(row=5, column=0, sticky="w", pady=4)
        ttk.Label(parent, text="只巡当前地图；有人正在挖就跳过。挂机开启「遇矿挖矿」时按这里勾选的品类挖空闲矿。沿用挂机已开启的出售、修理、复活和反击设置。",
                  style="Muted.TLabel", wraplength=650).grid(row=6, column=0, sticky="w", pady=6)

    def _save_mining(self, *, required=False):
        try:
            return save_settings(tuple(name for name, var in self._mining_names.items() if var.get()),
                                 self._mining_line_auto.get(), float(self._mining_interval.get()),
                                 self._mining_line_max.get())
        except (OSError, ValueError, TypeError) as exc:
            if required:
                raise ValueError(f"野矿设置未保存：{exc}") from exc
            self._mining_status.set(f"野矿设置未保存：{exc}")
            return None

    def _select_mining(self, enabled):
        for var in self._mining_names.values():
            var.set(enabled)
        self._save_mining()

    def _mining_controls(self, running):
        for widget in self._mining_widgets:
            widget.configure(state="disabled" if running else "normal")
        self._mining_button.configure(text="停止野矿" if running else "开启野矿")

    def _toggle_mining(self):
        try:
            if self._mining_active or self._mining_pending:
                self.session.stop_mining()
                self._mining_pending = False
                return
            settings = self._save_mining(required=True)
            if not settings["names"]:
                raise ValueError("请至少选择一种矿物")
            self.session.start_mining(**settings)
            self._mining_pending = True
            self._mining_controls(True)
            self._mining_status.set("正在检查采矿能力…")
        except (RuntimeError, ValueError, OSError) as exc:
            messagebox.showerror("野矿", str(exc), parent=self)

    def _mining_event(self, data):
        self._mining_active = bool(data.get("active"))
        self._mining_pending = False
        self._mining_controls(self._mining_active)
        target = data.get("target") or {}
        pos = target.get("position")
        destination = f" · {target.get('name', '')} ({pos[0]:.1f}, {pos[2]:.1f})" if pos else ""
        self._mining_status.set(f"地图 {data.get('map_id') or '--'} · {data.get('line') or '--'} 线 · "
                               f"{data.get('stage', '')}{destination}：{data.get('message', '')}")
        self._mining_stats.set(f"采集完成 {data.get('completed', 0)} · 被占 {data.get('occupied', 0)} · "
                              f"空点 {data.get('empty', 0)} · 寻路失败 {data.get('path_failed', 0)}")

    def _mining_result(self, payload):
        if payload.get("action") == "开启野矿":
            self._mining_pending = False
            if not payload.get("ok"):
                self._mining_active = False
                self._mining_controls(False)
                self._mining_status.set(str(payload.get("message") or "野矿启动失败"))
