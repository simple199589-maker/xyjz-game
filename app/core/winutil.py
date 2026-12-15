# -*- coding: utf-8 -*-
"""Windows 小工具：游戏窗口定位/停靠与单实例互斥。"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
from typing import Any

_MONITOR_DEFAULTTONEAREST = 2
_SPI_GETWORKAREA = 0x0030
_ERROR_ALREADY_EXISTS = 183


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def find_window_for_pid(pid: int) -> int:
    """返回指定 PID 的第一个可见主窗口句柄。"""
    user32 = ctypes.windll.user32
    found: list[int] = []

    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    @EnumWindowsProc
    def _callback(hwnd: int, _lparam: int) -> bool:
        current = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(current))
        if current.value == int(pid) and user32.IsWindowVisible(hwnd):
            found.append(int(hwnd))
            return False
        return True

    user32.EnumWindows(_callback, 0)
    return found[0] if found else 0


def set_window_title_for_pid(pid: int, title: str) -> bool:
    """Set the visible game window's title, returning whether it succeeded."""
    hwnd = find_window_for_pid(pid)
    if not hwnd:
        return False
    user32 = ctypes.windll.user32
    set_title = user32.SetWindowTextW
    set_title.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    set_title.restype = wintypes.BOOL
    return bool(set_title(hwnd, str(title)))


def window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    rect = wintypes.RECT()
    if not hwnd or not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    return (rect.left, rect.top, rect.right, rect.bottom)


def client_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    """返回窗口客户区在屏幕上的矩形 (left, top, right, bottom)。"""
    rect = wintypes.RECT()
    user32 = ctypes.windll.user32
    if not hwnd or not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    point = wintypes.POINT(0, 0)
    if not user32.ClientToScreen(hwnd, ctypes.byref(point)):
        return None
    return (point.x, point.y, point.x + rect.right, point.y + rect.bottom)


def _primary_work_area() -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    if ctypes.windll.user32.SystemParametersInfoW(
        _SPI_GETWORKAREA, 0, ctypes.byref(rect), 0
    ):
        return (rect.left, rect.top, rect.right, rect.bottom)
    return (0, 0, 1920, 1040)


def monitor_work_area_for_window(hwnd: int) -> tuple[int, int, int, int]:
    if not hwnd:
        return _primary_work_area()
    user32 = ctypes.windll.user32
    monitor = user32.MonitorFromWindow(hwnd, _MONITOR_DEFAULTTONEAREST)
    if not monitor:
        return _primary_work_area()
    info = _MonitorInfo()
    info.cbSize = ctypes.sizeof(_MonitorInfo)
    if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        return _primary_work_area()
    r = info.rcWork
    return (r.left, r.top, r.right, r.bottom)


def compute_dock_position(
    panel_width: int,
    panel_height: int,
    pid: int,
    *,
    gap: int = 8,
) -> tuple[int, int]:
    """默认停靠游戏窗口右侧；屏幕空间不足时放入游戏窗口内部右侧。"""
    hwnd = find_window_for_pid(pid)
    rect = window_rect(hwnd) if hwnd else None
    work = monitor_work_area_for_window(hwnd) if hwnd else _primary_work_area()
    work_left, work_top, work_right, work_bottom = work
    if rect is None:
        x = work_right - panel_width - gap
        y = work_top + gap
    else:
        left, top, right, bottom = rect
        x = right + gap
        y = top
        if x + panel_width > work_right:
            x = right - panel_width - gap
            y = top + gap
    x = max(work_left + gap, min(x, work_right - panel_width - gap))
    y = max(work_top + gap, min(y, work_bottom - panel_height - gap))
    return int(x), int(y)


def acquire_single_instance(name: str) -> int | None:
    """创建命名互斥体；已存在则返回 None（单实例门禁）。"""
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, str(name))
    if not handle:
        return None
    if kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return int(handle)


def release_single_instance(handle: Any) -> None:
    if handle:
        try:
            ctypes.windll.kernel32.CloseHandle(int(handle))
        except Exception:
            pass
