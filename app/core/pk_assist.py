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

    def configure(self, enabled, names, radius):
        with self._lock:
            self.enabled = bool(enabled)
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
            self._cycles.append(bool(free))
            self._wake.set()

    def cancel(self):
        """Esc：清掉游戏里的选中光标，只跳过这个目标，不暂停锁人。"""
        target = self._clear_game_selection()
        with self._lock:
            self._dismissed = target
            self._cycles.clear()
            self._free_target = 0
            self._last_target_logged = 0
        self.session._log("PK辅助", "已清掉当前选中，锁人继续")

    def _clear_game_selection(self) -> int:
        """把选中指针清零，返回被清掉的目标地址（没有选中时返回 0）。"""
        try:
            from tools.live_combat import find_select_component
            from tools.mail_object_reader import _read_ptr

            session = self.session
            pm = getattr(session, "_pm", None)
            scene = int(getattr(session, "_scene_address", 0) or 0)
            if pm is None or not scene:
                return 0
            component = find_select_component(pm, scene)
            if not component:
                return 0
            target = int(_read_ptr(pm, component + 88) or 0)
            if target:
                pm.write_bytes(component + 88, b"\0" * 8, 8)
            return target
        except Exception:  # noqa: BLE001 — 清选中失败不能影响锁人线程。
            return 0

    def _run(self):
        from tools.live_combat import find_select_component
        from tools.mail_object_reader import _read_ptr
        while not self.session._stop.is_set():
            with self._lock:
                self._wake.clear()
                enabled = self.enabled
                dismissed = self._dismissed
                names, radius = list(self.names), self.radius
                cycle = self._cycles.pop(0) if self._cycles else None
                if self._cycles:
                    self._wake.set()
                free_target = self._free_target
            if not enabled:
                self._wake.wait(0.2)
                continue
            try:
                session = self.session
                if names and session._pm and session._bridge and session._position:
                    snapshot = session._read_farm_snapshot()
                    if snapshot:
                        scene = int(snapshot.scene_address or 0)
                        hero = int(_read_ptr(session._pm, scene + 104) or 0) if scene else 0
                        choices = candidates(snapshot.entities, names, session._position,
                                             radius, free=cycle is True,
                                             nearest=cycle is False,
                                             exclude_address=hero)
                        # Esc 清掉的选中：只要人还在范围内就一直跳过，不重新锁他。
                        dismissed_active = False
                        if dismissed:
                            nearby_all = candidates(snapshot.entities, names, session._position,
                                                    radius, free=True, exclude_address=hero)
                            dismissed_active = any(row[3] == dismissed for row in nearby_all)
                            if dismissed_active:
                                choices = [row for row in choices if row[3] != dismissed]
                            else:
                                with self._lock:
                                    if self._dismissed == dismissed:
                                        self._dismissed = 0
                        free_choices = candidates(snapshot.entities, names, session._position,
                                                  radius, free=True,
                                                  exclude_address=hero) if free_target and cycle is None else []
                        component = find_select_component(session._pm, snapshot.scene_address)
                        if not component:
                            self._note("未找到场景选中组件，无法锁人")
                        if component:
                            current = _read_ptr(session._pm, component + 88)
                            hold_free = (cycle is None and free_target == current
                                         and any(row[3] == current for row in free_choices))
                            if hold_free:
                                choices = []
                            if not choices and not hold_free and cycle is None:
                                # 名单里暂时没人，就锁范围内最近的玩家，别站着不动。
                                choices = candidates(snapshot.entities, names, session._position,
                                                     radius, free=True, exclude_address=hero)
                                if dismissed_active:
                                    choices = [row for row in choices if row[3] != dismissed]
                                if choices:
                                    self._note(f"名单内暂无目标，改锁最近的 {choices[0][4]}")
                            if not choices:
                                if not hold_free:
                                    nearby = candidates(snapshot.entities, names, session._position,
                                                        radius, free=True, exclude_address=hero)
                                    if nearby:
                                        shown = "、".join(row[4] for row in nearby[:5])
                                        self._note(f"范围内没有可锁的玩家，附近有：{shown}")
                                self._wake.wait(0.2)
                                continue
                            indexes = [i for i, row in enumerate(choices) if row[3] == current]
                            if cycle is False:
                                # Tab：没选中名单目标时锁最近的，已在名单里就切下一个。
                                choice = (choices[(indexes[0] + 1) % len(choices)]
                                          if indexes else choices[0])
                            elif cycle is not None:
                                choice = choices[(indexes[0] + 1) % len(choices)] if indexes else choices[0]
                            elif indexes:
                                choice = None
                            else:
                                choice = choices[0]
                            if choice is not None:
                                with self._lock:
                                    still_enabled = self.enabled and names == self.names and radius == self.radius
                                if still_enabled:
                                    session._bridge.select_unit(component_address=component, unit_address=choice[3], attack=False)
                                    if choice[3] != self._last_target_logged:
                                        self._last_target_logged = choice[3]
                                        session._log("PK辅助", f"已选中 {choice[4]}")
                                    with self._lock:
                                        self._free_target = choice[3] if cycle is True else 0
            except Exception as exc:
                self.session._log("PK辅助", f"锁人失败：{exc}")
            self._wake.wait(0.2)
