# -*- coding: utf-8 -*-
"""面板低级键盘钩子：仅当前台是目标游戏时拦截配置的按键。

钩子在独立线程安装并泵消息；前台不是游戏时按键正常透传。
Shift+W / Shift+T 仍作为游戏前台快捷操作保留。
"""
from __future__ import annotations

import logging
import ctypes
import ctypes.wintypes as wintypes
import threading
import time
from typing import Any, Callable

from memory.proc_inspect import PROCESS_NAMES

WH_KEYBOARD_LL = 13
HC_ACTION = 0
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_KEYUP = 0x0101
WM_SYSKEYUP = 0x0105
WM_QUIT = 0x0012
VK_DELETE = 0x2E
VK_F12 = 0x7B
VK_SHIFT = 0x10
VK_W = 0x57
VK_T = 0x54
VK_S = 0x53
VK_A = 0x41
VK_TAB = 0x09


class _KbdLlvHookStruct(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_ulonglong),
    ]


class _Msg(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]


def _call_next_hook(n_code: int, w_param: int, l_param: int) -> int:
    """Pass unhandled events to other low-level hooks using pointer-sized types."""
    user32 = ctypes.windll.user32
    call_next = user32.CallNextHookEx
    call_next.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    call_next.restype = ctypes.c_ssize_t
    return int(call_next(None, n_code, w_param, l_param))


def foreground_pid() -> int | None:
    """返回当前前台窗口所属 PID（窗口不存在时返回 None）。"""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value) or None
    except Exception:
        return None


def should_handle_hotkey(
    fg_pid: int | None,
    game_pids: object,
    *,
    is_game_fn: Callable[[int], bool] | None = None,
) -> tuple[bool, int | None]:
    """纯决策：前台 PID 是否为目标游戏，且应拦截游戏热键。

    供离线测试使用；钩子回调内调用，保持轻量。
    """
    if fg_pid is None or int(fg_pid) <= 0:
        return False, None
    fg_pid = int(fg_pid)
    known = {int(pid) for pid in (game_pids or ())}
    if fg_pid in known:
        return True, fg_pid
    if is_game_fn is not None:
        try:
            if bool(is_game_fn(fg_pid)):
                return True, fg_pid
        except Exception:
            return False, None
    return False, None


class KeyEdgeDetector:
    """按键沿检测：按住自动重复只返回一次按下。"""

    def __init__(self) -> None:
        self._down = False

    def feed(self, is_down: bool) -> bool:
        if is_down:
            if self._down:
                return False
            self._down = True
            return True
        self._down = False
        return False


class GameHotkeyHook:
    """后台 WH_KEYBOARD_LL 钩子；回调经事件泵线程派发。"""

    def __init__(
        self,
        *,
        on_toggle: Callable[[int], None] | None = None,
        on_forward: Callable[[int], None] | None = None,
        on_speed_toggle: Callable[[int], None] | None = None,
        on_range_farm_toggle: Callable[[int], None] | None = None,
        on_pk_toggle: Callable[[int], None] | None = None,
        on_pk_cycle: Callable[[int, bool], bool] | None = None,
        on_pk_cancel: Callable[[int], bool] | None = None,
        toggle_key: int = VK_DELETE,
        shortcuts_known_only: bool = False,
    ) -> None:
        self._on_pk_toggle = on_pk_toggle
        self._on_pk_cycle = on_pk_cycle
        self._on_pk_cancel = on_pk_cancel
        self._pk_edges = {VK_S: KeyEdgeDetector(), VK_TAB: KeyEdgeDetector()}
        self._pk_swallowed = set()
        self._on_toggle = on_toggle
        self._on_forward = on_forward
        self._on_speed_toggle = on_speed_toggle
        self._on_range_farm_toggle = on_range_farm_toggle
        self._toggle_key = toggle_key
        from app.core.hotkey_config import load
        self._bindings_lock = threading.RLock()
        self._bindings = load(toggle_key)
        self._pressed = set()
        self._passthrough_pressed = set()
        self._shortcuts_known_only = shortcuts_known_only
        self._hook: int | None = None
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._stop = threading.Event()
        self._proc: Any = None
        self._del_edge = KeyEdgeDetector()
        self._game_pids: set[int] = set()
        self._pids_lock = threading.RLock()
        self._pid_ttl: dict[int, tuple[bool, float]] = {}

    def set_bindings(self, bindings: dict[str, str]) -> None:
        from app.core.hotkey_config import validate
        validated = validate(bindings)
        with self._bindings_lock:
            self._bindings = validated

    def bindings(self) -> dict[str, str]:
        with self._bindings_lock:
            return dict(self._bindings)

    # ── 外部接口 ──────────────────────────────────────────────

    def refresh_game_pids(self, pids: object) -> None:
        with self._pids_lock:
            self._game_pids = {int(pid) for pid in (pids or ())}

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="xyjz-del-hook", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread_id = self._thread_id
        if thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def installed(self) -> bool:
        """钩子是否已成功安装（供启动日志与诊断使用）。"""
        return self._hook is not None

    def game_pids_snapshot(self) -> set[int]:
        with self._pids_lock:
            return set(self._game_pids)

    # ── 内部 ──────────────────────────────────────────────────

    def _run(self) -> None:
        self._thread_id = threading.get_ident()
        user32 = ctypes.windll.user32
        hook_proc = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
        )
        proc = hook_proc(self._low_level_proc)
        self._proc = proc  # 必须持有引用，防止回调被回收
        # WH_KEYBOARD_LL 的回调在本进程动态内存，hmod 必须传 NULL：
        # 传 GetModuleHandleW(None) 会被 Windows 按模块范围校验，返回 126 安装失败。
        user32.SetWindowsHookExW.restype = ctypes.c_ssize_t
        user32.SetWindowsHookExW.argtypes = [
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        user32.UnhookWindowsHookEx.restype = ctypes.c_bool
        user32.UnhookWindowsHookEx.argtypes = [ctypes.c_ssize_t]
        hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, proc, None, 0)
        if not hook:
            try:
                from app.core.logging import disk_log

                code = int(ctypes.get_last_error() or 0)
                disk_log("快捷键钩子", f"SetWindowsHookExW 失败 error={code}", level=logging.ERROR)
            except Exception:
                pass
            return
        self._hook = int(hook)
        try:
            from app.core.logging import disk_log

            disk_log("快捷键钩子", f"WH_KEYBOARD_LL 已安装（{'F12' if self._toggle_key == VK_F12 else 'DEL'}）")
        except Exception:
            pass
        try:
            message = _Msg()
            while not self._stop.is_set():
                result = user32.GetMessageW(ctypes.byref(message), None, 0, 0)
                if result in (0, -1):
                    break
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))
        finally:
            user32.UnhookWindowsHookEx(self._hook)
            self._hook = None

    def _low_level_proc(
        self, n_code: int, w_param: int, l_param: int
    ) -> int:
        try:
            if n_code == HC_ACTION and w_param in (
                WM_KEYDOWN, WM_SYSKEYDOWN, WM_KEYUP, WM_SYSKEYUP
            ):
                struct = ctypes.cast(l_param, ctypes.POINTER(_KbdLlvHookStruct)).contents
                vk = int(struct.vkCode)
                down = w_param in (WM_KEYDOWN, WM_SYSKEYDOWN)
                if not down:
                    self._passthrough_pressed.discard(vk)
                    if vk in self._pressed:
                        self._pressed.discard(vk)
                        return 1
                    return _call_next_hook(n_code, w_param, l_param)
                if vk in self._pressed:
                    return 1
                if vk in self._passthrough_pressed:
                    return _call_next_hook(n_code, w_param, l_param)
                from app.core.hotkey_config import parse
                with self._bindings_lock:
                    bindings = dict(self._bindings)
                possible = [(action, parse(value)) for action, value in bindings.items()]
                if not any(key == vk for _, (key, _) in possible):
                    return _call_next_hook(n_code, w_param, l_param)
                user32 = ctypes.windll.user32
                mods = tuple(name for name, code in (("CTRL", 0x11), ("ALT", 0x12), ("SHIFT", VK_SHIFT))
                             if user32.GetAsyncKeyState(code) & 0x8000)
                action = next((name for name, combo in possible if combo == (vk, mods)), None)
                if action is None:
                    return _call_next_hook(n_code, w_param, l_param)
                can_discover = action == "panel" or (
                    not self._shortcuts_known_only and action != "range_farm"
                )
                should, pid = should_handle_hotkey(
                    foreground_pid(), self.game_pids_snapshot(),
                    is_game_fn=self._is_game_pid if can_discover else None,
                )
                if not should or pid is None:
                    return _call_next_hook(n_code, w_param, l_param)
                callbacks = {"panel": self._on_toggle, "forward": self._on_forward,
                             "speed": self._on_speed_toggle, "pk_toggle": self._on_pk_toggle,
                             "range_farm": self._on_range_farm_toggle}
                if action in ("pk_list", "pk_free"):
                    handled = bool(self._on_pk_cycle and self._on_pk_cycle(pid, action == "pk_free"))
                elif action == "pk_cancel":
                    # Esc 不拦截游戏按键：顺手取消锁人选中，按键照常传给游戏。
                    if self._on_pk_cancel:
                        self._on_pk_cancel(pid)
                    self._passthrough_pressed.add(vk)
                    handled = False
                else:
                    callback = callbacks.get(action)
                    handled = callback is not None
                    if callback:
                        callback(pid)
                if handled:
                    self._pressed.add(vk)
                    return 1
            return _call_next_hook(n_code, w_param, l_param)
        except Exception:
            try:
                return _call_next_hook(n_code, w_param, l_param)
            except Exception:
                return 0

    def _is_game_pid(self, pid: int) -> bool:
        with self._pids_lock:
            if pid in self._game_pids:
                return True
        now = time.monotonic()
        cached = self._pid_ttl.get(pid)
        if cached is not None and now - cached[1] < 2.0:
            return cached[0]
        try:
            import psutil

            name = str(psutil.Process(pid).name() or "").lower()
            matched = name in {item.lower() for item in PROCESS_NAMES} or "侠义九州" in name
        except Exception:
            matched = False
        self._pid_ttl[pid] = (matched, now)
        return matched
