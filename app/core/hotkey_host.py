# -*- coding: utf-8 -*-
"""DEL 会话宿主：把低级钩子事件接到正式会话与功能面板。

- 同一 PID 只注入一次；再次按 DEL 切换该 PID 面板的显示/隐藏。
- 面板创建/销毁只能在 Tk 主线程：跨线程请求经 _main_queue 投递，
  AppShell 每 100ms drain_main() 消费。
- 游戏进程退出后自动清理会话、面板与缓存绑定。
"""
from __future__ import annotations

import logging
import queue
import threading
from typing import Any, Callable

from app.core.bigmap import BigMapMapping
from app.core.keys import GameHotkeyHook, VK_DELETE, VK_F12
from app.core.build_profile import is_source_runtime
from app.core.logging import disk_log, disk_log_exception
from app.core.session import FeatureSession, SessionRegistry
from app.core.winutil import compute_dock_position
from app.ui.panel import PANEL_HEIGHT, PANEL_WIDTH, FeaturePanel

_WATCH_INTERVAL = 2.0


class BigMapClickHandler:
    """大地图双击处理器：直接读游戏 UI 组件的视口与滚动偏移换算场景坐标。

    视口矩形、图片位置和滚动偏移来自当前场景地图内容组件，
    因此地图滚动后会换算到图片上正确的位置。
    """

    def __init__(self) -> None:
        self._busy = threading.Lock()

    def handle_double_click(self, session: FeatureSession, sx: int, sy: int) -> str | None:
        """换算并瞬移，返回给面板显示的结果文本（可在后台线程调用）。"""
        if not self._busy.acquire(blocking=False):
            return "正在处理上一次双击，已忽略"
        try:
            return self._convert_and_teleport(session, sx, sy)
        finally:
            self._busy.release()

    def handle_walk_click(self, session: FeatureSession, sx: int, sy: int) -> str | None:
        """双击寻路：换算地图坐标后交给寻路能力走过去（非瞬移）。"""
        if not self._busy.acquire(blocking=False):
            return "正在处理上一次地图点击，已忽略"
        try:
            converted = self._convert(session, sx, sy)
            if converted is None or isinstance(converted, str):
                return converted
            scene, map_id = converted
            try:
                session.walk_bigmap(scene, map_id)
            except Exception as exc:
                return f"寻路未提交：{exc}"
            return (f"开始双击寻路 → ({scene[0]:.1f}, {scene[2]:.1f})，"
                    "角色会沿客户端路线走过去")
        finally:
            self._busy.release()

    def _convert(self, session: FeatureSession, sx: int, sy: int):
        """换算屏幕点击为 (scene, map_id)；未命中返回 None，失败返回提示文本。"""
        reader = session.bigmap_reader()
        if reader is None:
            return "会话未就绪，无法读取大地图"
        viewport = reader.scene_map_viewport(allow_scan=False)
        if viewport is None:
            return reader.last_error or "大地图未就绪，请重新识别地图后重试"
        image = viewport.screen_to_image(sx, sy)
        if image is None:
            return None

        mapping_data = session.current_map_mapping(allow_scan=False)
        map_id = int(mapping_data.get("map_id") or 0)
        if not map_id:
            return "当前地图未识别，无法换算"
        try:
            mapping = BigMapMapping(
                ui_start=mapping_data["ui_map_position_start"],
                ui_end=mapping_data["ui_map_position_end"],
                scene_start=mapping_data["scene_position_start"],
                scene_end=mapping_data["scene_position_end"],
            )
        except KeyError:
            return "当前地图缺少 ui_map/scene 校准数据"
        scene = mapping.image_to_scene(image[0], image[1])
        if scene is None:
            return "地图图片坐标换算场景坐标失败"
        return scene, map_id

    def _convert_and_teleport(self, session: FeatureSession, sx: int, sy: int) -> str | None:
        converted = self._convert(session, sx, sy)
        if converted is None or isinstance(converted, str):
            return converted
        scene, map_id = converted
        try:
            session.teleport_bigmap(scene, map_id)
        except Exception as exc:
            return f"飞行未提交：{exc}"
        return f"已提交双击飞行 → ({scene[0]:.1f}, {scene[2]:.1f})，正在识别目标高度"


class HotkeySessionHost:
    """持有 DEL 钩子、会话注册表与面板集合；按游戏 PID 隔离。"""

    def __init__(
        self,
        root: Any,
        *,
        on_exit: Callable[[list[str]], None] | None = None,
        app_icon: str | None = None,
        version_label: str = "",
        on_check_updates: Callable[[], None] | None = None,
    ) -> None:
        self._root = root
        self._on_exit = on_exit
        self._app_icon = app_icon
        self._version_label = version_label
        self._on_check_updates = on_check_updates
        self._registry = SessionRegistry()
        self._panels: dict[int, FeaturePanel] = {}
        self._panels_lock = threading.RLock()
        self._closing = False
        self._hook = GameHotkeyHook(
            on_toggle=self._on_del_pressed,
            on_forward=self._on_forward_pressed,
            on_speed_toggle=self._on_speed_toggle_pressed,
            on_range_farm_toggle=self._on_range_farm_toggle_pressed,
            on_pk_toggle=self._on_pk_toggle_pressed,
            on_pk_cycle=self._on_pk_cycle_pressed,
            on_pk_cancel=self._on_pk_cancel_pressed,
            toggle_key=VK_F12 if is_source_runtime() else VK_DELETE,
            shortcuts_known_only=is_source_runtime(),
        )
        from app.core.mouse_click import MouseDoubleClickHook

        self._mouse_hook = MouseDoubleClickHook(
            on_double_click=self._on_bigmap_double_click,
            on_click=self._on_bigmap_click,
            on_right_click=self._on_game_right_click,
        )
        self._bigmap_handler = BigMapClickHandler()
        # 识别/预热与双击共用一把锁：识别没成功前不执行瞬移。
        self._bigmap_work = threading.Lock()
        self._watch_stop = threading.Event()
        self._watcher: threading.Thread | None = None
        self._main_queue: queue.Queue[Callable[[], None]] = queue.Queue()

    # ── 生命周期 ──────────────────────────────────────────────

    def start(self) -> None:
        self._hook.start()
        self._mouse_hook.start()
        self._watcher = threading.Thread(
            target=self._watch_loop, name="xyjz-session-watch", daemon=True
        )
        self._watcher.start()

    def stop(self) -> None:
        self._closing = True
        self._watch_stop.set()
        self._hook.stop()
        self._mouse_hook.stop()

    def drain_main(self) -> None:
        """Tk 主线程轮询：消费所有跨线程投递的 UI 任务。"""
        while True:
            try:
                fn = self._main_queue.get_nowait()
            except queue.Empty:
                return
            try:
                fn()
            except Exception as exc:
                disk_log_exception("主线程任务", exc)

    def _post_main(self, fn: Callable[[], None]) -> None:
        self._main_queue.put(fn)

    def session_count(self) -> int:
        return len(self._registry.all())

    # ── DEL 处理 ──────────────────────────────────────────────

    def _on_del_pressed(self, pid: int) -> None:
        """钩子线程回调；UI 操作投递到主线程。"""
        if self._closing:
            return
        self._post_main(lambda pid=pid: self._toggle_panel(pid))

    def _toggle_panel(self, pid: int) -> None:
        """首次 DEL 注入并显示；已有面板时切换显示/隐藏。"""
        panel = self._panels.get(pid)
        if panel is not None:
            try:
                exists = bool(panel.winfo_exists())
            except Exception:
                exists = False
            if exists:
                try:
                    visible = bool(panel.winfo_viewable())
                except Exception:
                    visible = False
                if visible:
                    panel.hide()
                else:
                    panel.show_panel()
                return
            with self._panels_lock:
                self._panels.pop(pid, None)
        self._ensure_panel(pid)

    def start_panel(
        self, pid: int, *, show: bool = False, range_farm: bool = False
    ) -> None:
        """Start a game session and create its panel with the requested visibility."""
        pid = int(pid)
        self._ensure_panel(pid, show=show)
        if not range_farm:
            return
        with self._panels_lock:
            panel = self._panels.get(pid)
        if panel is None:
            return
        if range_farm:
            panel.auto_start_range_farm()

    def account_status(self, pid: int) -> str:
        """Return the current script activity for the account list."""
        with self._panels_lock:
            panel = self._panels.get(int(pid))
        if panel is None:
            return "脚本未启动"
        try:
            if not panel.winfo_exists():
                return "脚本未启动"
            return panel.account_status()
        except Exception as exc:  # noqa: BLE001
            disk_log_exception("读取账号脚本状态", exc)
            return "状态读取失败"

    def _on_forward_pressed(self, pid: int) -> None:
        """游戏前台 Shift+W：向前传送。"""
        if self._closing:
            return
        self._post_main(lambda pid=pid: self._do_forward_shortcut(pid))

    def _on_speed_toggle_pressed(self, pid: int) -> None:
        """游戏前台 Shift+T：速度开关（开=应用档位，关=恢复原始）。"""
        if self._closing:
            return
        self._post_main(lambda pid=pid: self._do_speed_toggle_shortcut(pid))

    def _on_range_farm_toggle_pressed(self, pid: int) -> None:
        if not self._closing:
            self._post_main(lambda: self._toggle_range_farm(pid))

    def _toggle_range_farm(self, pid: int) -> None:
        panel = self._panels.get(pid)
        if not self._closing and panel is not None and panel.winfo_exists():
            panel.toggle_range_farm_shortcut()

    def _on_pk_toggle_pressed(self, pid: int) -> None:
        if not self._closing:
            self._post_main(lambda: self._toggle_pk(pid))

    def _toggle_pk(self, pid: int) -> None:
        panel = self._panels.get(pid)
        if panel is not None and panel.winfo_exists():
            panel.toggle_pk_lock()

    def _on_pk_cycle_pressed(self, pid: int, free: bool = False) -> bool:
        session = self._registry.get(pid)
        if self._closing or session is None or not session.pk_assist.enabled:
            return False
        session.pk_assist.cycle(free=free)
        return True

    def _on_pk_cancel_pressed(self, pid: int) -> bool:
        """Esc：立即停止补选，后台清掉当前目标，按键照常交给游戏。"""
        session = self._registry.get(pid)
        if self._closing or session is None:
            return False
        session.pk_assist.cancel(background=True)
        return True

    def _on_game_right_click(self, pid: int) -> None:
        """钩子线程回调：游戏内右键视为玩家接管，停止双击寻路。"""
        if self._closing:
            return
        self._post_main(lambda pid=pid: self._do_game_right_click(pid))

    def _do_game_right_click(self, pid: int) -> None:
        session = self._registry.get(pid)
        if session is None or not session.walking():
            return
        disk_log("双击寻路", f"PID {pid} 鼠标右键接管，停止寻路")
        session.stop_walk()

    def _on_bigmap_click(self, pid: int, sx: int, sy: int, count: int) -> None:
        """钩子线程回调：按面板模式区分双击飞行 / 双击寻路。"""
        if self._closing:
            return
        self._post_main(
            lambda pid=pid, sx=sx, sy=sy, count=count: self._do_bigmap_click(pid, sx, sy, count)
        )

    def _do_bigmap_click(self, pid: int, sx: int, sy: int, count: int) -> None:
        panel = self._panels.get(pid)
        if panel is None or not panel.winfo_exists():
            return
        mode = panel.bigmap_click_mode()
        if mode == "fly" and count == 2:
            self._do_bigmap_double_click(pid, sx, sy)
        elif mode == "walk" and count == 2:
            self._do_bigmap_walk_click(pid, sx, sy)

    def _do_bigmap_walk_click(self, pid: int, sx: int, sy: int) -> None:
        """双击寻路：主线程确认开关后转后台线程换算坐标并开始行走。"""
        session = self._registry.get(pid)
        panel = self._panels.get(pid)
        if session is None or panel is None or not panel.winfo_exists():
            return
        if not panel.walk_click_enabled():
            return
        disk_log("大地图双击寻路", f"PID {pid} 屏幕 ({sx}, {sy})")
        threading.Thread(
            target=self._run_bigmap_walk_click,
            args=(panel, session, sx, sy),
            name=f"xyjz-bigmap-walk-{pid}",
            daemon=True,
        ).start()

    def _run_bigmap_walk_click(
        self, panel: FeaturePanel, session: FeatureSession, sx: int, sy: int
    ) -> None:
        try:
            message = self._read_bigmap_walk_for_click(session, sx, sy)
        except Exception as exc:
            disk_log_exception("大地图双击寻路", exc)
            message = f"双击寻路处理失败：{exc}"
        else:
            if message is None:
                return
            disk_log("大地图双击寻路", message)
        self._post_main(lambda: self._set_bigmap_status(panel, message))

    def _read_bigmap_walk_for_click(
        self, session: FeatureSession, sx: int, sy: int
    ) -> str | None:
        if not self._bigmap_work.acquire(blocking=False):
            return "正在识别地图或处理上一次双击，请稍后重试"
        try:
            return self._bigmap_handler.handle_walk_click(session, sx, sy)
        finally:
            self._bigmap_work.release()

    def _on_bigmap_double_click(self, pid: int, sx: int, sy: int) -> None:
        """钩子线程回调：大地图双击瞬移。"""
        if self._closing:
            return
        self._post_main(lambda pid=pid, sx=sx, sy=sy: self._do_bigmap_double_click(pid, sx, sy))

    def _do_bigmap_double_click(self, pid: int, sx: int, sy: int) -> None:
        """主线程确认开关后转后台线程读内存，避免扫描组件时卡住面板。"""
        session = self._registry.get(pid)
        panel = self._panels.get(pid)
        if session is None or panel is None or not panel.winfo_exists():
            return
        if not panel.bigmap_enabled():
            return
        disk_log("大地图双击", f"PID {pid} 屏幕 ({sx}, {sy})")
        threading.Thread(
            target=self._run_bigmap_double_click,
            args=(panel, session, sx, sy),
            name=f"xyjz-bigmap-{pid}",
            daemon=True,
        ).start()

    def _run_bigmap_double_click(
        self, panel: FeaturePanel, session: FeatureSession, sx: int, sy: int
    ) -> None:
        try:
            message = self._read_bigmap_for_click(session, sx, sy)
        except Exception as exc:
            disk_log_exception("大地图双击", exc)
            message = f"大地图双击处理失败：{exc}"
        else:
            if message is None:
                return
            disk_log("大地图双击", message)
        self._post_main(lambda: self._set_bigmap_status(panel, message))

    @staticmethod
    def _record_bigmap_diagnostic(panel: FeaturePanel, message: str) -> None:
        if panel.winfo_exists():
            panel.bigmap_set_status(message)
            panel._on_result({"action": "地图点击诊断", "message": message, "ok": True})

    def _read_bigmap_for_click(self, session: FeatureSession, sx: int, sy: int) -> str | None:
        """读取当前可见的地图组件并处理命中的双击。"""
        if not self._bigmap_work.acquire(blocking=False):
            return "正在识别地图或处理上一次双击，请稍后重试"
        try:
            reader = session.bigmap_reader()
            if reader is None:
                return "会话未就绪，无法读取大地图"
            return self._bigmap_handler.handle_double_click(session, sx, sy)
        finally:
            self._bigmap_work.release()

    def _on_bigmap_toggle(self, pid: int, enabled: bool) -> None:
        """勾选“是否双击飞行”时自动预热一次。"""
        if enabled:
            self._start_bigmap_prewarm(pid)

    def _on_bigmap_refresh(self, pid: int) -> None:
        """面板点「重新识别地图」：清缓存后重新定位组件。"""
        self._start_bigmap_prewarm(pid, force=True)

    def _start_bigmap_prewarm(self, pid: int, *, force: bool = False) -> None:
        session = self._registry.get(pid)
        panel = self._panels.get(pid)
        if session is None or panel is None or not panel.winfo_exists():
            return
        if not self._bigmap_work.acquire(blocking=False):
            panel.bigmap_set_status("正在识别大地图组件…")
            return
        panel.bigmap_set_status("正在识别大地图组件…")
        try:
            threading.Thread(
                target=self._run_bigmap_prewarm,
                args=(panel, session, force),
                name=f"xyjz-bigmap-refresh-{pid}",
                daemon=True,
            ).start()
        except Exception:
            self._bigmap_work.release()
            raise

    def _run_bigmap_prewarm(
        self, panel: FeaturePanel, session: FeatureSession, force: bool
    ) -> None:
        message = "会话未就绪，无法读取大地图"
        try:
            reader = session.bigmap_reader()
            if reader is not None:
                if force:
                    reader.invalidate()
                viewport = reader.scene_map_viewport()
                if viewport is None:
                    message = reader.last_error or "未找到大地图组件"
                else:
                    message = (
                        f"大地图已就绪：{viewport.view_width:.0f}×{viewport.view_height:.0f}，"
                        f"滚动 ({viewport.scroll_x:.0f}, {viewport.scroll_y:.0f})"
                    )
        except Exception as exc:
            disk_log_exception("大地图识别", exc)
            message = f"识别失败：{exc}"
        finally:
            self._bigmap_work.release()
        disk_log("大地图识别", message)
        self._post_main(lambda: self._set_bigmap_status(panel, message))

    @staticmethod
    def _set_bigmap_status(panel: FeaturePanel, message: str) -> None:
        try:
            if panel.winfo_exists():
                panel.bigmap_set_status(message)
        except Exception:
            pass

    def _do_forward_shortcut(self, pid: int) -> None:
        session = self._registry.get(pid)
        if session is None:
            return
        distance = 5.0
        panel = self._panels.get(pid)
        if panel is not None:
            try:
                distance = float(panel.forward_distance())
            except Exception:
                pass
        try:
            session.teleport_forward(distance)
        except Exception as exc:
            disk_log("快捷键", f"PID {pid} Shift+W 向前传送失败：{exc}", level=logging.WARNING)

    def _do_speed_toggle_shortcut(self, pid: int) -> None:
        session = self._registry.get(pid)
        if session is None:
            return
        panel = self._panels.get(pid)
        try:
            snapshot = session.snapshot()
        except Exception as exc:
            disk_log("快捷键", f"PID {pid} 速度开关读取状态失败：{exc}", level=logging.WARNING)
            return
        try:
            if snapshot.speed_target is not None:
                session.reset_speed()
            else:
                value = 10.0
                if panel is not None:
                    try:
                        value = float(panel.speed_value())
                    except Exception:
                        pass
                session.set_speed(value)
        except Exception as exc:
            disk_log("快捷键", f"PID {pid} Shift+T 速度开关失败：{exc}", level=logging.WARNING)

    def _ensure_panel(self, pid: int, *, show: bool = True) -> None:
        """启动会话并创建面板；是否弹出由调用方决定。"""
        session = self._registry.get(pid)
        if session is None:
            session = self._registry.add(FeatureSession(pid))
            disk_log("注入", f"PID {pid} 首次注入并初始化")
            try:
                session.initialize()
            except Exception as exc:
                disk_log_exception("注入", exc)
        panel = self._panels.get(pid)
        if panel is None or not panel.winfo_exists():
            panel = FeaturePanel(
                self._root,
                session,
                on_exit=lambda pid=pid: self.exit_session(pid),
                on_reinitialize=lambda pid=pid: self._reinitialize(pid),
                on_bigmap_refresh=lambda pid=pid: self._on_bigmap_refresh(pid),
                on_bigmap_toggle=lambda enabled, pid=pid: self._on_bigmap_toggle(pid, enabled),
                hotkey_hook=self._hook,
                app_icon=self._app_icon,
                host=self,
                version_label=self._version_label,
                on_check_updates=self._on_check_updates,
                show=show,
            )
            with self._panels_lock:
                self._panels[pid] = panel
            x, y = compute_dock_position(PANEL_WIDTH, PANEL_HEIGHT, pid)
            panel.place_at(x, y)
        if show:
            panel.show_panel()
        pids = self._registry.pids()
        self._hook.refresh_game_pids(pids)
        self._mouse_hook.refresh_game_pids(pids)

    def _reinitialize(self, pid: int) -> None:
        session = self._registry.get(pid)
        if session is None:
            return
        disk_log("注入", f"PID {pid} 手动重新初始化")
        try:
            session.reinitialize()
        except Exception as exc:
            disk_log_exception("重新初始化", exc)

    # ── 游戏退出清理 ──────────────────────────────────────────

    def _watch_loop(self) -> None:
        while not self._watch_stop.is_set():
            self._watch_stop.wait(_WATCH_INTERVAL)
            if self._watch_stop.is_set():
                break
            try:
                self._sweep_dead_sessions()
            except Exception as exc:
                disk_log_exception("守护", exc)

    def _sweep_dead_sessions(self) -> None:
        import psutil

        for session in list(self._registry.all()):
            pid = session.pid
            try:
                alive = psutil.pid_exists(pid)
            except Exception:
                alive = False
            if alive:
                continue
            try:
                session.drop_address_cache()
                session.shutdown(reset=False)
            except Exception as exc:
                disk_log_exception("清理", exc)
            self._registry.remove(pid)
            with self._panels_lock:
                panel = self._panels.pop(pid, None)
            if panel is not None:
                self._post_main(panel.destroy)
            disk_log("退出", f"游戏 PID {pid} 已退出，会话已清理")
        pids = self._registry.pids()
        self._hook.refresh_game_pids(pids)
        self._mouse_hook.refresh_game_pids(pids)

    # ── 退出助手 ──────────────────────────────────────────────

    def exit_session(self, pid: int) -> None:
        """仅关闭当前游戏会话，保持宿主和其他游戏会话运行。"""
        session = self._registry.get(pid)
        if session is None:
            return
        failures = []
        try:
            failures = session.shutdown(reset=True)
        except Exception as exc:
            failures = [str(exc)]
            disk_log_exception("退出重置", exc)
        self._registry.remove(pid)
        with self._panels_lock:
            panel = self._panels.pop(pid, None)
        if panel is not None:
            panel.destroy()
        pids = self._registry.pids()
        self._hook.refresh_game_pids(pids)
        self._mouse_hook.refresh_game_pids(pids)
        for failure in failures:
            disk_log("退出重置", f"PID {pid}：{failure}", level=logging.WARNING)
        if failures:
            from tkinter import messagebox
            messagebox.showwarning("退出助手", "当前会话部分设置未能还原：\n" + "\n".join(failures), parent=self._root)

    def exit_all(self) -> None:
        """停止所有会话并汇报退出清理结果。"""
        self._closing = True
        self._watch_stop.set()
        failures: list[str] = []
        for session in list(self._registry.all()):
            try:
                failures.extend(session.shutdown(reset=True))
            except Exception as exc:
                failures.append(f"PID {session.pid}：{exc}")
                disk_log_exception("退出重置", exc)
        self._registry.clear()
        for failure in failures:
            disk_log("退出重置", failure, level=logging.WARNING)
        try:
            self.stop()
        except Exception as exc:
            failures.append(f"关闭助手后台服务失败：{exc}")
            disk_log_exception("退出", exc)
        self._post_main(lambda failures=failures: self._finish_exit(failures))

    def _finish_exit(self, failures: list[str]) -> None:
        """主线程：销毁面板并回调 AppShell 收尾。"""
        with self._panels_lock:
            panels = list(self._panels.values())
            self._panels.clear()
        for panel in panels:
            try:
                panel.destroy()
            except Exception as exc:
                failures.append(f"关闭功能面板失败：{exc}")
                disk_log_exception("退出", exc)
        on_exit = self._on_exit
        if on_exit is not None:
            try:
                on_exit(failures)
            except Exception:
                pass
