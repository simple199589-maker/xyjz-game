# -*- coding: utf-8 -*-
"""PK 名单选目标；仅操作已验证的场景玩家和目标组件。"""
from __future__ import annotations

import json
import math
import threading
import time

from tools.live_combat import is_player_unit


def candidates(rows, names, position, radius, *, free=False, nearest=False, exclude_address=0):
    result = []
    for row in rows:
        try:
            fields = json.loads(row.get("fields", "{}"))
            if not is_player_unit(fields):
                continue
            # 不能用 is_active 过滤：实测本地角色自己都是 active=False，
            # 真实玩家也会被一起过滤掉，锁人永远选不到人。
            if fields.get("is_dead") or fields.get("is_disposed"):
                continue
            name = str(row.get("name", ""))
            priority = 0 if free else next((i for i, token in enumerate(names) if token in name), None)
            if priority is None:
                continue
            target = fields["position"]
            distance = math.hypot(float(position[0]) - float(target[0]), float(position[2]) - float(target[2]))
            address = int(str(row["address"]), 0)
            if exclude_address and address == int(exclude_address):
                continue
            if math.isfinite(distance) and distance <= radius and address:
                result.append((priority, distance, int(fields["unit_id"]), address, name))
        except (ValueError, TypeError, KeyError, IndexError):
            continue
    # 名单顺序优先是默认；按 Tab 切换或自由切换时改成「最近优先」。
    if free or nearest:
        return sorted(result, key=lambda row: (row[1], row[0]))
    return sorted(result)


class PkAssist:
    def __init__(self, session):
        self.session = session
        self.enabled = False
        self.names = []
        self.radius = 30.0
        self._lock = threading.Lock()
        self._worker = None
        self._cycles = []
        self._free_target = 0
        self._wake = threading.Event()
        self._last_note = 0.0
        self._last_note_text = ""
        self._last_target_logged = 0
        self._dismissed = 0
        # Esc 清掉当前选中后保持清空，直到再次 Tab/Shift+Tab 或重新开启锁人。
        self._cleared = False
        self._epoch = 0
        self._select_lock = threading.Lock()

    def configure(self, enabled, names, radius):
        with self._lock:
            self.enabled = bool(enabled)
            self._cleared = False
            self._epoch += 1
            if not self.enabled:
                self._cycles.clear()
                self._free_target = 0
            self.names = [s.strip() for s in names.replace("，", ",").replace("；", ",").replace(";", ",").replace("\n", ",").split(",") if s.strip()]
            self.radius = float(radius)
            if self.enabled and (self._worker is None or not self._worker.is_alive()):
                self._worker = threading.Thread(target=self._run, daemon=True, name="pk-assist")
                self._worker.start()
            self._last_target_logged = 0
            self._dismissed = 0
            self._wake.set()

    def _note(self, text: str) -> None:
        """同一原因 30 秒最多记一次，避免锁人每 0.2 秒刷日志。"""
        now = time.monotonic()
        if text == self._last_note_text and now - self._last_note < 30.0:
            return
        self._last_note, self._last_note_text = now, text
        self.session._log("PK辅助", text)

    def cycle(self, *, free=False):
        with self._lock:
            self._dismissed = 0
            self._cleared = False
            self._epoch += 1
            self._cycles.append(bool(free))
            self._wake.set()

    def cancel(self, *, background=False):
        """Esc：清掉游戏里的选中光标并保持清空，直到再次 Tab/Shift+Tab 才重新锁定。"""
        with self._lock:
            self._epoch += 1
            self._cleared = True
            previous = self._last_target_logged
            self._cycles.clear()
            self._free_target = 0
            self._last_target_logged = 0
            self._dismissed = previous
            epoch = self._epoch
        if background:
            threading.Thread(target=self._finish_cancel, args=(epoch,), daemon=True,
                             name="pk-clear-target").start()
        else:
            self._finish_cancel(epoch)

    def _finish_cancel(self, epoch):
        # 和正在下发的选中串行：取消要落在最后一次选中之后，否则会被立刻选回去。
        try:
            with self._select_lock:
                with self._lock:
                    if epoch != self._epoch:
                        return
                target = self._clear_game_selection()
                with self._lock:
                    if target:
                        self._dismissed = target
            self.session._log("PK辅助", "已清掉当前选中，按 Tab 重新锁定")
        except Exception as exc:
            self.session._log("PK辅助", f"清除当前选中失败：{exc}")

    def _clear_game_selection(self) -> int:
        """通过游戏自身的方法清除光标及服务器锁定，不直接改目标指针。"""
        from tools.live_combat import find_select_component
        from tools.mail_object_reader import _read_ptr

        session = self.session
        pm = getattr(session, "_pm", None)
        bridge = getattr(session, "_bridge", None)
        scene = int(getattr(session, "_scene_address", 0) or 0)
        if pm is None or bridge is None or not scene:
            raise RuntimeError("角色场景尚未就绪")
        component = find_select_component(pm, scene)
        if not component:
            raise RuntimeError("未找到场景选中组件")
        target = int(_read_ptr(pm, component + 88) or 0)
        # 即使指针已为零也要清理：旧版直接写零可能留下光标和服务器锁定。
        bridge.clear_selection(component_address=component)
        return target

    def _run(self):
        from tools.live_combat import find_select_component
        from tools.mail_object_reader import _read_ptr
        while not self.session._stop.is_set():
            with self._lock:
                self._wake.clear()
                enabled = self.enabled
                cleared = self._cleared
                names, radius = list(self.names), self.radius
                cycle = self._cycles.pop(0) if self._cycles else None
                if self._cycles:
                    self._wake.set()
                free_target = self._free_target
                epoch = self._epoch
            if not enabled or cleared:
                # Esc 清掉选中后不再自动补选，等用户按 Tab/Shift+Tab 重新锁定。
                self._wake.wait(0.2)
                continue
            try:
                session = self.session
                if names and session._pm and session._bridge and session._position:
                    snapshot = session._read_farm_snapshot()
                    if snapshot:
                        scene = int(snapshot.scene_address or 0)
                        hero = int(_read_ptr(session._pm, scene + 104) or 0) if scene else 0
                        if cycle is True:
                            # Shift+Tab：自由切换附近任意玩家（最近的优先）。
                            choices = candidates(snapshot.entities, names, session._position,
                                                 radius, free=True, exclude_address=hero)
                        else:
                            # 锁人只锁名单内目标；Tab 也只在名单内切换。
                            choices = candidates(snapshot.entities, names, session._position,
                                                 radius, nearest=True, exclude_address=hero)
                        component = find_select_component(session._pm, snapshot.scene_address)
                        if not component:
                            self._note("未找到场景选中组件，无法锁人")
                        if component:
                            current = _read_ptr(session._pm, component + 88)
                            free_choices = candidates(snapshot.entities, names, session._position,
                                                      radius, free=True,
                                                      exclude_address=hero) if free_target and cycle is None else []
                            hold_free = (cycle is None and free_target == current
                                         and any(row[3] == current for row in free_choices))
                            choice = None
                            if cycle is False:
                                # Tab：没选中名单目标时锁最近的名单玩家，已在名单里就切下一个。
                                indexes = [i for i, row in enumerate(choices) if row[3] == current]
                                if choices:
                                    choice = (choices[(indexes[0] + 1) % len(choices)]
                                              if indexes else choices[0])
                            elif cycle is True:
                                # Shift+Tab：自由切换，切到下一个附近玩家并保持。
                                indexes = [i for i, row in enumerate(choices) if row[3] == current]
                                if choices:
                                    choice = (choices[(indexes[0] + 1) % len(choices)]
                                              if indexes else choices[0])
                            elif hold_free:
                                choice = None
                            elif not any(row[3] == current for row in choices):
                                # 当前是名单内目标就不动；否则锁名单里的第一个。
                                choice = choices[0] if choices else None
                            if choice is not None:
                                selected = False
                                with self._select_lock:
                                    with self._lock:
                                        still_enabled = (self.enabled and not self._cleared
                                                         and self._epoch == epoch
                                                         and names == self.names
                                                         and radius == self.radius)
                                    if still_enabled:
                                        session._bridge.select_unit(component_address=component,
                                                                    unit_address=choice[3],
                                                                    attack=False)
                                        selected = True
                                        with self._lock:
                                            self._free_target = choice[3] if cycle is True else 0
                                            if choice[3] != self._last_target_logged:
                                                self._last_target_logged = choice[3]
                                                session._log("PK辅助", f"已选中 {choice[4]}")
                                if not selected:
                                    self._wake.wait(0.2)
                                    continue
                            elif not choices and not hold_free and cycle is None:
                                if free_target:
                                    with self._lock:
                                        if self._free_target == free_target:
                                            self._free_target = 0
                                nearby = candidates(snapshot.entities, names, session._position,
                                                    radius, free=True, exclude_address=hero)
                                if nearby:
                                    shown = "、".join(row[4] for row in nearby[:5])
                                    self._note(f"名单内没有可锁目标，附近有：{shown}")
            except Exception as exc:
                self.session._log("PK辅助", f"锁人失败：{exc}")
            self._wake.wait(0.2)
