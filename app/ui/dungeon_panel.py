"""副本页只编排已有飞行点，不维护飞行点坐标。"""
from __future__ import annotations

import threading
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any

from app.core.dungeon import (
    default_point_ids, dungeon_catalog, flight_points, load_routes, save_route,
)


class DungeonPanelMixin:
    def _build_dungeon_card(self, parent: tk.Misc) -> None:
        self._dungeon_active = False
        self._dungeon_index = -1
        self._dungeon_pending = False
        self._dungeon_profiles = {f"{r['name']}（{r['map_id']}）": r for r in dungeon_catalog()}
        self._dungeon_choice = tk.StringVar(value=next(iter(self._dungeon_profiles)))
        self._dungeon_speed_enabled = tk.BooleanVar(value=False)
        self._dungeon_auto_exit = tk.BooleanVar(value=False)
        self._dungeon_mapwide_gate = tk.BooleanVar(value=False)
        self._dungeon_radius = tk.StringVar(value="25")
        self._dungeon_status = tk.StringVar(value="未开启")
        self._dungeon_ticket = tk.StringVar(value="门票：读取中…")
        self._dungeon_ticket_pending = False
        self._dungeon_ids: list[str] = []
        self._dungeon_display_order: list[str] = []
        self._dungeon_points: dict[str, dict[str, Any]] = {}
        self._dungeon_edit_widgets: list[Any] = []

        header = ttk.Frame(parent)
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        ttk.Label(header, text="副本").pack(side="left")
        self._dungeon_combo = ttk.Combobox(header, textvariable=self._dungeon_choice,
                                          values=list(self._dungeon_profiles), state="readonly", width=24)
        self._dungeon_combo.pack(side="left", padx=(5, 10))
        self._dungeon_combo.bind("<<ComboboxSelected>>", self._dungeon_load)
        auto = ttk.Checkbutton(header, text="开启加速", variable=self._dungeon_speed_enabled)
        auto.pack(side="left")
        mapwide = ttk.Checkbutton(header, text="地图找门",
                                  variable=self._dungeon_mapwide_gate)
        mapwide.pack(side="left", padx=(6, 0))
        auto_exit = ttk.Checkbutton(header, text="清完自动退本", variable=self._dungeon_auto_exit)
        auto_exit.pack(side="left", padx=(6, 0))
        ttk.Label(header, text="清怪范围(米)").pack(side="left", padx=(12, 4))
        radius = ttk.Entry(header, textvariable=self._dungeon_radius, width=5)
        radius.pack(side="left")
        self._dungeon_edit_widgets.extend((auto, mapwide, auto_exit, radius))
        self._dungeon_start_btn = ttk.Button(header, text="开启", command=self._dungeon_toggle, width=8)
        self._dungeon_start_btn.pack(side="right")

        controls = ttk.Frame(parent, padding=(8, 0))
        controls.grid(row=1, column=1, sticky="ns")
        for label, command in (("勾选 / 取消", self._dungeon_toggle_point),
                               ("上移", lambda: self._dungeon_move(-1)),
                               ("下移", lambda: self._dungeon_move(1)),
                               ("刷新飞行点", self._dungeon_refresh), ("保存编排", self._dungeon_save)):
            button = ttk.Button(controls, text=label, command=command, width=11)
            button.pack(pady=3)
            self._dungeon_edit_widgets.append(button)

        ordered = ttk.LabelFrame(parent, text="副本点位（勾选参与，上下调整顺序）", padding=6)
        ordered.grid(row=1, column=0, sticky="nsew")
        ordered.columnconfigure(0, weight=1)
        ordered.rowconfigure(0, weight=1)
        self._dungeon_order = ttk.Treeview(ordered, columns=("enabled", "order", "name"), show="headings",
                                         height=6, selectmode="browse")
        self._dungeon_order.heading("enabled", text="参与")
        self._dungeon_order.heading("order", text="顺序")
        self._dungeon_order.heading("name", text="飞行点")
        self._dungeon_order.column("enabled", width=50, stretch=False, anchor="center")
        self._dungeon_order.column("order", width=45, stretch=False)
        self._dungeon_order.column("name", width=180)
        self._dungeon_order.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(ordered, command=self._dungeon_order.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self._dungeon_order.config(yscrollcommand=scroll.set)
        self._dungeon_order.bind("<Button-1>", self._dungeon_point_click)
        self._dungeon_order.bind("<space>", self._dungeon_point_space)

        ttk.Label(parent, textvariable=self._dungeon_status, wraplength=680).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(8, 3))
        ttk.Label(parent, textvariable=self._dungeon_ticket, wraplength=680).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(0, 3))
        ttk.Label(parent, text="点位与坐标在「飞行点」维护；名称含 BOSS 或首领的点按 BOSS 战处理，请勾选并排在小怪点后。\n"
                  "自动寻找入口；开启加速后，进本使用「速度调节」的目标速度，出本恢复原速。\n"
                  "挂机或副本开启时，自动记录本图发现的绿门、蓝门；副本同时采集普通怪点。\n"
                  "勾选「地图找门」时，优先检查固定入口坐标和已记录的刷新点，再按碰撞网格寻找。\n"
                  "勾选自动退本时，编排全部清完且游戏剩余怪物连续确认为 0 才退本；副本始终保持开启，手动关闭才结束。\n"
                  "自动副本共用挂机页的保障设置：获得装备后按保留规则出售，装备耐久达到阈值时使用金锤修理。",
                  style="Muted.TLabel", wraplength=680).grid(row=4, column=0, columnspan=2, sticky="w")
        self._dungeon_load()
        self._dungeon_ticket_refresh()

    def _dungeon_profile(self) -> dict[str, Any]:
        return self._dungeon_profiles[self._dungeon_choice.get()]

    def _dungeon_load(self, _event: Any = None) -> None:
        self._dungeon_ticket.set("门票：读取中…")
        try:
            map_id = self._dungeon_profile()["map_id"]
            points = flight_points(map_id)
            saved = load_routes().get(str(map_id), {})
            default_ids = default_point_ids(
                points,
                include_unclassified=bool(self._dungeon_profile().get("include_unclassified_points")),
            )
            self._dungeon_ids = list(saved.get("point_ids", default_ids))
            self._dungeon_display_order = list(dict.fromkeys(saved.get("display_order", self._dungeon_ids)))
            self._dungeon_speed_enabled.set(bool(saved.get("speed_enabled", False)))
            self._dungeon_auto_exit.set(bool(saved.get("auto_exit", False)))
            self._dungeon_mapwide_gate.set(bool(saved.get("mapwide_gate", False)))
            self._dungeon_radius.set(str(saved.get("radius", 25)))
            self._dungeon_refresh()
            if self._dungeon_profile().get("rush_entry"):
                self._dungeon_status.set("点击“抢进”自动进入；进场后停止自动控制，由你手动操作")
            self._dungeon_controls()
        except Exception as exc:
            self._dungeon_status.set(f"编排读取失败：{exc}")

    def _dungeon_ticket_refresh(self) -> None:
        if not self._dungeon_ticket_pending:
            profile = dict(self._dungeon_profile())
            session = self.session
            self._dungeon_ticket_pending = True

            def read() -> None:
                from app.core.dungeon import ticket_items, read_ticket_counts
                try:
                    items = ticket_items(profile)
                    counts = read_ticket_counts(session, tuple(items)) if items else None
                    payload = {"map_id": profile["map_id"], "items": items, "counts": counts}
                except Exception:
                    payload = {"map_id": profile["map_id"], "error": True}
                session.events.put(("dungeon_ticket", payload))

            threading.Thread(target=read, name="dungeon-ticket", daemon=True).start()
        self.after(3000, self._dungeon_ticket_refresh)

    def _dungeon_ticket_event(self, payload: dict[str, Any]) -> None:
        self._dungeon_ticket_pending = False
        if payload.get("map_id") != self._dungeon_profile()["map_id"]:
            return
        if payload.get("error"):
            self._dungeon_ticket.set("门票：读取失败，稍后重试")
            return
        items = payload.get("items") or {}
        counts = payload.get("counts")
        if not items:
            self._dungeon_ticket.set("门票：未识别，请检查客户端配置")
        elif counts is None:
            self._dungeon_ticket.set("门票：" + "、".join(items.values()) + "（数量待读取）")
        else:
            self._dungeon_ticket.set("门票：" + "、".join(
                f"{name} {counts.get(item_id, 0)} 张" for item_id, name in items.items()))

    def _dungeon_refresh(self) -> None:
        if self._dungeon_active or self._dungeon_pending:
            return
        try:
            points = flight_points(self._dungeon_profile()["map_id"])
            self._dungeon_points = {str(p["point_id"]): p for p in points}
            self._dungeon_display_order = list(dict.fromkeys(
                self._dungeon_display_order + self._dungeon_ids + list(self._dungeon_points)))
            self._dungeon_display_order = [p for p in self._dungeon_display_order
                                           if p in self._dungeon_points or p in self._dungeon_ids]
            self._dungeon_ids = [p for p in self._dungeon_display_order if p in self._dungeon_ids]
            self._dungeon_render_order()
            self._dungeon_status.set(f"飞行点 {len(points)} 个，已编排 {len(self._dungeon_ids)} 个点位")
        except Exception as exc:
            self._dungeon_status.set(f"飞行点读取失败：{exc}")

    def _dungeon_render_order(self, selected: str = "") -> None:
        tree = self._dungeon_order
        if tree.get_children():
            tree.delete(*tree.get_children())
        enabled = {point_id: index + 1 for index, point_id in enumerate(self._dungeon_ids)}
        point_ids = self._dungeon_display_order
        for point_id in point_ids:
            name = self._dungeon_points.get(point_id, {}).get("name", "[飞行点已删除，请取消勾选]")
            tree.insert("", "end", iid=point_id,
                        values=("☑" if point_id in enabled else "☐", enabled.get(point_id, "—"), name))
        if selected in point_ids:
            tree.selection_set(selected)
            tree.focus(selected)
            tree.see(selected)

    def _dungeon_point_click(self, event: Any) -> str | None:
        tree = self._dungeon_order
        point_id = tree.identify_row(event.y)
        if tree.identify_column(event.x) == "#1" and point_id:
            tree.selection_set(point_id)
            tree.focus(point_id)
            self._dungeon_toggle_point()
            return "break"
        return None

    def _dungeon_point_space(self, _event: Any) -> str:
        self._dungeon_toggle_point()
        return "break"

    def _dungeon_toggle_point(self) -> None:
        if self._dungeon_active or self._dungeon_pending:
            return
        selection = self._dungeon_order.selection()
        if not selection:
            return
        point_id = selection[0]
        if point_id in self._dungeon_ids:
            self._dungeon_ids.remove(point_id)
        elif point_id in self._dungeon_points:
            selected = set(self._dungeon_ids) | {point_id}
            self._dungeon_ids = [p for p in self._dungeon_display_order if p in selected]
        self._dungeon_render_order(point_id)
        self._dungeon_save()

    def _dungeon_move(self, delta: int) -> None:
        if self._dungeon_active or self._dungeon_pending:
            return
        selection = self._dungeon_order.selection()
        if not selection or selection[0] not in self._dungeon_ids:
            return
        index = self._dungeon_ids.index(selection[0])
        target = index + delta
        if 0 <= target < len(self._dungeon_ids):
            self._dungeon_ids[index], self._dungeon_ids[target] = self._dungeon_ids[target], self._dungeon_ids[index]
            positions = [i for i, point_id in enumerate(self._dungeon_display_order)
                         if point_id in self._dungeon_ids]
            for position, point_id in zip(positions, self._dungeon_ids):
                self._dungeon_display_order[position] = point_id
            self._dungeon_render_order(selection[0])
            self._dungeon_save()

    def _dungeon_save(self) -> bool:
        try:
            save_route(self._dungeon_profile()["map_id"], self._dungeon_ids,
                       auto_enter=True, speed_enabled=self._dungeon_speed_enabled.get(),
                       auto_exit=self._dungeon_auto_exit.get(),
                       radius=float(self._dungeon_radius.get()), display_order=self._dungeon_display_order,
                       mapwide_gate=self._dungeon_mapwide_gate.get())
            self._dungeon_status.set(f"已保存 {len(self._dungeon_ids)} 个点位的顺序")
            return True
        except Exception as exc:
            messagebox.showerror("副本编排", str(exc), parent=self)
            return False

    def _dungeon_toggle(self) -> None:
        try:
            if self._dungeon_active:
                self.session.stop_dungeon()
                self._dungeon_pending = "停止副本"
                self._dungeon_status.set("正在停止副本…")
                self._dungeon_controls()
            else:
                profile = self._dungeon_profile()
                if profile.get("rush_entry"):
                    self.session.start_dungeon(profile["map_id"], [], auto_enter=True,
                                               entry_only=True)
                    self._dungeon_pending = "抢进副本"
                    self._dungeon_status.set("正在抢进…")
                else:
                    if not self._dungeon_save():
                        return
                    self.session.start_dungeon(profile["map_id"], list(self._dungeon_ids),
                                               auto_enter=True,
                                               speed_target=self.speed_value() if self._dungeon_speed_enabled.get() else None,
                                               auto_exit=self._dungeon_auto_exit.get(),
                                               radius=float(self._dungeon_radius.get()),
                                               mapwide_gate=self._dungeon_mapwide_gate.get())
                    self._dungeon_pending = "开启副本"
                    self._dungeon_status.set("正在开启副本…")
                self._dungeon_controls()
        except Exception as exc:
            messagebox.showerror("副本", str(exc), parent=self)

    def _dungeon_controls(self) -> None:
        busy = self._dungeon_active or self._dungeon_pending
        rush_entry = self._dungeon_profile().get("rush_entry", False)
        self._dungeon_combo.config(state="disabled" if busy else "readonly")
        for widget in self._dungeon_edit_widgets:
            widget.config(state="disabled" if busy or rush_entry else "normal")
        self._dungeon_order.configure(selectmode="none" if rush_entry else "browse")
        if self._dungeon_active:
            label = "停止"
        elif self._dungeon_pending:
            label = "抢进中…" if self._dungeon_pending == "抢进副本" else "开启中…"
        else:
            label = "抢进" if rush_entry else "开启"
        self._dungeon_start_btn.config(text=label,
                                        state="disabled" if self._dungeon_pending else "normal")

    def _dungeon_event(self, payload: dict[str, Any]) -> None:
        was_active = self._dungeon_active
        self._dungeon_active = bool(payload["active"])
        self._dungeon_index = int(payload.get("index", -1))
        if not self._dungeon_active:
            self._dungeon_index = -1
        if ((self._dungeon_pending in ("开启副本", "抢进副本") and self._dungeon_active)
                or (self._dungeon_pending == "停止副本" and not self._dungeon_active)):
            self._dungeon_pending = False
        self._dungeon_status.set(str(payload["message"]))
        self._dungeon_controls()
        if was_active and not self._dungeon_active:
            # 微信开启的副本结束时，把这轮刷到的道具推过去。
            self._clawbot_push_loot(self._clawbot_loot_finish("dungeon"))
        index = int(payload.get("index", -1))
        if self._dungeon_active and 0 <= index < len(self._dungeon_ids):
            self._dungeon_order.selection_set(self._dungeon_ids[index])

    def _dungeon_result(self, payload: dict[str, Any]) -> None:
        action = payload.get("action")
        if action == self._dungeon_pending and (not payload.get("ok") or action == "停止副本"):
            self._dungeon_pending = False
            if not payload.get("ok"):
                self._dungeon_status.set(f"{action}失败：{payload.get('message', '')}")
            self._dungeon_controls()
