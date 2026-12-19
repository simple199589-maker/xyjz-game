# -*- coding: utf-8 -*-
"""WH_MOUSE_LL 全局鼠标钩子：检测目标游戏上的双击并回报屏幕坐标。

仅当前台是目标游戏且满足开关条件时拦截；回调经事件泵线程派发，
UI 相关操作应投递到 Tk 主线程（参照 keys.py 的 F12Hook 用法）。
"""
from __future__ import annotations

import logging
import ctypes
import ctypes.wintypes as wintypes
import threading
import time
from typing import Any, Callable

from memory.proc_inspect import PROCESS_NAMES

WH_MOUSE_LL = 14
HC_ACTION = 0
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_MOUSEMOVE = 0x0200
WM_QUIT = 0x0012
_DOUBLE_CLICK_MS = 500
_DOUBLE_CLICK_PX = 8
MAX_CLICK_COUNT = 3


class _MsLlHookStruct(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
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


def _configure_next_hook(user32: Any) -> None:
    # LRESULT, WPARAM 和 LPARAM 均为指针宽度；ctypes 默认 int 会截断 64 位地址。
    user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t, ctypes.c_void_p]
    user32.CallNextHookEx.restype = ctypes.c_ssize_t


def _call_next_hook(hook: int, n_code: int, w_param: int, l_param: int) -> int:
    """按指针宽度传参调用 CallNextHookEx；每次调用都设置，避免被其它绑定重置后溢出。"""
    try:
        call_next = ctypes.windll.user32.CallNextHookEx
        call_next.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t, ctypes.c_void_p]
        call_next.restype = ctypes.c_ssize_t
        mask = (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1
        return int(call_next(hook or None, int(n_code),
                             int(w_param) & mask, int(l_param) & mask))
    except Exception:
        return 0


class MouseDoubleClickHook:
    """后台 WH_MOUSE_LL 钩子；目标游戏上的连击（2/3 击）回调屏幕坐标。

    面板的「双击飞行」和「双击寻路」互斥：钩子统一上报连击次数，
    由宿主按当前模式决定第 2 击飞行还是第 3 击寻路。
    """

    def __init__(
        self,
        *,
        on_double_click: Callable[[int, int, int], None] | None = None,
        on_click: Callable[[int, int, int, int], None] | None = None,
        on_right_click: Callable[[int], None] | None = None,
    ) -> None:
        self._on_double_click = on_double_click
        self._on_click = on_click
        self._on_right_click = on_right_click
        self._hook: int | None = None
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._stop = threading.Event()
        self._proc: Any = None
        self._game_pids: set[int] = set()
        self._pids_lock = threading.RLock()
        self._pid_ttl: dict[int, tuple[bool, float]] = {}
        self._last_down: tuple[float, int, int] | None = None
        self._pressed: tuple[int, int] | None = None
        self._clicks: list[tuple[float, int, int]] = []

    # ── 外部接口 ──────────────────────────────────────────────

    def refresh_game_pids(self, pids: object) -> None:
        with self._pids_lock:
            self._game_pids = {int(pid) for pid in (pids or ())}

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="xyjz-mouse-hook", daemon=True)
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
        return self._hook is not None

    # ── 内部 ──────────────────────────────────────────────────

    def _run(self) -> None:
        self._thread_id = threading.get_ident()
        user32 = ctypes.windll.user32
        _configure_next_hook(user32)
        hook_proc = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
        )
        proc = hook_proc(self._low_level_proc)
        self._proc = proc
        user32.SetWindowsHookExW.restype = ctypes.c_ssize_t
        user32.SetWindowsHookExW.argtypes = [
            ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
        ]
        user32.UnhookWindowsHookEx.restype = ctypes.c_bool
        user32.UnhookWindowsHookEx.argtypes = [ctypes.c_ssize_t]
        hook = user32.SetWindowsHookExW(WH_MOUSE_LL, proc, None, 0)
        if not hook:
            try:
                from app.core.logging import disk_log

                code = int(ctypes.get_last_error() or 0)
                disk_log("双击钩子", f"SetWindowsHookExW(WH_MOUSE_LL) 失败 error={code}", level=logging.ERROR)
            except Exception:
                pass
            return
        self._hook = int(hook)
        try:
            from app.core.logging import disk_log

            disk_log("双击钩子", "WH_MOUSE_LL 已安装")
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

    def _low_level_proc(self, n_code: int, w_param: int, l_param: int) -> int:
        try:
            if n_code == HC_ACTION and w_param in (WM_MOUSEMOVE, WM_LBUTTONUP) and self._pressed:
                point = ctypes.cast(l_param, ctypes.POINTER(_MsLlHookStruct)).contents.pt
                if abs(int(point.x) - self._pressed[0]) > _DOUBLE_CLICK_PX or abs(int(point.y) - self._pressed[1]) > _DOUBLE_CLICK_PX:
                    self._last_down = None
                if w_param == WM_LBUTTONUP:
                    self._pressed = None
            if n_code == HC_ACTION and w_param == WM_RBUTTONDOWN:
                # 右键抢操作：玩家自己接管移动时立刻停掉自动寻路。
                fg = foreground_pid()
                if self._is_target(fg) and self._on_right_click is not None:
                    try:
                        self._on_right_click(fg)
                    except Exception:
                        pass
            if n_code == HC_ACTION and w_param == WM_LBUTTONDOWN:
                struct = ctypes.cast(l_param, ctypes.POINTER(_MsLlHookStruct)).contents
                sx, sy = int(struct.pt.x), int(struct.pt.y)
                fg = foreground_pid()
                if not self._is_target(fg):
                    self._last_down = None
                    self._clicks = []
                    return _call_next_hook(self._hook or 0, n_code, w_param, l_param)
                now = time.monotonic()
                self._pressed = (sx, sy)
                # 只保留 500ms 内、同一位置的连续点击，用于区分二击/三击。
                self._clicks = [
                    item for item in self._clicks
                    if (now - item[0]) * 1000 <= _DOUBLE_CLICK_MS
                    and abs(sx - item[1]) <= _DOUBLE_CLICK_PX
                    and abs(sy - item[2]) <= _DOUBLE_CLICK_PX
                ]
                self._clicks.append((now, sx, sy))
                count = len(self._clicks)
                if count == 2 or count >= MAX_CLICK_COUNT:
                    if count >= MAX_CLICK_COUNT:
                        self._clicks = []
                    multi = self._on_click
                    if multi is not None:
                        try:
                            multi(fg, sx, sy, count)
                        except Exception:
                            pass
                    elif count == 2:
                        single = self._on_double_click
                        if single is not None:
                            try:
                                single(fg, sx, sy)
                            except Exception:
                                pass
        except Exception:
            pass
        return _call_next_hook(self._hook or 0, n_code, w_param, l_param)

    def _is_target(self, pid: int | None) -> bool:
        if pid is None or int(pid) <= 0:
            return False
        pid = int(pid)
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
