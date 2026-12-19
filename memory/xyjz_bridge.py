# -*- coding: utf-8 -*-
"""九州 x64 bridge client for read-only metadata and packet observation."""

from __future__ import annotations

import ctypes
import json
import math
import subprocess
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable
from tools import trading_diagnostics as trading_trace
from tools.trading_timeout import BidDispatchExpired, dispatch_lock, dispatch_remaining

BRIDGE_MAGIC = 0x5A4A5958
PROTOCOL_VERSION = 10
BUILD_ID = 2026121902
UI_CONTROL_BUILD = 2026121608
ROLL_BUILD = 2026121502
MINING_BUILD = 2026121901
CHAT_SEND_BUILD = 2026121002
TRADING_MAIN_QUERY_BUILD = 2026120806
DEAL_ACTION_BUILD = 2026121501
DEAL_PANEL_BUILD = 2026121902
BRIDGE_NAMESPACE = f"XYJZBridge_{BUILD_ID}"
CMD_PING = 1
CMD_MAIL_REFLECT = 2
CMD_TASK_REFLECT = 4
CMD_MAIL_CLAIM = 8
CMD_FLIGHT_REFLECT = 16
CMD_UNIT_SET_POSITION = 32
CMD_PLAYER_TRANSFORM_SET_POSITION = 64
CMD_PLAYER_TRANSFORM_GET_POSITION = 128
CMD_TRANSFORM_SET_POSITION = 256
CMD_TRANSFORM_GET_POSITION = 512
CMD_MOVE_CHAIN_REFLECT = 1024
CMD_MOVE_DISPATCH_REFLECT = 2048
CMD_MOVE_CONTROL_REFLECT = 4096
CMD_NAVIGATE_TO = 8192
CMD_HERO_START_MOVE_BY_POINT = 16384
CMD_TRANSFORM_GET_ROTATION = 32768
CMD_MARKERS_SET = 1 << 16
CMD_MARKERS_CLEAR = 1 << 17
CMD_CLASS_REFLECT = 1 << 18
CMD_TRADING_SEARCH = 1 << 19
CMD_LOAD_SCENE = 1 << 20
CMD_TASK_ACTION = 1 << 21
CMD_ENUM_CLASSES = 1 << 22
CMD_SELECT_UNIT = 1 << 23
CMD_PATHFIND = 1 << 24
CMD_COMBAT_MODE = 1 << 25
CMD_ITEM_USE = 1 << 26
CMD_OBSTACLES_SET = 1 << 27
CMD_OBSTACLES_CLEAR = 1 << 28
CMD_PAUSE_AUTO_ATTACK = 1 << 29
CMD_DUNGEON_DOOR = 1 << 30
CMD_TRADING_BUY = 1 << 31
CMD_UI_STATE = 33
CMD_UI_LOGIN = 34
CMD_UI_CLOSE_NOTICE = 35
CMD_UI_SELECT_ROLE = 36
CMD_UI_OPEN_LOGIN = 37
CMD_UI_START_GAME = 38
CMD_PICKUP_DROP = 39
CAP_PACKET_CAPTURE = 1 << 5
CAP_TRANSFORM_ROTATION = 1 << 15
CAP_MARKERS = 1 << 16
CAP_CLASS_REFLECT = 1 << 17
CAP_TRADING_SEARCH = 1 << 18
CAP_LOAD_SCENE = 1 << 19
CAP_TASK_ACTION = 1 << 20
CAP_ENUM_CLASSES = 1 << 21
CAP_SELECT_UNIT = 1 << 22
CAP_PATHFIND = 1 << 23
CAP_COMBAT_MODE = 1 << 24
CAP_ITEM_USE = 1 << 25
CAP_OBSTACLES = 1 << 26
CAP_PAUSE_AUTO_ATTACK = 1 << 27
CAP_DUNGEON_DOOR = 1 << 28
CAP_DUNGEON_EXIT = 1 << 29
CAP_BAG_LOCK = 1 << 30
CAP_REPAIR_ALL = 1 << 31
MARKER_KIND_WALK = 0
MARKER_KIND_BOSS = 1
MARKER_KIND_BIGMAP = 6
BIGMAP_MARKER_MAX = 512
BIGMAP_MARKER_BUILD = 2026121505
MARKER_ITEM_SIZES = {MARKER_KIND_WALK: 12, MARKER_KIND_BOSS: 16}
MARKER_MAX_PAYLOAD = 60000
OBSTACLE_ITEM_SIZE = 20  # (x, y, z, radius, height) 五个 float
OBSTACLE_MAX_PAYLOAD = 60000
STATUS_IDLE = 0
STATUS_PENDING = 1
STATUS_OK = 2
STATUS_ERROR = 3
# 共享内存只有一个命令槽：所有命令（移动/选中/出售/修理…）都必须串行。
# 这里记录“等待命令锁”和“命令执行”耗时，供面板打点定位卡顿来源。
_COMMAND_NAMES = {
    CMD_PING: "握手",
    CMD_NAVIGATE_TO: "导航",
    CMD_HERO_START_MOVE_BY_POINT: "移动",
    CMD_PATHFIND: "寻路",
    CMD_SELECT_UNIT: "选中/攻击",
    CMD_DUNGEON_DOOR: "副本门/背包操作",
    CMD_TASK_ACTION: "任务交互",
    CMD_ITEM_USE: "使用道具",
    CMD_MAIL_CLAIM: "领取邮件",
    CMD_UNIT_SET_POSITION: "瞬移",
    CMD_TRADING_SEARCH: "交易搜索",
    CMD_TRADING_BUY: "交易购买",
    CMD_PAUSE_AUTO_ATTACK: "暂停自动攻击",
    CMD_PICKUP_DROP: "拾取掉落",
    CMD_COMBAT_MODE: "战斗形态",
    CMD_UI_STATE: "界面状态",
    CMD_UI_LOGIN: "界面登录",
    CMD_UI_CLOSE_NOTICE: "关闭公告",
    CMD_UI_SELECT_ROLE: "选择角色/进入游戏",
    CMD_UI_OPEN_LOGIN: "打开登录入口",
    CMD_UI_START_GAME: "开始游戏",
}
SLOW_COMMAND_WAIT = 0.3
SLOW_COMMAND_COST = 0.4
_slow_commands: list[dict[str, object]] = []
_slow_commands_lock = threading.Lock()


def bridge_command_name(command: int) -> str:
    return _COMMAND_NAMES.get(int(command), f"命令{int(command)}")


def take_slow_commands(limit: int = 8, *, pid: int | None = None) -> list[dict[str, object]]:
    """取走指定游戏的慢命令，不消耗其他会话的记录。"""
    with _slow_commands_lock:
        if pid is None:
            rows = _slow_commands[:limit]
            del _slow_commands[:limit]
            return rows
        rows, kept = [], []
        for entry in _slow_commands:
            (rows if entry['pid'] == pid and len(rows) < limit else kept).append(entry)
        _slow_commands[:] = kept
        return rows


def _record_slow_command(pid: int, command: int, wait: float, cost: float,
                         note: str = "", *, lock_scope: str = "command") -> None:
    with _slow_commands_lock:
        _slow_commands.append({
            "pid": int(pid),
            "command": int(command),
            "name": bridge_command_name(command),
            "wait": round(float(wait), 2),
            "cost": round(float(cost), 2),
            "note": note,
            "lock_scope": lock_scope,
        })
        if len(_slow_commands) > 64:
            del _slow_commands[:-64]
PACKET_MAX_PAYLOAD = 8192
PACKET_EVENT_CAPACITY = 512
PACKET_EVENT_SIZE = 8512
SHARED_SIZE = 4424028
UNSAFE_RUNTIME_COMMANDS: dict[int, str] = {}
FILE_MAP_ALL_ACCESS = 0xF001F
PAGE_READWRITE = 0x04
EVENT_MODIFY_STATE = 0x0002
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1)


class _Shared(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("magic", ctypes.c_uint32),
        ("seq", ctypes.c_uint32),
        ("command", ctypes.c_uint32),
        ("status", ctypes.c_int32),
        ("result", ctypes.c_int32),
        ("protocol_version", ctypes.c_uint32),
        ("struct_size", ctypes.c_uint32),
        ("capabilities", ctypes.c_uint32),
        ("pid", ctypes.c_uint32),
        ("module_base", ctypes.c_uint64),
        ("game_assembly_base", ctypes.c_uint64),
        ("note", ctypes.c_char * 192),
        ("ack_seq", ctypes.c_uint32),
        ("response_len", ctypes.c_uint32),
        ("response", ctypes.c_char * 65536),
        ("argument0", ctypes.c_uint64),
        ("argument1", ctypes.c_int64),
        ("argument2", ctypes.c_uint32),
        ("packet_enabled", ctypes.c_uint32),
        ("packet_flags", ctypes.c_uint32),
        ("packet_max_payload", ctypes.c_uint32),
        ("packet_event_capacity", ctypes.c_uint32),
        ("packet_event_size", ctypes.c_uint32),
        ("packet_hook_status", ctypes.c_uint32),
        ("packet_hook_count", ctypes.c_uint32),
        ("packet_reserved", ctypes.c_uint32),
        ("packet_write_seq", ctypes.c_uint64),
        ("packet_read_seq", ctypes.c_uint64),
        ("packet_dropped", ctypes.c_uint64),
        ("packet_last_timestamp_us", ctypes.c_uint64),
        ("packet_events", ctypes.c_byte * (PACKET_EVENT_CAPACITY * PACKET_EVENT_SIZE)),
        ("marker_post_seq", ctypes.c_uint32),
        ("marker_recv_count", ctypes.c_uint32),
        ("marker_wndproc_ok", ctypes.c_uint32),
    ]


assert ctypes.sizeof(_Shared) == SHARED_SIZE


class _PacketEvent(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("sequence", ctypes.c_uint64),
        ("timestamp_us", ctypes.c_uint64),
        ("direction", ctypes.c_uint32),
        ("api", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("socket", ctypes.c_uint64),
        ("thread_id", ctypes.c_uint32),
        ("payload_len", ctypes.c_uint32),
        ("captured_len", ctypes.c_uint32),
        ("return_value", ctypes.c_int64),
        ("error_code", ctypes.c_int32),
        ("reserved", ctypes.c_uint32),
        ("local_addr", ctypes.c_uint8 * 128),
        ("remote_addr", ctypes.c_uint8 * 128),
        ("payload", ctypes.c_uint8 * PACKET_MAX_PAYLOAD),
    ]


assert ctypes.sizeof(_PacketEvent) == PACKET_EVENT_SIZE

PACKET_CAPTURE_PAYLOAD = 1 << 0
PACKET_CAPTURE_ERRORS = 1 << 1
PACKET_CAPTURE_CONNECTIONS = 1 << 2
_PACKET_CAPTURE_FLAGS = PACKET_CAPTURE_PAYLOAD | PACKET_CAPTURE_ERRORS | PACKET_CAPTURE_CONNECTIONS
# The DLL only tests the three capture flags. This marker survives client exit.
_PACKET_CAPTURE_HAS_LEASE = 1 << 31
PACKET_EVENT_TRUNCATED = 1 << 0
PACKET_EVENT_FAILED = 1 << 1
PACKET_EVENT_ASYNC = 1 << 2
PACKET_EVENT_CONNECTION = 1 << 3

PACKET_DIRECTIONS = {0: "unknown", 1: "send", 2: "recv", 3: "meta"}
PACKET_APIS = {
    0: "unknown", 1: "send", 2: "recv", 3: "WSASend", 4: "WSARecv",
    5: "sendto", 6: "recvfrom", 7: "WSASendTo", 8: "WSARecvFrom",
    9: "connect", 10: "WSAConnect", 11: "accept", 12: "WSAAccept",
    13: "closesocket",
}


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


_PREPARED_OBJECTS: dict[int, tuple[wintypes.HANDLE, ctypes.c_void_p, wintypes.HANDLE]] = {}


def _kernel32() -> object:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileMappingW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_SecurityAttributes),
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPCWSTR,
    ]
    kernel32.CreateFileMappingW.restype = wintypes.HANDLE
    kernel32.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
    kernel32.MapViewOfFile.restype = ctypes.c_void_p
    kernel32.CreateEventW.argtypes = [ctypes.POINTER(_SecurityAttributes), wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateEventW.restype = wintypes.HANDLE
    kernel32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    kernel32.UnmapViewOfFile.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _permissive_security_attributes() -> tuple[_SecurityAttributes, object]:
    """Create a null-DACL descriptor for same-session bridge IPC.

    The target is elevated on some launches while the developer panel is not.
    Local namespace scopes the objects to the current Windows session; the null
    DACL avoids an integrity-level mismatch between these two processes.
    """
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.InitializeSecurityDescriptor.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    advapi32.InitializeSecurityDescriptor.restype = wintypes.BOOL
    advapi32.SetSecurityDescriptorDacl.argtypes = [ctypes.c_void_p, wintypes.BOOL, ctypes.c_void_p, wintypes.BOOL]
    advapi32.SetSecurityDescriptorDacl.restype = wintypes.BOOL
    descriptor = (ctypes.c_ubyte * 64)()
    if not advapi32.InitializeSecurityDescriptor(ctypes.byref(descriptor), 1):
        raise OSError(f"InitializeSecurityDescriptor 失败: {ctypes.get_last_error()}")
    if not advapi32.SetSecurityDescriptorDacl(ctypes.byref(descriptor), True, None, False):
        raise OSError(f"SetSecurityDescriptorDacl 失败: {ctypes.get_last_error()}")
    attributes = _SecurityAttributes(
        nLength=ctypes.sizeof(_SecurityAttributes),
        lpSecurityDescriptor=ctypes.addressof(descriptor),
        bInheritHandle=False,
    )
    return attributes, descriptor


def prepare_bridge_objects(pid: int, *, log: Callable[[str], None] | None = None) -> None:
    """Pre-create bridge IPC with an ACL usable across integrity levels."""
    log = log or (lambda _message: None)
    pid = int(pid)
    if pid <= 0:
        raise ValueError("PID 必须为正整数")
    if pid in _PREPARED_OBJECTS:
        return
    kernel32 = _kernel32()
    attributes, _descriptor = _permissive_security_attributes()
    mapping_name = f"Local\\{BRIDGE_NAMESPACE}_{pid}"
    event_name = f"Local\\{BRIDGE_NAMESPACE}Cmd_{pid}"
    ctypes.set_last_error(0)
    mapping = kernel32.CreateFileMappingW(
        INVALID_HANDLE_VALUE,
        ctypes.byref(attributes),
        PAGE_READWRITE,
        0,
        SHARED_SIZE,
        mapping_name,
    )
    if not mapping:
        raise PermissionError(
            f"无法预创建 bridge mapping（win32={ctypes.get_last_error()}）"
        )
    already_exists = ctypes.get_last_error() == 183
    view = kernel32.MapViewOfFile(mapping, FILE_MAP_ALL_ACCESS, 0, 0, SHARED_SIZE)
    if not view:
        kernel32.CloseHandle(mapping)
        raise PermissionError(
            f"bridge mapping 访问被拒绝（win32={ctypes.get_last_error()}）；请重启游戏后再连接。"
        )
    event = kernel32.CreateEventW(ctypes.byref(attributes), False, False, event_name)
    if not event:
        kernel32.UnmapViewOfFile(view)
        kernel32.CloseHandle(mapping)
        raise PermissionError(
            f"无法预创建 bridge 命令事件（win32={ctypes.get_last_error()}）"
        )
    if not already_exists:
        ctypes.memset(view, 0, SHARED_SIZE)
        ctypes.c_uint32.from_address(int(view) + _Shared.magic.offset).value = BRIDGE_MAGIC
        ctypes.c_uint32.from_address(int(view) + _Shared.struct_size.offset).value = SHARED_SIZE
    _PREPARED_OBJECTS[pid] = (mapping, ctypes.c_void_p(view), event)
    log(f"已预创建 bridge IPC: {mapping_name} / {event_name}")


def release_prepared_objects(pid: int) -> None:
    """Release panel-side handles after a test or after the target exits."""
    item = _PREPARED_OBJECTS.pop(int(pid), None)
    if item is None:
        return
    mapping, view, event = item
    kernel32 = _kernel32()
    kernel32.CloseHandle(event)
    kernel32.UnmapViewOfFile(view)
    kernel32.CloseHandle(mapping)


@dataclass(frozen=True)
class BridgeInfo:
    pid: int
    module_base: int
    game_assembly_base: int
    protocol_version: int
    capabilities: int
    build_id: int
    note: str


@dataclass(frozen=True)
class PacketEvent:
    sequence: int
    timestamp_us: int
    direction: str
    api: str
    flags: int
    socket: int
    thread_id: int
    payload_len: int
    captured_len: int
    return_value: int
    error_code: int
    local_addr: bytes
    remote_addr: bytes
    payload: bytes

    @property
    def truncated(self) -> bool:
        return bool(self.flags & PACKET_EVENT_TRUNCATED)

    @property
    def failed(self) -> bool:
        return bool(self.flags & PACKET_EVENT_FAILED)

    @property
    def asynchronous(self) -> bool:
        return bool(self.flags & PACKET_EVENT_ASYNC)

    @property
    def connection_event(self) -> bool:
        return bool(self.flags & PACKET_EVENT_CONNECTION)

    def to_dict(self) -> dict[str, object]:
        return {
            "sequence": self.sequence,
            "timestamp_us": self.timestamp_us,
            "direction": self.direction,
            "api": self.api,
            "flags": self.flags,
            "socket": self.socket,
            "thread_id": self.thread_id,
            "payload_len": self.payload_len,
            "captured_len": self.captured_len,
            "return_value": self.return_value,
            "error_code": self.error_code,
            "local_addr_hex": self.local_addr.hex(),
            "remote_addr_hex": self.remote_addr.hex(),
            "payload_hex": self.payload.hex(),
        }


class XyjzBridge:
    def __init__(self, pid: int, *, log: Callable[[str], None] | None = None,
                 build_id: int | None = None, protocol_version: int | None = None) -> None:
        self.pid = int(pid)
        self.build_id = BUILD_ID if build_id is None else int(build_id)
        self.protocol_version = PROTOCOL_VERSION if protocol_version is None else int(protocol_version)
        self.namespace = f"XYJZBridge_{self.build_id}"
        self.log = log or (lambda _message: None)
        self._mapping = wintypes.HANDLE()
        self._command_event = wintypes.HANDLE()
        self._view = ctypes.c_void_p()
        self._shared: _Shared | None = None
        self._kernel32: object | None = None
        self._sequence = 0
        self._command_lock = threading.RLock()
        self._closing = threading.Event()
        # 跨进程命令锁：正式助手和开发面板可能同时连同一个游戏 PID，
        # 共享内存只有一条命令通道，必须进程间串行。
        self._command_mutex = None
        self._packet_capture_lock = threading.RLock()
        self._packet_capture_lease = None

    @property
    def name(self) -> str:
        return f"Local\\{self.namespace}_{self.pid}"

    @property
    def command_event_name(self) -> str:
        return f"Local\\{self.namespace}Cmd_{self.pid}"

    @property
    def ready(self) -> bool:
        with self._command_lock:
            return self._shared is not None and self._shared.magic == BRIDGE_MAGIC

    def open(self) -> "XyjzBridge":
        # 与 close 使用相同锁序；创建、读取、释放映射不能并发。
        with self._packet_capture_lock, self._command_lock:
            self._closing.clear()
            return self._open_locked()

    def _open_locked(self) -> "XyjzBridge":
        if self._shared is not None:
            return self
        if not hasattr(ctypes, "WinDLL"):
            raise OSError("XYJZ bridge 仅支持 Windows")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenFileMappingW.restype = wintypes.HANDLE
        kernel32.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
        kernel32.MapViewOfFile.restype = ctypes.c_void_p
        kernel32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
        kernel32.UnmapViewOfFile.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenEventW.restype = wintypes.HANDLE
        kernel32.SetEvent.argtypes = [wintypes.HANDLE]
        kernel32.SetEvent.restype = wintypes.BOOL
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        kernel32.ReleaseMutex.restype = wintypes.BOOL
        self._kernel32 = kernel32
        handle = kernel32.OpenFileMappingW(0xF001F, False, self.name)
        if not handle:
            raise FileNotFoundError(f"bridge mapping 不存在: {self.name}; 尚未注入")
        view = kernel32.MapViewOfFile(handle, 0xF001F, 0, 0, SHARED_SIZE)
        if not view:
            kernel32.CloseHandle(handle)
            raise OSError(f"MapViewOfFile 失败: {ctypes.get_last_error()}")
        self._mapping = handle
        self._view = ctypes.c_void_p(view)
        self._shared = ctypes.cast(self._view, ctypes.POINTER(_Shared)).contents
        if self._shared.magic != BRIDGE_MAGIC:
            self.close()
            raise RuntimeError("bridge mapping magic 不匹配")
        event = kernel32.OpenEventW(0x0002, False, self.command_event_name)
        if not event:
            self.close()
            raise FileNotFoundError(f"bridge 命令事件不存在: {self.command_event_name}")
        self._command_event = event
        mutex = kernel32.CreateMutexW(
            None, False, f"Local\\{self.namespace}CmdLock_{self.pid}"
        )
        self._command_mutex = mutex or None
        if not mutex:
            self.close()
            raise OSError("创建 bridge 命令锁失败")
        return self

    @contextmanager
    def _command_guard(self, dispatch_deadline: float | None = None, command: int | None = None):
        """跨连接持锁直至请求参数写入、命令完成及响应读取全部结束。"""
        if dispatch_deadline is not None:
            dispatch_remaining(dispatch_deadline)  # 已过期才到锁入口，不归咎于锁。
        started = time.monotonic()
        acquired_at = None
        hold_s = 0.0
        expired_wait = False
        try:
            with dispatch_lock(self._command_lock, dispatch_deadline):
                if self._closing.is_set():
                    raise RuntimeError("bridge 已关闭")
                mutex, kernel32 = self._command_mutex, self._kernel32
                acquired = False
                if mutex and kernel32 is not None:
                    wait_ms = 30000 if dispatch_deadline is None else int(dispatch_remaining(dispatch_deadline) * 1000)
                    result = kernel32.WaitForSingleObject(mutex, wait_ms)
                    if int(result) == 0x102 and dispatch_deadline is not None:
                        raise BidDispatchExpired("出价等待命令锁超时，未派发")
                    if int(result) not in (0, 0x80):
                        raise TimeoutError("等待 bridge 命令锁超时")
                    acquired = True
                acquired_at = time.monotonic()
                try:
                    yield
                finally:
                    hold_s = time.monotonic() - acquired_at
                    if acquired:
                        kernel32.ReleaseMutex(mutex)
        except BidDispatchExpired as exc:
            if acquired_at is not None:
                raise  # 拿锁后等待上一条命令超时，不要误报成等锁失败。
            expired_wait = True
            raise BidDispatchExpired("出价等待命令锁超时，未派发", stage='command_lock',
                                     lock_wait_s=time.monotonic() - started) from exc
        finally:
            if command is not None:
                wait_s = (time.monotonic() if acquired_at is None else acquired_at) - started
                if expired_wait or wait_s >= SLOW_COMMAND_WAIT or hold_s >= SLOW_COMMAND_COST:
                    _record_slow_command(self.pid, command, wait_s, hold_s, lock_scope='command_guard')

    def close(self) -> None:
        # 会话停止可能只等待工作线程有限时间；必须等所有本地 shared
        # 访问结束才能解除映射，否则 ctypes 读已释放内存会使整个助手崩溃。
        self._closing.set()
        with self._packet_capture_lock, self._command_lock:
            if self._packet_capture_lease:
                self._release_packet_capture()
            kernel32 = self._kernel32
            if kernel32 is None and hasattr(ctypes, "WinDLL"):
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            if kernel32 is not None:
                if self._view.value:
                    kernel32.UnmapViewOfFile(self._view)
                if self._mapping:
                    kernel32.CloseHandle(self._mapping)
                if self._command_event:
                    kernel32.CloseHandle(self._command_event)
                if self._command_mutex:
                    kernel32.CloseHandle(self._command_mutex)
            self._mapping = wintypes.HANDLE()
            self._command_event = wintypes.HANDLE()
            self._command_mutex = None
            self._view = ctypes.c_void_p()
            self._shared = None
            self._kernel32 = None

    def __enter__(self) -> "XyjzBridge":
        return self.open()

    def __exit__(self, *_: object) -> None:
        self.close()

    def ping(self, *, timeout: float = 3.0) -> BridgeInfo:
        with self._command_guard():
            self._send_locked(CMD_PING, timeout=timeout)
            shared = self._shared
            assert shared is not None
            note = bytes(shared.note).split(b"\0", 1)[0].decode("utf-8", errors="replace")
            if int(shared.result) != self.build_id:
                raise RuntimeError(f"bridge build 不匹配: {shared.result} != {self.build_id}")
            if int(shared.protocol_version) != self.protocol_version:
                raise RuntimeError(
                    f"bridge 协议不匹配: {shared.protocol_version} != {self.protocol_version}"
                )
            return BridgeInfo(
                pid=int(shared.pid),
                module_base=int(shared.module_base),
                game_assembly_base=int(shared.game_assembly_base),
                protocol_version=int(shared.protocol_version),
                capabilities=int(shared.capabilities),
                build_id=int(shared.result),
                note=note,
            )

    def mail_reflect(self, *, timeout: float = 8.0) -> str:
        """Return mail class fields/methods as JSON from the loaded IL2CPP domain."""
        return self._response(CMD_MAIL_REFLECT, timeout=timeout, label="邮件反射")


    def task_reflect(self, *, timeout: float = 12.0) -> str:
        """读取已加载任务、NPC、导航与对话相关 IL2CPP 类型签名。"""
        return self._response(CMD_TASK_REFLECT, timeout=timeout, label="任务反射")

    def flight_reflect(self, *, timeout: float = 12.0) -> str:
        """读取玩家/移动/镜头相关 IL2CPP 类型签名；只读，不枚举 GC。"""
        return self._response(CMD_FLIGHT_REFLECT, timeout=timeout, label="飞行反射")

    def move_chain_reflect(self, *, timeout: float = 12.0) -> str:
        """Read the verified player movement component method signatures."""
        return self._response(CMD_MOVE_CHAIN_REFLECT, timeout=timeout, label="移动链反射")

    def move_dispatch_reflect(self, *, timeout: float = 12.0) -> str:
        """Read only the methods that can dispatch the observed move messages."""
        return self._response(CMD_MOVE_DISPATCH_REFLECT, timeout=timeout, label="移动投递反射")

    def move_control_reflect(self, *, timeout: float = 12.0) -> str:
        """Read the local navigation/control system methods without invoking them."""
        return self._response(CMD_MOVE_CONTROL_REFLECT, timeout=timeout, label="移动控制反射")

    def navigate_to(
        self,
        *,
        nav_agent_address: int,
        target_xz: tuple[float, float],
        timeout: float = 8.0,
    ) -> str:
        """Invoke the game's ``UNavAgentComponentSystem.NavToTargetPosition``.

        The bridge constructs a managed ``List<Vector2>`` on the game thread
        and calls the client's navigation API.  It never writes the player
        coordinate field and never constructs a network packet.
        """
        import math
        import struct

        nav_agent = int(nav_agent_address)
        if not 0x10000 <= nav_agent < 0x0000800000000000:
            raise ValueError("UNavAgentComponent 地址不合法")
        x, z = (float(value) for value in target_xz)
        if not all(math.isfinite(value) and abs(value) <= 100_000 for value in (x, z)):
            raise ValueError("导航目标坐标必须是有限且合理的数值")
        x_bits = struct.unpack("<I", struct.pack("<f", x))[0]
        z_bits = struct.unpack("<I", struct.pack("<f", z))[0]
        with self._command_guard():
            self._send_locked(
                CMD_NAVIGATE_TO,
                timeout=timeout,
                arguments=(nav_agent, x_bits, z_bits),
            )
            shared = self._shared
            assert shared is not None
            length = min(max(0, int(shared.response_len)), len(shared.response))
            return bytes(shared.response[:length]).decode("utf-8", errors="replace") if length else ""

    def hero_start_move_by_point(
        self,
        *,
        manager_address: int,
        target: tuple[float, float, float],
        timeout: float = 8.0,
    ) -> str:
        """Call ``HeroMoveControlManager.StartMoveByPoint`` on a validated instance."""
        import math
        import struct

        manager = int(manager_address)
        if not 0x10000 <= manager < 0x0000800000000000:
            raise ValueError("HeroMoveControlManager 地址不合法")
        x, y, z = (float(value) for value in target)
        if not all(math.isfinite(value) and abs(value) <= 100_000 for value in (x, y, z)):
            raise ValueError("移动目标坐标必须是有限且合理的数值")
        packed_xy = struct.unpack("<q", struct.pack("<ff", x, y))[0]
        packed_z = struct.unpack("<I", struct.pack("<f", z))[0]
        with self._command_guard():
            self._send_locked(
                CMD_HERO_START_MOVE_BY_POINT,
                timeout=timeout,
                arguments=(manager, packed_xy, packed_z),
            )
            shared = self._shared
            assert shared is not None
            length = min(max(0, int(shared.response_len)), len(shared.response))
            return bytes(shared.response[:length]).decode("utf-8", errors="replace") if length else ""

    def pause_auto_attack(self, *, scene_address: int, timeout: float = 5.0) -> str:
        """在游戏主线程调用 H 键对应的游戏内处理器，不依赖前台窗口。"""
        self._require_capability(CAP_PAUSE_AUTO_ATTACK, "暂停自动攻击")
        scene = int(scene_address)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("Scene 地址不合法")
        return self._response(CMD_PAUSE_AUTO_ATTACK, timeout=timeout,
                              label="暂停自动攻击", arguments=(scene, 0, 0))

    def meditate(self, *, scene_address: int, manager_address: int = 0, timeout: float = 5.0) -> str:
        """直接调用游戏的 MartialSkillHelper.OpenSit；返回不代表已坐下。"""
        if self.build_id < 2026121708:
            raise RuntimeError("直接打坐需要新版桥接，请重启游戏后重新连接")
        self._require_capability(CAP_PAUSE_AUTO_ATTACK, "打坐")
        scene = int(scene_address)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("Scene 地址不合法")
        manager = int(manager_address)
        if manager and not 0x10000 <= manager < 0x0000800000000000:
            raise ValueError("移动控制地址不合法")
        return self._response(CMD_PAUSE_AUTO_ATTACK, timeout=timeout, label="打坐",
                              arguments=(scene, 122, 0), note=str(manager).encode('ascii') if manager else b'')

    def cast_farm_heal(self, *, scene_address: int, target_address: int,
                       timeout: float = 0.5) -> dict:
        """对已锁定的活目标派发一气吞元功。"""
        if self.build_id < 2026121707:
            raise RuntimeError("一气吞元功的定向施放需要新版桥接，请重启游戏后连接")
        self._require_capability(CAP_PAUSE_AUTO_ATTACK, "一气吞元功")
        scene, target = int(scene_address), int(target_address)
        if not all(0x10000 <= value < 0x0000800000000000 for value in (scene, target)):
            raise ValueError("一气吞元功场景或目标地址无效")
        return json.loads(self._response(CMD_PAUSE_AUTO_ATTACK, timeout=timeout,
                                         label="一气吞元功", arguments=(scene, 115101, 0),
                                         note=str(target).encode('ascii')))

    def dodge_roll(self, *, scene_address: int, manager_address: int = 0,
                   direction: tuple[float, float] | None = None,
                   timeout: float = 0.2) -> str:
        """查询已装备翻滚及冷却；给出方向时仅在朝向已对齐后派发一次。"""
        import math
        if self.build_id < ROLL_BUILD:
            raise RuntimeError("翻滚躲避需要新版桥接，请重启游戏后连接")
        self._require_capability(CAP_PAUSE_AUTO_ATTACK, "翻滚躲避")
        scene, manager = int(scene_address), int(manager_address)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("翻滚场景地址无效")
        note = None
        if direction is not None:
            dx, dz = map(float, direction)
            length = math.hypot(dx, dz)
            if not math.isfinite(length) or length < 0.1 or not 0x10000 <= manager < 0x0000800000000000:
                raise ValueError("翻滚朝向或移动绑定无效")
            note = f"{manager} {dx / length:.8f} {dz / length:.8f}".encode('ascii')
        return self._response(CMD_PAUSE_AUTO_ATTACK, timeout=timeout, label="翻滚躲避",
                              arguments=(scene, 117005, int(direction is not None)), note=note)

    def pickup_loot(self, *, scene_address: int, drop_unit_address: int,
                    timeout: float = 5.0) -> str:
        """直接调用游戏拾取函数拿走掉落盒物品，不模拟 F 快捷键。

        原生侧在目标掉落盒上找到 ``Sining.UDropGroupDataComponent``，
        像界面「全部拾取」一样调用
        ``DropMessage.PickItem(scene, dropUnitId, 0, null)``。
        """
        if self.build_id < 2026121616:
            raise RuntimeError("游戏内桥接版本过旧，直接拾取需要重启游戏后重新连接")
        scene = int(scene_address)
        unit = int(drop_unit_address)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("Scene 地址不合法")
        if not 0x10000 <= unit < 0x0000800000000000:
            raise ValueError("掉落盒地址不合法")
        return self._response(CMD_PICKUP_DROP, timeout=timeout,
                              label="拾取掉落", arguments=(scene, unit, 0))

    def mount_toggle(self, *, scene_address: int, timeout: float = 5.0) -> str:
        """后台调用游戏 E 键处理；调用方必须先核实当前坐骑状态。"""
        if self.build_id < 2026120604:
            raise RuntimeError("游戏内桥接版本过旧，上马需要重启游戏后重新连接")
        self._require_capability(CAP_PAUSE_AUTO_ATTACK, "上马")
        scene = int(scene_address)
        if not 0 <= scene - 0x10000 < 0x0000800000000000 - 0x10000:
            raise ValueError("Scene 地址不合法")
        return self._response(CMD_PAUSE_AUTO_ATTACK, timeout=timeout,
                              label="上下马", arguments=(scene, 101, 0))

    def select_unit(
        self,
        *,
        component_address: int,
        unit_address: int,
        attack: bool = False,
        timeout: float = 8.0,
    ) -> str:
        """按 unit 对象地址选中目标；``attack=True`` 时直接触发空格普攻。

        原生侧调用：
        - ``SelectTargetEffectComponentSystem.SetSelectTarget(component, unit)``（客户端 TargetUnit/特效）
        - ``BattleMessage.SelectLockUnit(scene, unitId)``（发送 H_C2M_SelectLockUnit 锁定服务器目标）
        - 可选 ``PcKeyMapDispatcher.KeyCodeChangeState(scene, Space, Press, null)``
          （等价于按空格，不依赖游戏窗口前台）

        ``component_address`` 必须是当前 GameScene 持有的 SelectTargetComponent。
        """
        self._require_capability(CAP_SELECT_UNIT, "选中目标")
        component = int(component_address)
        unit = int(unit_address)
        if not 0x10000 <= component < 0x0000800000000000:
            raise ValueError("SelectTargetComponent 地址不合法")
        if not 0x10000 <= unit < 0x0000800000000000:
            raise ValueError("Unit 地址不合法")
        return self._response(
            CMD_SELECT_UNIT,
            timeout=timeout,
            label="选中目标",
            arguments=(component, unit, 1 if attack else 0),
        )

    def pathfind(
        self,
        *,
        path_address: int,
        nav_agent_address: int,
        start_xz: tuple[float, float],
        end_xz: tuple[float, float],
        navigate: bool = False,
        timeout: float = 8.0,
    ) -> str:
        """调用 ``DPAStarPathSystem.FindPath`` 做客户端网格 A* 寻路。

        ``navigate=True`` 时同时调用 ``UNavAgentComponentSystem.NavToTargetPosition``，
        把整条路径交给服务器驱动（H_C2M_MovePath）。
        返回 JSON：``{"count":N,"floyd_count":M,"navigate":bool,"points":[...],"floyd":[...]}``。
        """
        import math

        self._require_capability(CAP_PATHFIND, "寻路")
        path = int(path_address)
        nav = int(nav_agent_address)
        if not 0x10000 <= path < 0x0000800000000000:
            raise ValueError("DPAStarPath 地址不合法")
        if not 0x10000 <= nav < 0x0000800000000000:
            raise ValueError("UNavAgentComponent 地址不合法")
        sx, sy = (float(value) for value in start_xz)
        ex, ey = (float(value) for value in end_xz)
        if not all(math.isfinite(value) and abs(value) <= 100_000 for value in (sx, sy, ex, ey)):
            raise ValueError("寻路坐标必须是有限且合理的数值")
        spec = f"{sx},{sy},{ex},{ey}".encode("utf-8")
        with self._command_guard():
            shared = self._shared
            assert shared is not None
            self._send_locked(
                CMD_PATHFIND,
                timeout=timeout,
                note=spec,
                arguments=(path, nav, 1 if navigate else 0),
            )
            length = min(max(0, int(shared.response_len)), len(shared.response))
            if not length:
                raise RuntimeError("bridge 未返回寻路数据")
            return bytes(shared.response[:length]).decode("utf-8", errors="replace")

    def combat_mode(self, *, scene_address: int, timeout: float = 5.0) -> str:
        """查询当前战斗形态（``AttackTargetPriorityHelper.IsMeleeMode``）。

        返回 JSON：``{"melee":bool,"combat_mode":int}``。
        """
        self._require_capability(CAP_COMBAT_MODE, "战斗形态查询")
        scene = int(scene_address)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("Scene 地址不合法")
        return self._response(
            CMD_COMBAT_MODE,
            timeout=timeout,
            label="战斗形态",
            arguments=(scene, 0, 0),
        )

    def item_use(
        self,
        *,
        scene_address: int = 0,
        config_id: int = 0,
        probe: bool = False,
        timeout: float = 8.0,
    ) -> str:
        """使用背包道具（``Sining.ContainerMessage.UseItemByConfigId``）。

        ``probe=True`` 时只枚举 ``ContainerMessage`` 上带 Item 的方法签名，
        不消耗任何道具；否则按 ``config_id`` 调用使用接口。
        返回 bridge 的 JSON 响应。
        """
        self._require_capability(CAP_ITEM_USE, "使用道具")
        scene = int(scene_address or 0)
        if scene and not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("Scene 地址不合法")
        value = int(config_id or 0)
        if not probe and value <= 0:
            raise ValueError("道具配置 ID 必须大于 0")
        return self._response(
            CMD_ITEM_USE,
            timeout=timeout,
            label="使用道具",
            arguments=(scene, value, 0 if probe else 1),
        )

    def unit_set_position(
        self,
        *,
        hero_address: int,
        position: tuple[float, float, float],
        timeout: float = 5.0,
    ) -> str:
        """Invoke the live ``Sining.Unit.SetPosition(Vector3)`` instance method."""
        import math
        import struct

        hero = int(hero_address)
        if not 0x10000 <= hero < 0x0000800000000000:
            raise ValueError("HeroUnit 地址不合法")
        x, y, z = (float(value) for value in position)
        if not all(math.isfinite(value) and abs(value) <= 1_000_000 for value in (x, y, z)):
            raise ValueError("目标坐标必须是有限值")
        packed_xy = struct.unpack("<q", struct.pack("<ff", x, y))[0]
        packed_z = struct.unpack("<I", struct.pack("<f", z))[0]
        with self._command_guard():
            self._send_locked(
                CMD_UNIT_SET_POSITION,
                timeout=timeout,
                arguments=(hero, packed_xy, packed_z),
            )
            shared = self._shared
            assert shared is not None
            length = min(max(0, int(shared.response_len)), len(shared.response))
            return bytes(shared.response[:length]).decode("utf-8", errors="replace") if length else ""

    def player_transform_set_position(
        self,
        *,
        hero_address: int,
        position: tuple[float, float, float],
        timeout: float = 5.0,
    ) -> str:
        """Move the live player model through ``Transform.set_position``."""
        import math
        import struct

        hero = int(hero_address)
        if not 0x10000 <= hero < 0x0000800000000000:
            raise ValueError("HeroUnit 地址不合法")
        x, y, z = (float(value) for value in position)
        if not all(math.isfinite(value) and abs(value) <= 1_000_000 for value in (x, y, z)):
            raise ValueError("目标坐标必须是有限值")
        packed_xy = struct.unpack("<q", struct.pack("<ff", x, y))[0]
        packed_z = struct.unpack("<I", struct.pack("<f", z))[0]
        return self._response(
            CMD_PLAYER_TRANSFORM_SET_POSITION,
            timeout=timeout,
            label="模型坐标写入",
            arguments=(hero, packed_xy, packed_z),
        )

    def player_transform_position(self, *, hero_address: int, timeout: float = 5.0) -> str:
        """Read the active player model position through ``Transform.get_position``."""
        hero = int(hero_address)
        if not 0x10000 <= hero < 0x0000800000000000:
            raise ValueError("HeroUnit 地址不合法")
        return self._response(
            CMD_PLAYER_TRANSFORM_GET_POSITION,
            timeout=timeout,
            label="模型坐标读取",
            arguments=(hero, 0, 0),
        )

    def transform_set_position(
        self,
        *,
        transform_address: int,
        position: tuple[float, float, float],
        timeout: float = 5.0,
    ) -> str:
        """Invoke ``UnityEngine.Transform.set_position`` on a validated object."""
        import math
        import struct

        transform = int(transform_address)
        if not 0x10000 <= transform < 0x0000800000000000:
            raise ValueError("Transform 地址不合法")
        x, y, z = (float(value) for value in position)
        if not all(math.isfinite(value) and abs(value) <= 1_000_000 for value in (x, y, z)):
            raise ValueError("目标坐标必须是有限值")
        packed_xy = struct.unpack("<q", struct.pack("<ff", x, y))[0]
        packed_z = struct.unpack("<I", struct.pack("<f", z))[0]
        return self._response(
            CMD_TRANSFORM_SET_POSITION,
            timeout=timeout,
            label="Transform 坐标写入",
            arguments=(transform, packed_xy, packed_z),
        )

    def transform_position(self, *, transform_address: int, timeout: float = 5.0) -> str:
        """Read a validated ``UnityEngine.Transform`` through its managed getter."""
        transform = int(transform_address)
        if not 0x10000 <= transform < 0x0000800000000000:
            raise ValueError("Transform 地址不合法")
        return self._response(
            CMD_TRANSFORM_GET_POSITION,
            timeout=timeout,
            label="Transform 坐标读取",
            arguments=(transform, 0, 0),
        )

    def transform_rotation(self, *, transform_address: int, timeout: float = 5.0) -> str:
        """读取 ``UnityEngine.Transform.get_rotation``（四元数，只读）。"""
        transform = int(transform_address)
        if not 0x10000 <= transform < 0x0000800000000000:
            raise ValueError("Transform 地址不合法")
        self._require_capability(CAP_TRANSFORM_ROTATION, "Transform 旋转")
        return self._response(
            CMD_TRANSFORM_GET_ROTATION,
            timeout=timeout,
            label="Transform 旋转读取",
            arguments=(transform, 0, 0),
        )

    def markers_status(self) -> dict[str, int]:
        """读取标记投递计数，用于诊断主线程消息泵是否真的收到请求。"""
        with self._command_lock:
            if not self.ready or self._shared is None:
                raise RuntimeError("bridge 尚未 open")
            shared = self._shared
            return {
                "post_seq": int(shared.marker_post_seq),
                "recv_count": int(shared.marker_recv_count),
                "wndproc_ok": int(shared.marker_wndproc_ok),
            }

    def set_boss_markers(self, circles: object, *, timeout: float = 30.0) -> str:
        """在地面画出 Boss 仇恨红圈（Cylinder 圆盘，主线程创建）。

        ``circles`` 每项为 ``(x, z, radius, height)``（也接受同名字段的 dict），
        坐标使用客户端本地坐标，与 ``Unit.position`` 同一坐标系。
        """
        payload = self._marker_payload(circles, kind=MARKER_KIND_BOSS)
        return self._marker_dispatch(
            CMD_MARKERS_SET, kind=MARKER_KIND_BOSS, payload=payload,
            timeout=timeout, label="Boss 红圈",
        )

    def set_walk_markers(self, points: object, *, timeout: float = 30.0) -> str:
        """在地面画出可走区蓝色色块（每项 ``(x, z, height)``）。"""
        payload = self._marker_payload(points, kind=MARKER_KIND_WALK)
        return self._marker_dispatch(
            CMD_MARKERS_SET, kind=MARKER_KIND_WALK, payload=payload,
            timeout=timeout, label="可走区标记",
        )

    def clear_markers(self, *, timeout: float = 30.0) -> str:
        """清除全部游戏内标记（走可区与 Boss 红圈一起清）。"""
        return self._marker_dispatch(
            CMD_MARKERS_CLEAR, kind=2, payload=b"", timeout=timeout, label="清除标记",
        )

    def set_bigmap_marks(self, map_id: int, marks: Iterable[tuple[int, float, float]],
                         *, timeout: float = 6.0) -> str:
        """Replace our native scene-map icons. An empty set with map_id=0 clears them."""
        import struct

        if self.build_id < BIGMAP_MARKER_BUILD:
            raise RuntimeError("大地图标注需要新版桥接，请重启游戏并重新连接")
        target = int(map_id)
        if not 0 <= target < 2**31:
            raise ValueError("地图 ID 不合法")
        payload = bytearray()
        for kind, x, z in marks:
            if (not target or kind not in (0, 1, 2, 3, 4)
                    or not (abs(x) <= 100_000 and abs(z) <= 100_000)
                    or len(payload) >= BIGMAP_MARKER_MAX * 12):
                raise ValueError("大地图标注坐标、类别或数量不合法")
            payload.extend(struct.pack("<Iff", kind, x, z))
        return self._marker_dispatch(CMD_MARKERS_SET, kind=MARKER_KIND_BIGMAP,
                                     payload=bytes(payload), timeout=timeout,
                                     label="大地图标注", extra=target)

    def set_obstacles(
        self,
        obstacles: object,
        *,
        hero_transform: int = 0,
        timeout: float = 30.0,
    ) -> str:
        """在客户端世界生成带碰撞的圆柱障碍物，用于测试卡住/绕行逻辑。

        ``obstacles`` 每项为 ``(x, y, z, radius, height)``，``y`` 是地面高度，
        圆柱会自动抬高 ``height/2`` 居中；碰撞体保持启用，角色和怪物会被挡住。
        ``hero_transform`` 传入角色 Transform 地址时，会复制角色的 Layer 和共享
        材质，避免新对象被相机 culling mask 过滤或因默认材质被裁剪而不可见。
        """
        import math
        import struct

        self._require_capability(CAP_OBSTACLES, "测试障碍物")
        packed: list[bytes] = []
        for item in obstacles:  # type: ignore[union-attr]
            values = tuple(float(value) for value in item)  # type: ignore[arg-type]
            if len(values) != 5:
                raise ValueError("障碍物必须是 (x, y, z, radius, height)")
            x, y, z, radius, height = values
            if not all(math.isfinite(value) for value in values):
                raise ValueError(f"障碍坐标必须是有限值: {values}")
            if abs(x) > 100_000 or abs(z) > 100_000 or abs(y) > 10_000:
                raise ValueError(f"障碍坐标超出合理范围: {values}")
            if not 0.05 < radius <= 200 or not 0.1 < height <= 200:
                raise ValueError(f"障碍半径/高度不合法: radius={radius}, height={height}")
            packed.append(struct.pack("<5f", x, y, z, radius, height))
        payload = b"".join(packed)
        if not payload:
            raise ValueError("至少需要一个障碍物")
        if len(payload) > OBSTACLE_MAX_PAYLOAD:
            raise ValueError(f"障碍物数量过多: {len(payload)} > {OBSTACLE_MAX_PAYLOAD} 字节")
        hero = int(hero_transform or 0)
        if hero and not 0x10000 <= hero < 0x0000800000000000:
            raise ValueError("角色 Transform 地址不合法")
        with self._command_guard():
            shared = self._shared
            if not self.ready or shared is None:
                raise RuntimeError("bridge 尚未 open")
            ctypes.memmove(
                ctypes.addressof(shared) + _Shared.response.offset, payload, len(payload)
            )
            self._send_locked(
                CMD_OBSTACLES_SET, timeout=timeout, arguments=(hero, len(payload), 0),
            )
            length = min(max(0, int(shared.response_len)), len(shared.response))
            text = bytes(shared.response[:length]).decode("utf-8", errors="replace") if length else ""
            if not text:
                raise RuntimeError("bridge 未返回障碍物创建结果")
            return text

    def clear_obstacles(self, *, timeout: float = 30.0) -> str:
        """清除本进程通过 ``set_obstacles`` 创建的全部测试障碍物。"""
        self._require_capability(CAP_OBSTACLES, "测试障碍物")
        with self._command_guard():
            shared = self._shared
            if not self.ready or shared is None:
                raise RuntimeError("bridge 尚未 open")
            self._send_locked(CMD_OBSTACLES_CLEAR, timeout=timeout)
            length = min(max(0, int(shared.response_len)), len(shared.response))
            text = bytes(shared.response[:length]).decode("utf-8", errors="replace") if length else ""
            if not text:
                raise RuntimeError("bridge 未返回障碍物清除结果")
            return text

    def _require_capability(self, bit: int, label: str) -> None:
        with self._command_lock:
            shared = self._shared
            if shared is not None and not (int(shared.capabilities) & int(bit)):
                raise RuntimeError(
                    f"当前 bridge 未声明{label}能力；请重建 bridge 并完全重启游戏后重新注入"
                )

    @staticmethod
    def _marker_payload(items: object, *, kind: int) -> bytes:
        import math
        import struct

        item_size = MARKER_ITEM_SIZES[kind]
        packed: list[bytes] = []
        for item in items:  # type: ignore[union-attr]
            if isinstance(item, dict):
                x = float(item["x"])
                z = float(item["z"])
                height = float(item.get("height", 0.0))
                radius = float(item.get("radius", 12.0))
            else:
                values = tuple(float(value) for value in item)  # type: ignore[arg-type]
                if kind == MARKER_KIND_WALK:
                    x, z, height = values
                    radius = 0.0
                else:
                    x, z, radius, height = values
            if not (math.isfinite(x) and math.isfinite(z) and abs(x) <= 100_000 and abs(z) <= 100_000):
                raise ValueError(f"标记坐标不合法: x={x}, z={z}")
            if not math.isfinite(height) or abs(height) > 10_000:
                raise ValueError(f"标记高度不合法: {height}")
            if kind == MARKER_KIND_BOSS and not (math.isfinite(radius) and 0 < radius <= 200):
                raise ValueError(f"Boss 红圈半径必须落在 (0,200]: {radius}")
            fields = (x, z, height) if kind == MARKER_KIND_WALK else (x, z, radius, height)
            assert len(fields) * 4 == item_size
            packed.append(struct.pack("<" + "f" * len(fields), *fields))
        payload = b"".join(packed)
        if len(payload) > MARKER_MAX_PAYLOAD:
            raise ValueError(f"标记数量过多: {len(payload)} > {MARKER_MAX_PAYLOAD} 字节")
        return payload

    def _marker_dispatch(
        self, command: int, *, kind: int, payload: bytes, timeout: float, label: str, extra: int = 0,
    ) -> str:
        self._require_capability(CAP_MARKERS, "游戏内标记")
        # payload 经共享 response 缓冲区传入；C++ 侧拷到本地后立即清空该缓冲。
        with self._command_guard():
            shared = self._shared
            if not self.ready or shared is None:
                raise RuntimeError("bridge 尚未 open")
            self._send_locked(
                command, timeout=timeout, arguments=(int(kind), len(payload), int(extra)),
                request_payload=payload,
            )
            length = min(max(0, int(shared.response_len)), len(shared.response))
            text = bytes(shared.response[:length]).decode("utf-8", errors="replace") if length else ""
            if not text:
                raise RuntimeError(f"bridge 未返回{label}结果")
            return text

    def packet_capture_start(
        self,
        *,
        flags: int = PACKET_CAPTURE_PAYLOAD | PACKET_CAPTURE_ERRORS | PACKET_CAPTURE_CONNECTIONS,
        max_payload: int = PACKET_MAX_PAYLOAD,
        recover_stale: bool = False,
    ) -> dict[str, int]:
        """Enable passive observation with exclusive ownership for this bridge."""
        with self._packet_capture_lock:
            shared, kernel32 = self._shared, self._kernel32
            if not self.ready or shared is None or kernel32 is None:
                raise RuntimeError("bridge 尚未 open")
            if not (int(shared.capabilities) & (1 << 5)):
                raise RuntimeError("当前 bridge 未声明 packet capture 能力，请重启目标进程后重新注入")
            if self._packet_capture_lease:
                raise RuntimeError("抓包缓冲区正在使用")
            # Existence of the named object is the lease. Its last handle is
            # closed by Windows on process exit, even after a crash.
            ctypes.set_last_error(0)
            lease = kernel32.CreateMutexW(None, False, f"{self.name}_PacketCaptureOwner")
            error = ctypes.get_last_error()
            if not lease:
                raise OSError(f"bridge 采集占用锁创建失败: {error}")
            if error == 183:  # ERROR_ALREADY_EXISTS
                kernel32.CloseHandle(lease)
                raise RuntimeError("抓包缓冲区正在使用")
            self._packet_capture_lease = lease
            capture_changed = False
            try:
                recovered = False
                if shared.packet_enabled:
                    if not recover_stale or not self._packet_capture_is_stale(shared):
                        raise RuntimeError("抓包缓冲区正在使用")
                    shared.packet_enabled = 0
                    recovered = True
                capture_changed = True
                shared.packet_flags = (int(flags) & _PACKET_CAPTURE_FLAGS) | _PACKET_CAPTURE_HAS_LEASE
                shared.packet_max_payload = max(0, min(int(max_payload), PACKET_MAX_PAYLOAD))
                shared.packet_read_seq = int(shared.packet_write_seq)
                shared.packet_enabled = 1
                # Wake the bridge worker to initialize capture if needed.
                if not kernel32.SetEvent(self._command_event):
                    raise OSError(f"bridge 采集启动唤醒失败: {ctypes.get_last_error()}")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and shared.packet_hook_status != 3:
                    time.sleep(0.01)
                return {**self.packet_capture_status(), "recovered_stale": int(recovered)}
            except BaseException:
                self._release_packet_capture(disable=capture_changed)
                raise

    def _packet_capture_is_stale(self, shared: _Shared) -> bool:
        if int(shared.packet_flags) & _PACKET_CAPTURE_HAS_LEASE:
            return True  # Caller has acquired the lease, so no previous owner remains.
        # Older clients have no lease. Recover only an overflowing ring whose
        # read cursor actually stays stalled; leave idle/active legacy capture alone.
        flags, read = int(shared.packet_flags), int(shared.packet_read_seq)
        capacity = int(shared.packet_event_capacity)
        if not capacity or int(shared.packet_write_seq) - read <= capacity:
            return False
        time.sleep(0.75)
        return bool(shared.packet_enabled and int(shared.packet_flags) == flags
                    and int(shared.packet_read_seq) == read
                    and int(shared.packet_write_seq) - read > capacity)

    def _release_packet_capture(self, *, disable: bool = True) -> None:
        if not self._packet_capture_lease:
            return
        if disable and self.ready and self._shared is not None:
            self._shared.packet_enabled = 0
        self._kernel32.CloseHandle(self._packet_capture_lease)
        self._packet_capture_lease = None

    def packet_capture_stop(self) -> dict[str, int]:
        with self._packet_capture_lock:
            if not self.ready:
                raise RuntimeError("bridge 尚未 open")
            self._release_packet_capture()
            return self.packet_capture_status()

    def packet_capture_status(self) -> dict[str, int]:
        with self._packet_capture_lock:
            return self._packet_capture_status_locked()

    def _packet_capture_status_locked(self) -> dict[str, int]:
        if not self.ready or self._shared is None:
            raise RuntimeError("bridge 尚未 open")
        shared = self._shared
        return {
            "enabled": int(shared.packet_enabled),
            "flags": int(shared.packet_flags) & _PACKET_CAPTURE_FLAGS,
            "max_payload": int(shared.packet_max_payload),
            "event_capacity": int(shared.packet_event_capacity),
            "event_size": int(shared.packet_event_size),
            "hook_status": int(shared.packet_hook_status),
            "hook_count": int(shared.packet_hook_count),
            "patch_count": int(shared.packet_reserved),
            "write_seq": int(shared.packet_write_seq),
            "read_seq": int(shared.packet_read_seq),
            "dropped": int(shared.packet_dropped),
        }

    def read_packet_events(self, *, limit: int = 128) -> tuple[list[PacketEvent], dict[str, int]]:
        """Read new events in sequence order and advance the shared read cursor."""
        with self._packet_capture_lock:
            return self._read_packet_events_locked(limit=limit)

    def _read_packet_events_locked(self, *, limit: int) -> tuple[list[PacketEvent], dict[str, int]]:
        if not self.ready or self._shared is None:
            raise RuntimeError("bridge 尚未 open")
        shared = self._shared
        capacity = min(int(shared.packet_event_capacity), PACKET_EVENT_CAPACITY)
        event_size = int(shared.packet_event_size)
        if event_size != PACKET_EVENT_SIZE:
            raise RuntimeError(f"bridge packet event size 不匹配: {event_size} != {PACKET_EVENT_SIZE}")
        limit = max(1, min(int(limit), capacity))
        write_seq = int(shared.packet_write_seq)
        read_seq = int(shared.packet_read_seq)
        first_seq = max(read_seq + 1, write_seq - capacity + 1)
        lost_before_read = max(0, first_seq - (read_seq + 1))
        if first_seq > read_seq + 1:
            read_seq = first_seq - 1
        last_seq = min(write_seq, read_seq + limit)
        events: list[PacketEvent] = []
        for sequence in range(read_seq + 1, last_seq + 1):
            index = sequence % capacity
            base = ctypes.addressof(shared) + _Shared.packet_events.offset + index * event_size
            event = ctypes.cast(base, ctypes.POINTER(_PacketEvent)).contents
            if int(event.sequence) != sequence:
                continue
            captured = min(max(0, int(event.captured_len)), PACKET_MAX_PAYLOAD)
            events.append(
                PacketEvent(
                    sequence=sequence,
                    timestamp_us=int(event.timestamp_us),
                    direction=PACKET_DIRECTIONS.get(int(event.direction), "unknown"),
                    api=PACKET_APIS.get(int(event.api), "unknown"),
                    flags=int(event.flags),
                    socket=int(event.socket),
                    thread_id=int(event.thread_id),
                    payload_len=int(event.payload_len),
                    captured_len=captured,
                    return_value=int(event.return_value),
                    error_code=int(event.error_code),
                    local_addr=bytes(event.local_addr),
                    remote_addr=bytes(event.remote_addr),
                    payload=bytes(event.payload[:captured]),
                )
            )
        shared.packet_read_seq = last_seq
        if lost_before_read:
            self.log(f"packet ring 已覆盖 {lost_before_read} 条事件")
        return events, self.packet_capture_status()

    def claim_mail(self, *, scene_address: int, mail_id: int, concurrency: int, timeout: float = 12.0) -> str:
        """Dispatch a bounded burst through ``MailMessage.GetMailItem``."""
        if not 0x10000 <= int(scene_address) < 0x0000800000000000:
            raise ValueError("scene_address 不合法")
        if not 0 < int(mail_id) <= 0x7FFF_FFFF_FFFF_FFFF:
            raise ValueError("mail_id 不合法")
        if not 1 <= int(concurrency) <= 64:
            raise ValueError("并发数必须在 1 到 64 之间")
        with self._command_guard():
            self._send_locked(
                CMD_MAIL_CLAIM,
                timeout=timeout,
                arguments=(int(scene_address), int(mail_id), int(concurrency)),
            )
            shared = self._shared
            assert shared is not None
            length = min(max(0, int(shared.response_len)), len(shared.response))
            return bytes(shared.response[:length]).decode("utf-8", errors="replace") if length else ""

    def reflect_class(self, class_name: str, *, timeout: float = 8.0) -> str:
        """Return one loaded IL2CPP class as JSON (class address + field offsets)."""
        self._require_capability(CAP_CLASS_REFLECT, "类反射")
        name = str(class_name).strip()
        if not name:
            raise ValueError("类名不能为空")
        raw = name.encode("utf-8")
        if len(raw) > 191:
            raise ValueError("类名过长（最多 191 字节）")
        with self._command_guard():
            shared = self._shared
            assert shared is not None
            self._send_locked(CMD_CLASS_REFLECT, timeout=timeout, note=raw)
            length = min(max(0, int(shared.response_len)), len(shared.response))
            if not length:
                raise RuntimeError("bridge 未返回类反射数据")
            return bytes(shared.response[:length]).decode("utf-8", errors="replace")

    def _require_ui_control(self, label: str) -> None:
        if self.build_id < UI_CONTROL_BUILD:
            raise RuntimeError(f"当前桥接缺少{label}接口，请完整重启游戏和助手")

    def _ui_json(self, command: int, *, timeout: float, label: str,
                 arguments: tuple[int, int, int] = (0, 0, 0),
                 note: bytes | None = None) -> dict[str, object]:
        raw = self._response(command, timeout=timeout, label=label,
                             arguments=arguments, note=note)
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"{label}返回了无效 JSON") from exc
        if not isinstance(value, dict):
            raise RuntimeError(f"{label}返回格式不是对象")
        return value

    def ui_state(self, *, timeout: float = 10.0) -> dict[str, object]:
        """读取标题、登录、公告、区服、选角或游戏阶段，以及可见角色。"""
        self._require_ui_control("界面状态")
        return self._ui_json(CMD_UI_STATE, timeout=timeout, label="界面状态")

    def ui_login(self, *, account: str, password: str,
                 timeout: float = 12.0) -> dict[str, object]:
        """填写登录组件并触发登录按钮；返回中不包含账号或密码。"""
        self._require_ui_control("界面登录")
        user, secret = str(account), str(password)
        if not user or not secret:
            raise ValueError("账号和密码不能为空")
        raw_user, raw_secret = user.encode("utf-8"), secret.encode("utf-8")
        if any(value <= 0x1F or value == 0x7F for value in raw_user + raw_secret):
            raise ValueError("账号或密码包含不支持的控制字符")
        note = raw_user + b"\x1f" + raw_secret
        if len(note) > 191:
            raise ValueError("账号和密码的 UTF-8 总长度最多 191 字节")
        return self._ui_json(CMD_UI_LOGIN, timeout=timeout, label="界面登录", note=note)

    def ui_open_login(self, *, timeout: float = 10.0) -> dict[str, object]:
        """Click the title screen's 登录 button and open the account form."""
        self._require_ui_control("标题页登录入口")
        return self._ui_json(CMD_UI_OPEN_LOGIN, timeout=timeout, label="标题页登录入口")

    def ui_start_game(self, *, timeout: float = 12.0) -> dict[str, object]:
        """Invoke the bound 开始游戏 handler; the caller waits for the role page."""
        self._require_ui_control("开始游戏")
        return self._ui_json(CMD_UI_START_GAME, timeout=timeout, label="开始游戏")

    def ui_close_notice(self, *, timeout: float = 10.0) -> dict[str, object]:
        """触发当前开服公告的关闭按钮。"""
        self._require_ui_control("关闭公告")
        return self._ui_json(CMD_UI_CLOSE_NOTICE, timeout=timeout, label="关闭公告")

    def ui_select_role(self, *, role_name: str | None = None,
                       index: int | None = None,
                       timeout: float = 12.0) -> dict[str, object]:
        """按角色名或零基索引选择当前选角页中的唯一角色。"""
        self._require_ui_control("选择角色")
        if (role_name is None) == (index is None):
            raise ValueError("role_name 和 index 必须且只能提供一个")
        if role_name is not None:
            note = str(role_name).encode("utf-8")
            if not note or len(note) > 191:
                raise ValueError("角色名长度必须在 1 到 191 字节之间")
            arguments = (0, 0, 0)
        else:
            selected = int(index)
            if not 0 <= selected < 32:
                raise ValueError("角色索引必须在 0 到 31 之间")
            note = None
            # argument1 明确表示按零基序号选择，不再依赖共享 note 文本判断。
            arguments = (selected, 1, 0)
        return self._ui_json(CMD_UI_SELECT_ROLE, timeout=timeout,
                             label="选择角色", arguments=arguments, note=note)

    def ui_enter_game(self, *, timeout: float = 12.0) -> dict[str, object]:
        """对当前已选角色触发进入游戏。"""
        self._require_ui_control("进入游戏")
        return self._ui_json(CMD_UI_SELECT_ROLE, timeout=timeout,
                             label="进入游戏", arguments=(0, 0, 1))

    def mail_claim_all(self, *, timeout: float = 10.0) -> str:
        """调用当前打开的邮件窗口的一键领取；不删除邮件。"""
        if self.build_id < 2026112907:
            raise RuntimeError("当前桥接缺少邮件一键领取接口，请重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "邮件一键领取")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="邮件一键领取",
                              arguments=(0, 0, 14))

    def privilege_claim_once(self, *, scene_address: int, config_id: int, timeout: float = 10.0) -> str:
        """实机研究：派发一次特权卡每日领取请求。"""
        if self.build_id < 2026112906:
            raise RuntimeError("当前桥接缺少特权卡领取接口，请重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "特权卡领取")
        scene, config = int(scene_address), int(config_id)
        if not 0x10000 <= scene < 0x0000800000000000 or config not in (101, 102, 103, 104):
            raise ValueError("特权卡领取场景或配置无效")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="特权卡领取",
                              arguments=(scene, config, 13))

    def chat_send(self, *, scene_address: int, channel: int, text: str,
                  target_unit_id: int = 0, timeout: float = 10.0) -> str:
        """派发一次聊天发送；私聊需 target_unit_id，返回仅表示客户端已派发。"""
        if self.build_id < CHAT_SEND_BUILD:
            raise RuntimeError("当前桥接缺少聊天发送接口，请重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "聊天发送")
        scene, channel, target = int(scene_address), int(channel), int(target_unit_id)
        content = str(text)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("聊天发送场景地址无效")
        if channel <= 0 or not content.strip():
            raise ValueError("聊天发送频道或内容无效")
        if channel == 8 and target <= 0:
            raise ValueError("私聊发送需要目标 unit_id")
        if target < 0:
            raise ValueError("聊天发送目标 unit_id 无效")
        payload = f"{channel}|{target}|{content}".encode("utf-8")
        if len(payload) > 190:
            raise ValueError("聊天内容过长（最多 190 字节 UTF-8）")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="聊天发送",
                              arguments=(scene, 0, 18), note=payload)

    def remote_grocery_buy(self, *, scene_address: int, config_id: int, count: int, npc_id: int,
                           timeout: float = 10.0) -> str:
        """派发一次指定 NPC 的杂货购买请求，服务端结果需在游戏中核实。"""
        if self.build_id < 2026113003:
            raise RuntimeError("当前桥接缺少远程购买接口，请重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "远程购买")
        scene, config, qty, npc = int(scene_address), int(config_id), int(count), int(npc_id)
        if not 0x10000 <= scene < 0x0000800000000000 or config <= 0 or not 1 <= qty <= 999 or npc <= 0:
            raise ValueError("远程购买参数无效")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="远程购买",
                              arguments=(scene, config, 16), note=f"{qty} {npc}".encode("ascii"))

    def deal_agree(self, *, scene_address: int, accept: bool = True,
                   timeout: float = 5.0) -> str:
        """接受/拒绝玩家的交易请求；返回仅表示已派发。"""
        if self.build_id < DEAL_ACTION_BUILD:
            raise RuntimeError("当前桥接缺少自动交易接口，请重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "自动交易")
        scene = int(scene_address)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("交易场景地址无效")
        from tools.live_deal import REQUEST_STATE_ACCEPT, REQUEST_STATE_REFUSE

        state = REQUEST_STATE_ACCEPT if accept else REQUEST_STATE_REFUSE
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="交易请求应答",
                              arguments=(scene, state, 20))

    def deal_session(self, *, scene_address: int, state: int, partner_id: int = 0,
                     timeout: float = 5.0) -> str:
        """锁定/解锁/确认/取消交易；state 取 TradeSessionState 数值。"""
        if self.build_id < DEAL_ACTION_BUILD:
            raise RuntimeError("当前桥接缺少自动交易接口，请重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "自动交易")
        scene, value = int(scene_address), int(state)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("交易场景地址无效")
        if not 0 <= value <= 7:
            raise ValueError("交易会话状态无效")
        from tools.live_deal import SESSION_STATE_LOCK, SESSION_STATE_UNLOCK, SESSION_STATE_CONFIRM

        if value in (SESSION_STATE_LOCK, SESSION_STATE_UNLOCK, SESSION_STATE_CONFIRM):
            if self.build_id < DEAL_PANEL_BUILD:
                raise RuntimeError("交易锁定和确认需要新版桥接，请完整重启游戏和助手")
            partner = int(partner_id)
            if not 0 < partner <= 0x7fffffffffffffff:
                raise ValueError("交易对象无效")
            return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="交易会话",
                                  arguments=(scene, value, 21), note=str(partner).encode("ascii"))
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="交易会话",
                              arguments=(scene, value, 21))

    def deal_put_item(self, *, scene_address: int, item_id: int, count: int,
                      timeout: float = 5.0) -> str:
        """把背包物品放进交易；item_id 是 Sining.Item.Id。"""
        if self.build_id < DEAL_ACTION_BUILD:
            raise RuntimeError("当前桥接缺少自动交易接口，请重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "自动交易")
        scene, item, qty = int(scene_address), int(item_id), int(count)
        if not 0x10000 <= scene < 0x0000800000000000 or item <= 0:
            raise ValueError("交易场景或物品 Id 无效")
        if not 1 <= qty <= 999999:
            raise ValueError("交易放入数量无效")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="交易放入物品",
                              arguments=(scene, item, 22), note=str(qty).encode("ascii"))

    def deal_remove_item(self, *, scene_address: int, item_id: int,
                         timeout: float = 5.0) -> str:
        """把交易里的物品取回；item_id 是交易列表中物品的 Id。"""
        if self.build_id < DEAL_ACTION_BUILD:
            raise RuntimeError("当前桥接缺少自动交易接口，请重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "自动交易")
        scene, item = int(scene_address), int(item_id)
        if not 0x10000 <= scene < 0x0000800000000000 or item <= 0:
            raise ValueError("交易场景或物品 Id 无效")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="交易取回物品",
                              arguments=(scene, item, 23))

    def remote_synthesis(self, *, scene_address: int, config_id: int, count: int,
                         bound: bool, timeout: float = 10.0) -> str:
        """派发秘籍或宝石兑换；返回仅表示派发状态。"""
        if self.build_id < 2026113001:
            raise RuntimeError("当前桥接缺少远程兑换接口，请重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "远程兑换")
        scene, config, qty = int(scene_address), int(config_id), int(count)
        if not 0x10000 <= scene < 0x0000800000000000 or config <= 0 or not 1 <= qty <= 999 or not isinstance(bound, bool):
            raise ValueError("远程兑换参数无效")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="远程兑换",
                              arguments=(scene, config, 15), note=f"{qty} {int(bound)}".encode("ascii"))

    def battle_synthesis(self, *, scene_address: int, config_id: int, count: int,
                         timeout: float = 10.0) -> str:
        """派发一次绑定战令券兑换；结果不明时不得重发。"""
        if self.build_id < 2026112903:
            raise RuntimeError("当前桥接不支持战令兑换，请重启游戏以加载新版本")
        self._require_capability(CAP_DUNGEON_DOOR, "战令兑换")
        scene, config, qty = int(scene_address), int(config_id), int(count)
        limits = {661003: 6, 661004: 6, 661005: 6, 661006: 6, 661007: 6,
                  661008: 5, 661017: 37, 661018: 37}
        if not 0x10000 <= scene < 0x0000800000000000 or config not in limits or not 1 <= qty <= limits[config]:
            raise ValueError("战令兑换场景、商品或数量无效")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="战令兑换",
                              arguments=(scene, config, 12), note=str(qty).encode("ascii"))

    def privilege_synthesis(self, *, scene_address: int, config_id: int, count: int,
                            timeout: float = 10.0) -> str:
        """派发绑定积分券兑换；结果不明时不得重发。"""
        if self.build_id < 2026112905:
            raise RuntimeError("当前桥接缺少积分券兑换接口，请重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "积分券兑换")
        from tools.privilege_catalog import load_privilege_catalog
        # 限购以客户端配置为准（每天重置），不再使用写死的旧上限。
        limits = {int(row["id"]): int(row["limit"]) for row in load_privilege_catalog()}
        scene, config, qty = int(scene_address), int(config_id), int(count)
        if not 0x10000 <= scene < 0x0000800000000000 or config not in limits or not 1 <= qty <= limits[config]:
            raise ValueError("积分券兑换场景、商品或数量无效")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="积分券兑换",
                              arguments=(scene, config, 12), note=str(qty).encode("ascii"))

    def battle_synthesis_research_once(self, *, scene_address: int, timeout: float = 10.0) -> str:
        """仅供实机研究：发起一次绑定古墓令兑换；调用前须独占监听 RPC。"""
        if self.build_id < 2026112902:
            raise RuntimeError("当前桥接缺少兑换研究接口，请先重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "兑换研究")
        scene = int(scene_address)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("场景地址不合法")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="兑换研究",
                              arguments=(scene, 0, 11))

    def change_map_line(self, *, scene_address: int, line: int, timeout: float = 10.0,
                        may_dispatch: Callable[[], bool] | None = None) -> str:
        """调用游戏 TransferMessage.ChangeMapLine，返回只表示派发状态。"""
        if self.build_id < 2026120801:
            raise RuntimeError("当前 bridge 不支持切线，请重启游戏加载新版")
        self._require_capability(CAP_DUNGEON_DOOR, "切线")
        scene, target = int(scene_address), int(line)
        if not 0x10000 <= scene < 0x0000800000000000 or not 1 <= target <= 0x7fffffff:
            raise ValueError("场景地址或线路号无效")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="切线",
                              arguments=(scene, target, 17), may_dispatch=may_dispatch)

    def mining_action(self, *, scene_address: int, unit_address: int = 0,
                      probe: bool = False, timeout: float = 5.0,
                      may_dispatch: Callable[[], bool] | None = None) -> str:
        """核实采矿入口或点击指定矿物；派发不代表采集成功。"""
        if self.build_id < MINING_BUILD:
            raise RuntimeError("当前游戏仍使用旧采矿校验，请重启游戏和助手以加载修复版桥接")
        self._require_capability(CAP_DUNGEON_DOOR, "采矿交互")
        scene, unit = int(scene_address), int(unit_address)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("scene 地址不合法")
        if not probe and not 0x10000 <= unit < 0x0000800000000000:
            raise ValueError("矿物地址不合法")
        with self._command_guard():
            if may_dispatch is not None and not may_dispatch():
                raise RuntimeError("野矿已停止，采集请求未派发")
            self._send_locked(CMD_DUNGEON_DOOR, timeout=timeout,
                              arguments=(scene, unit, 19), note=b"probe" if probe else b"start")
            shared = self._shared
            assert shared is not None
            length = min(max(0, int(shared.response_len)), len(shared.response))
            return bytes(shared.response[:length]).decode("utf-8", errors="replace") if length else ""

    def dungeon_door(self, *, scene_address: int, unit_address: int,
                     mode: str = "dialog", timeout: float = 10.0) -> str:
        """主线程对指定传送门执行点击对话，或点击唯一可见的进入按钮。"""
        self._require_capability(CAP_DUNGEON_DOOR, "副本自动进门")
        if mode not in ("dialog", "enter"):
            raise ValueError("进门模式必须是 dialog 或 enter")
        if not all(0x10000 <= int(v) < 0x0000800000000000
                   for v in (scene_address, unit_address)):
            raise ValueError("场景或传送门地址不合法")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="副本进门",
                              arguments=(int(scene_address), int(unit_address),
                                         0 if mode == "dialog" else 1))

    def revive(self, *, scene_address: int, hero_address: int, timeout: float = 10.0) -> str:
        """读取游戏复活界面倒计时；仅在免费复活就绪后派发一次复活请求。"""
        self._require_capability(CAP_DUNGEON_DOOR, "复活")
        scene, hero = int(scene_address), int(hero_address)
        if any(not 0x10000 <= value < 0x0000800000000000 for value in (scene, hero)):
            raise ValueError("scene 或 hero 地址不合法")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="复活",
                              arguments=(scene, hero, 4))

    def bag_lock(self, *, scene_address: int, item_address: int, item_id: int, role_id: int,
                 timeout: float = 10.0) -> str:
        """锁定一件已验证的背包装备；返回派发结果，调用方须回读。"""
        if self.build_id < 2026112706:
            raise RuntimeError("当前桥接缺少游戏锁定回调支持，请重启游戏以加载新版本")
        self._require_capability(CAP_BAG_LOCK, "背包装备锁定")
        scene, item, identity, role = int(scene_address), int(item_address), int(item_id), int(role_id)
        if any(not 0x10000 <= value < 0x0000800000000000 for value in (scene, item)):
            raise ValueError("scene 或 item 地址不合法")
        if not 0 < identity <= 0x7fff_ffff_ffff_ffff:
            raise ValueError("物品 ID 不合法")
        if not 0 < role <= 0x7fff_ffff_ffff_ffff:
            raise ValueError("角色 ID 不合法")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="装备锁定",
                              arguments=(scene, item, 5), note=f"{identity},{role}".encode("ascii"))

    def bag_lock_direct(self, *, scene_address: int, item_address: int, item_id: int,
                        role_id: int, timeout: float = 10.0) -> str:
        """Start one direct lock request; poll separately and never retry an unknown result."""
        if self.build_id < 2026112801:
            raise RuntimeError("当前桥接不支持无窗口锁定")
        self._require_capability(CAP_BAG_LOCK, "无窗口装备锁定")
        scene, item, identity, role = map(int, (scene_address, item_address, item_id, role_id))
        if any(not 0x10000 <= value < 0x0000800000000000 for value in (scene, item)):
            raise ValueError("scene 或 item 地址不合法")
        if any(not 0 < value <= 0x7fff_ffff_ffff_ffff for value in (identity, role)):
            raise ValueError("物品 ID 或角色 ID 不合法")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="无窗口装备锁定",
                              arguments=(scene, item, 8), note=f"{identity},{role}".encode("ascii"))

    def bag_lock_direct_status(self, *, timeout: float = 10.0) -> str:
        """Poll the sole pending request; this never sends another lock request."""
        if self.build_id < 2026112801:
            raise RuntimeError("当前桥接不支持无窗口锁定")
        self._require_capability(CAP_BAG_LOCK, "无窗口装备锁定")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="锁定结果",
                              arguments=(0, 0, 9))

    def repair_all(self, *, scene_address: int, role_id: int, snapshot_hash: int,
                   timeout: float = 10.0) -> str:
        """派发高级修理；只表示调用已派发，调用方必须回读。"""
        if self.build_id < 2026112705:
            raise RuntimeError("当前桥接版本缺少修理前最终状态校验，请重启游戏以加载新版本")
        self._require_capability(CAP_REPAIR_ALL, "随身修理")
        scene, role, fingerprint = int(scene_address), int(role_id), int(snapshot_hash)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("scene 地址不合法")
        if not 0 < role <= 0x7fff_ffff_ffff_ffff or not 0 <= fingerprint <= 0xffff_ffff_ffff_ffff:
            raise ValueError("角色 ID 或快照校验值不合法")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="装备修理",
                              arguments=(scene, role, 6), note=str(fingerprint).encode("ascii"))

    def sell_one(self, *, scene_address: int, item_address: int, ui_address: int,
                 role_id: int, item_id: int, snapshot_hash: int, timeout: float = 10.0) -> str:
        """单件请求；必须由调用方先验证保留词条，并在操作后回读。"""
        if self.build_id < 2026112802:
            raise RuntimeError("当前桥接版本缺少出售回调，请重启游戏以加载新版本")
        self._require_capability(CAP_BAG_LOCK, "装备处理")
        scene, item, ui = int(scene_address), int(item_address), int(ui_address)
        if not ui and self.build_id < 2026112804:
            raise RuntimeError("当前桥接不支持无窗口出售")
        role, identity, fingerprint = int(role_id), int(item_id), int(snapshot_hash)
        if any(not 0x10000 <= value < 0x0000800000000000 for value in (scene, item)) or (ui and not 0x10000 <= ui < 0x0000800000000000):
            raise ValueError("scene、item 或 UI 地址不合法")
        if not (0 < role <= 0x7fff_ffff_ffff_ffff and 0 < identity <= 0x7fff_ffff_ffff_ffff
                and 0 <= fingerprint <= 0xffff_ffff_ffff_ffff):
            raise ValueError("角色、物品或词条校验值不合法")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="装备出售",
                              arguments=(scene, item, 7),
                              note=f"{role},{identity},{ui},{fingerprint}".encode("ascii"))

    def sell_one_status(self, *, timeout: float = 10.0) -> str:
        if self.build_id < 2026112802:
            raise RuntimeError("当前桥接版本缺少出售回调")
        self._require_capability(CAP_BAG_LOCK, "装备出售结果")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="装备出售结果",
                              arguments=(0, 0, 10))

    def dungeon_exit(self, *, scene_address: int, ui_address: int, confirm: bool = False, timeout: float = 10.0) -> str:
        """主线程调用当前副本面板 OutCopy，原生端再次校验整本怪物已清零。"""
        self._require_capability(CAP_DUNGEON_EXIT, "清完自动退本")
        if not all(0x10000 <= int(value) < 0x0000800000000000
                   for value in (scene_address, ui_address)):
            raise ValueError("场景或副本面板地址不合法")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="副本退本",
                              arguments=(int(scene_address), int(ui_address), 3 if confirm else 2))

    def probe_ground_height(self, x: float, z: float, *, timeout: float = 1.0) -> dict:
        """Read the first downward collision; never moves the player."""
        if self.build_id < 2026120602:
            raise RuntimeError("地面高度查询需要新版桥接")
        x, z = float(x), float(z)
        if not math.isfinite(x) or not math.isfinite(z) or max(abs(x), abs(z)) > 100000:
            raise ValueError("地面查询坐标无效")
        raw = self._response(CMD_TASK_ACTION, timeout=timeout, label="地面高度",
                             arguments=(0, 0, 90), note=f"{x:.4f},{z:.4f}".encode("ascii"))
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError("地面查询返回无效")
        return result

    def task_action(
        self,
        *,
        scene_address: int,
        npc_unit_id: int = 0,
        mode: str = "probe",
        task_config_id: int = 0,
        server_task_id: int = 0,
        reward_item_id: int = 0,
        timeout: float = 10.0,
    ) -> str:
        """调用热更 ``Sining.TaskMessage`` 的接取/提交任务。

        mode: ``probe`` 只返回方法签名；``accept`` 调 ``TaskGet``；
        ``submit`` 调 ``TaskSubmitTask``。NPC 参数是运行时 unit_id。
        """
        self._require_capability(CAP_TASK_ACTION, "远程任务")
        modes = {"probe": 0, "accept": 1, "submit": 2}
        if mode not in modes:
            raise ValueError(f"不支持的任务模式: {mode}")
        scene = int(scene_address)
        if mode != "probe" and not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("scene 地址不合法")
        npc = int(npc_unit_id)
        if mode != "probe" and not 0 < npc <= 0x7FFF_FFFF_FFFF_FFFF:
            raise ValueError("NPC unit_id 不合法")
        spec = f"{int(task_config_id)},{int(server_task_id)},{int(reward_item_id)}".encode("utf-8")
        with self._command_guard():
            shared = self._shared
            assert shared is not None
            self._send_locked(
                CMD_TASK_ACTION,
                timeout=timeout,
                note=spec,
                arguments=(scene, npc, modes[mode]),
            )
            length = min(max(0, int(shared.response_len)), len(shared.response))
            return bytes(shared.response[:length]).decode("utf-8", errors="replace") if length else ""

    def gang_resource_receive(self, *, scene_address: int, timeout: float = 10.0) -> str:
        """发送一次收集资源领取请求；返回 dispatched 不代表服务端完成。"""
        if self.build_id < 2026112901:
            raise RuntimeError("帮会任务需要新版桥接，请重启游戏并重新连接")
        self._require_capability(CAP_TASK_ACTION, "帮会任务")
        if not 0x10000 <= int(scene_address) < 0x0000800000000000:
            raise ValueError("scene 地址不合法")
        return self._response(CMD_TASK_ACTION, timeout=timeout, label="帮会收集任务",
                              arguments=(int(scene_address), 7104, 3))

    def gang_visit_receive(self, *, scene_address: int, timeout: float = 10.0) -> str:
        """领取拜访名士；7006 来自游戏 GangTaskConfigData。"""
        if self.build_id < 2026120802:
            raise RuntimeError("帮会拜访领取需要新版桥接，请重启游戏并重新连接")
        self._require_capability(CAP_TASK_ACTION, "帮会任务")
        if not 0x10000 <= int(scene_address) < 0x0000800000000000:
            raise ValueError("scene 地址不合法")
        return self._response(CMD_TASK_ACTION, timeout=timeout, label="帮会拜访任务",
                              arguments=(int(scene_address), 7006, 3))

    def gang_task_info(self, *, scene_address: int, timeout: float = 10.0) -> str:
        """后台请求刷新帮会任务信息；派发成功不代表服务端已响应。"""
        if self.build_id < 2026113004:
            raise RuntimeError("后台查询帮会任务需要新版桥接，请重启游戏并重新连接")
        self._require_capability(CAP_TASK_ACTION, "帮会任务信息")
        scene = int(scene_address)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("scene 地址不合法")
        return self._response(CMD_TASK_ACTION, timeout=timeout, label="帮会任务信息",
                              arguments=(scene, 0, 4))

    def task_give_up(self, *, scene_address: int, task_id: int, timeout: float = 10.0) -> str:
        """发送一次放弃指定任务请求；需回读任务状态确认结果。"""
        if self.build_id < 2026120601:
            raise RuntimeError("放弃任务需要新版桥接，请重启游戏并重新连接")
        self._require_capability(CAP_TASK_ACTION, "放弃任务")
        scene, task = int(scene_address), int(task_id)
        if not 0x10000 <= scene < 0x0000800000000000 or not 0 < task < 2**63:
            raise ValueError("场景或任务 ID 不合法")
        return self._response(CMD_TASK_ACTION, timeout=timeout, label="放弃任务",
                              arguments=(scene, task, 5))

    def enum_classes(self, keyword: str, *, timeout: float = 20.0) -> str:
        """按关键字枚举已加载程序集中的 il2cpp 类（只读）。"""
        self._require_capability(CAP_ENUM_CLASSES, "类枚举")
        text = str(keyword or "").strip()
        if not text:
            raise ValueError("类枚举关键字不能为空")
        raw = text.encode("utf-8")
        if len(raw) > 191:
            raise ValueError("类枚举关键字过长（最多 191 字节）")
        with self._command_guard():
            shared = self._shared
            assert shared is not None
            self._send_locked(CMD_ENUM_CLASSES, timeout=timeout, note=raw)
            length = min(max(0, int(shared.response_len)), len(shared.response))
            if not length:
                raise RuntimeError("bridge 未返回类枚举数据")
            return bytes(shared.response[:length]).decode("utf-8", errors="replace")

    def load_scene(
        self,
        scene: str,
        resource: str = "",
        map_id: int = 0,
        *,
        manager_address: int = 0,
        timeout: float = 30.0,
    ) -> str:
        """实验性强制切场景：主线程调用 LoadSceneManager.LoadScene。

        ``scene``/``resource`` 来自 MapConfig/``map_names.json``；
        ``manager_address`` 为 0 时由 bridge 自动发现 LoadSceneManager。
        该能力仅用于跨地图调研，不代表服务端状态会同步。
        """
        self._require_capability(CAP_LOAD_SCENE, "场景切换")
        scene_bytes = str(scene or "").strip().encode("utf-8")
        resource_bytes = str(resource or "").strip().encode("utf-8")
        if not scene_bytes:
            raise ValueError("场景名不能为空")
        if len(scene_bytes) > 512 or len(resource_bytes) > 512:
            raise ValueError("场景名/资源名过长")
        payload = scene_bytes + b"\0" + resource_bytes + b"\0" + b"\0"
        with self._command_guard():
            shared = self._shared
            if not self.ready or shared is None:
                raise RuntimeError("bridge 尚未 open")
            ctypes.memmove(
                ctypes.addressof(shared) + _Shared.response.offset, payload, len(payload)
            )
            self._send_locked(
                CMD_LOAD_SCENE,
                timeout=timeout,
                arguments=(int(manager_address), len(payload), int(map_id)),
            )
            length = min(max(0, int(shared.response_len)), len(shared.response))
            return bytes(shared.response[:length]).decode("utf-8", errors="replace")

    @trading_trace.bridge_entry
    def trading_buy(self, *, scene_address: int, record_id: int, config_id: int,
                    count: int, version: int, price: int, money_type: int,
                    remain_time: int = 0, is_equip: bool = False, timeout: float = 8.0,
                    dispatch_deadline: float | None = None) -> str:
        """发送一次购买请求；返回仅表示已派发，不表示交易成功。"""
        if self.build_id < 2026112807:
            raise RuntimeError("购买需要新版 bridge，请重启游戏和助手")
        if not 0x10000 <= int(scene_address) < 0x0000800000000000:
            raise ValueError("场景地址无效")
        if not 0 < int(record_id) <= 0x7fffffffffffffff or not 0 < int(config_id) <= 0x7fffffff:
            raise ValueError("交易记录或商品编号无效")
        if not 1 <= int(count) <= 0x7fffffff or (is_equip and int(count) != 1):
            raise ValueError("购买数量无效")
        if not 1 <= int(price) <= 0x7fffffff or not 0 <= int(version) <= 0x7fffffff or not 0 <= int(money_type) <= 0x7fffffff or not 0 <= int(remain_time) <= 0x7fffffffffffffff:
            raise ValueError("价格或交易信息无效")
        note = f"{record_id},{config_id},{count},{version},{price},{money_type},{remain_time},{int(bool(is_equip))}".encode("ascii")
        return self._response(CMD_TRADING_BUY, timeout=timeout, label="购买派发结果", note=note,
                              arguments=(int(scene_address), 0, 0), dispatch_deadline=dispatch_deadline)

    def trading_takeout_all(self, *, scene_address: int, timeout: float = 10.0) -> str:
        """批量提取本人交易行托管物品，返回派发状态；后续必须核对邮件和背包。"""
        if self.build_id < 2026121506:
            raise RuntimeError("批量提取需要新版 bridge，请重新编译并重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "交易行批量提取")
        scene = int(scene_address)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("交易行提取场景地址无效")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="交易行批量提取",
                              arguments=(scene, 0, 24))

    def trading_xiajia_all(self, *, scene_address: int, timeout: float = 10.0) -> str:
        """下架本人交易行全部在售挂单（挂单进入下架中）；返回派发状态。"""
        if self.build_id < 2026121702:
            raise RuntimeError("交易行下架需要新版 bridge，请重新编译并重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "交易行下架")
        scene = int(scene_address)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("交易行下架场景地址无效")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="交易行下架",
                              arguments=(scene, 0, 28))

    def trading_request_own_sell(self, *, scene_address: int, timeout: float = 10.0) -> str:
        """刷新本人交易行挂单列表（用于读取在售/下架中状态）；返回派发状态。"""
        if self.build_id < 2026121702:
            raise RuntimeError("本人挂单查询需要新版 bridge，请重新编译并重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "本人挂单查询")
        scene = int(scene_address)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("本人挂单查询场景地址无效")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="本人挂单查询",
                              arguments=(scene, 0, 29))

    def trading_no_sell(self, *, scene_address: int, record_id: int, timeout: float = 10.0) -> str:
        """回收指定挂单（对应界面“修改订单→回收”）；返回派发状态。"""
        if self.build_id < 2026121702:
            raise RuntimeError("交易行回收需要新版 bridge，请重新编译并重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "交易行回收挂单")
        scene = int(scene_address)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("交易行回收场景地址无效")
        record = int(record_id)
        if record <= 0:
            raise ValueError("交易行回收挂单编号无效")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="交易行回收挂单",
                              arguments=(scene, record, 30))

    def trading_list_item(self, *, scene_address: int, item_id: int, count: int,
                          price: int, price_version: int, dynamic_price: bool = False,
                          timeout: float = 10.0) -> str:
        """提交一次交易行上架；派发状态不代表服务端已接受，不能据此自动重发。

        dynamic_price=True 表示按游戏最低价动态定价（服务端会忽略传入 price）；
        需要按指定 price 上架时必须保持 False。
        """
        if self.build_id < 2026121613:
            raise RuntimeError("交易行上架需要新版 bridge，请重新编译并重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "交易行上架")
        scene, item, quantity, asking, version = map(
            int, (scene_address, item_id, count, price, price_version))
        flag = 1 if dynamic_price else 0
        if not 0x10000 <= scene < 0x0000800000000000 or not 0 < item <= 0x7fffffffffffffff:
            raise ValueError("上架场景或物品编号无效")
        if not 1 <= quantity <= 0x7fffffff or not 1 <= asking <= 0x7fffffff:
            raise ValueError("上架数量或价格无效")
        if not 0 <= version <= 0x7fffffff:
            raise ValueError("上架价格版本无效")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="交易行上架派发结果",
                              arguments=(scene, item, 25),
                              note=f"{quantity},{asking},{version},{flag}".encode("ascii"))

    def trading_item_price(self, *, scene_address: int, config_id: int,
                           timeout: float = 10.0) -> str:
        """请求当前物品均价与价格版本；随后用 trading_item_price_status 轮询响应。"""
        if self.build_id < 2026121611:
            raise RuntimeError("交易行均价查询需要新版 bridge，请重新编译并重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "交易行均价查询")
        scene = int(scene_address)
        config = int(config_id)
        if not 0x10000 <= scene < 0x0000800000000000 or not 1 <= config <= 0x7fffffff:
            raise ValueError("交易行均价查询参数无效")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="交易行均价查询",
                              arguments=(scene, config, 26))

    def trading_item_price_status(self, *, timeout: float = 10.0) -> str:
        """读取交易行均价查询的响应状态。"""
        if self.build_id < 2026121611:
            raise RuntimeError("交易行均价查询需要新版 bridge，请重新编译并重启游戏")
        self._require_capability(CAP_DUNGEON_DOOR, "交易行均价查询结果")
        return self._response(CMD_DUNGEON_DOOR, timeout=timeout, label="交易行均价查询结果",
                              arguments=(0, 0, 27))

    @trading_trace.bridge_entry
    def trading_item_detail(self, *, scene_address: int, config_id: int, money_type: int,
                            sort_type: int = 4, page: int = 1, timeout: float = 8.0,
                            on_game_thread: bool = False) -> str:
        """请求指定商品的明细；返回仅表示请求已派发。"""
        if self.build_id < 2026112809:
            raise RuntimeError("商品明细查询需要新版 bridge，请重启游戏和助手")
        if on_game_thread and self.build_id < TRADING_MAIN_QUERY_BUILD:
            raise RuntimeError("主线程交易行查询需要新版 bridge，请重启游戏和助手")
        scene, config, currency, sort, page = map(int, (scene_address, config_id, money_type, sort_type, page))
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("场景地址无效")
        if not 1 <= config <= 0x7fffffff or not 0 <= currency <= 0x7fffffff or not 0 <= sort <= 4 or not 1 <= page <= 9999:
            raise ValueError("商品明细查询参数无效")
        return self._response(CMD_TRADING_SEARCH, timeout=timeout, label="商品明细查询",
                              note=f"{config},{currency},{sort},{page}".encode("ascii"),
                              arguments=(scene, -0x8000000000000000, int(on_game_thread)))

    @trading_trace.bridge_entry
    def trading_search(
        self,
        *,
        scene_address: int,
        keyword: str = "",
        attribute: str = "",
        labels: tuple[str, str, str] = ("全部", "全部", "全部"),
        quality: int = 0,
        page: int = 1,
        sort_type: int = 0,
        is_equip: bool = False,
        timeout: float = 8.0,
        on_game_thread: bool = False,
    ) -> str:
        """Invoke ``Sining.TradingBankMessage.TradingBankRequestSearch``.

        三个分类标签直接传给服务端，用于装备或道具的原生分类查询；
        服务端响应由客户端写入 ``TradingBankDataComponent``，不在本调用内解析。
        """
        self._require_capability(CAP_TRADING_SEARCH, "交易行搜索")
        if on_game_thread and self.build_id < TRADING_MAIN_QUERY_BUILD:
            raise RuntimeError("主线程交易行查询需要新版 bridge，请重启游戏和助手")
        scene = int(scene_address)
        if not 0x10000 <= scene < 0x0000800000000000:
            raise ValueError("scene_address 不合法")
        quality = int(quality)
        page = int(page)
        sort_type = int(sort_type)
        if not 0 <= quality <= 10:
            raise ValueError("品质必须在 0 到 10 之间（0 表示全部）")
        if not 1 <= page <= 9999:
            raise ValueError("页码必须在 1 到 9999 之间")
        if not 0 <= sort_type <= 4:
            raise ValueError("排序类型必须在 0 到 4 之间")
        if "\n" in keyword or "\n" in attribute or "\0" in keyword or "\0" in attribute:
            raise ValueError("名称和词条不能包含换行或空字符")
        if attribute and self.build_id < 2026112805:
            raise RuntimeError("词条搜索需要新版 bridge，请重启游戏和助手")
        if len(labels) != 3 or any("\n" in str(v) or "\0" in str(v) for v in labels):
            raise ValueError("分类标签无效")
        labels = tuple(str(v or "全部") for v in labels)
        has_labels = any(v != "全部" for v in labels)
        if has_labels and self.build_id < 2026112806:
            raise RuntimeError("分类搜索需要新版 bridge，请重启游戏和助手")
        parts = [str(keyword), str(attribute)]
        if has_labels:
            parts.extend(labels)
        elif not attribute:
            parts.pop()
        raw_name = "\n".join(parts).encode("utf-8")
        if len(raw_name) > 191:
            raise ValueError("名称和词条合计过长（最多 191 字节）")
        packed = (
            (quality & 0xFF)
            | ((page & 0xFFFF) << 8)
            | ((sort_type & 0xF) << 24)
            | ((1 if is_equip else 0) << 28)
        )
        with self._command_guard():
            shared = self._shared
            assert shared is not None
            self._send_locked(
                CMD_TRADING_SEARCH,
                timeout=timeout,
                note=raw_name,
                arguments=(scene, packed, int(on_game_thread)),
            )
            length = min(max(0, int(shared.response_len)), len(shared.response))
            return bytes(shared.response[:length]).decode("utf-8", errors="replace") if length else ""

    def _response(
        self,
        command: int,
        *,
        timeout: float,
        label: str,
        arguments: tuple[int, int, int] = (0, 0, 0),
        note: bytes | None = None,
        may_dispatch: Callable[[], bool] | None = None,
        dispatch_deadline: float | None = None,
    ) -> str:
        with self._command_guard(dispatch_deadline, command):
            if may_dispatch is not None and not may_dispatch():
                raise RuntimeError(f"{label}已取消，请求未派发")
            self._send_locked(command, timeout=timeout, arguments=arguments, note=note, track_slow=False,
                              **({'dispatch_deadline': dispatch_deadline} if dispatch_deadline is not None else {}))
            shared = self._shared
            assert shared is not None
            length = min(max(0, int(shared.response_len)), len(shared.response))
            if not length:
                raise RuntimeError(f"bridge 未返回{label}数据")
            return bytes(shared.response[:length]).decode("utf-8", errors="replace")

    def _send(self, command: int, *, timeout: float) -> None:
        with self._command_guard(None, command):
            self._send_locked(command, timeout=timeout, track_slow=False)

    def _check_closing(self) -> None:
        if self._closing.is_set():
            raise RuntimeError("bridge 已关闭")

    def _send_locked(
        self,
        command: int,
        *,
        timeout: float,
        arguments: tuple[int, int, int] = (0, 0, 0),
        note: bytes | None = None,
        request_payload: bytes = b"",
        dispatch_deadline: float | None = None,
        track_slow: bool = True,
    ) -> None:
        self._check_closing()
        if command in UNSAFE_RUNTIME_COMMANDS:
            raise RuntimeError(
                f"{UNSAFE_RUNTIME_COMMANDS[command]}已临时关闭："
                "当前 bridge 仅开放稳定握手，避免触发游戏访问违规。"
            )
        # 所有命令共用同一段 shared response；上层任务可并行，但 bridge
        # 请求必须在这里串行，避免响应在读取前被下一条命令覆盖。
        if not self.ready:
            raise RuntimeError("bridge 尚未 open")
        shared = self._shared
        assert shared is not None
        kernel32 = self._kernel32
        mutex = self._command_mutex
        acquired = False
        trading_command = command in (CMD_TRADING_SEARCH, CMD_TRADING_BUY)
        trace_trading = trading_command and trading_trace.verbose_diagnostics()
        wait_started = time.monotonic()
        if mutex and kernel32 is not None:
            # WAIT_OBJECT_0=0, WAIT_ABANDONED=0x80（持有进程已退出也算拿到）。
            result = kernel32.WaitForSingleObject(
                mutex, int(max(1.0, timeout) * 1000) + 2000
            )
            acquired = int(result) in (0x0, 0x80)
            if not acquired:
                raise TimeoutError("等待 bridge 命令锁超时")
        wait_seconds = time.monotonic() - wait_started
        command_started = time.monotonic()
        try:
            # A timed-out request may still be executing. Never overwrite it,
            # including the brief interval between status and ack publication.
            deadline = time.monotonic() + timeout
            while (int(shared.status) == STATUS_PENDING or
                   int(shared.seq) != int(shared.ack_seq)):
                self._check_closing()
                if time.monotonic() >= deadline:
                    raise TimeoutError("等待 bridge 上一条命令完成超时")
                time.sleep(0.02 if dispatch_deadline is None else min(0.02, dispatch_remaining(dispatch_deadline)))
            # 等上一条命令期间可能过期；更新共享区之后不能再把它当成未发单。
            if dispatch_deadline is not None:
                dispatch_remaining(dispatch_deadline)
            if request_payload:
                if len(request_payload) > MARKER_MAX_PAYLOAD:
                    raise ValueError("bridge 请求数据过长")
                ctypes.memmove(ctypes.addressof(shared) + _Shared.response.offset,
                               request_payload, len(request_payload))
            if note is not None:
                shared.note = note
            else:
                ctypes.memset(
                    ctypes.addressof(shared) + _Shared.note.offset,
                    0,
                    _Shared.note.size,
                )
            self._sequence = max(self._sequence + 1, int(shared.seq) + 1)
            sequence = self._sequence
            if trading_command:
                # Only accept a diagnostic produced for this command, never a stale response.
                shared.response_len = 0
                if trace_trading:
                    trading_trace.emit('bridge_command_submit', game_pid=self.pid, command=command, command_seq=sequence,
                                       arguments=list(arguments), note_hex=note.hex() if note is not None else None,
                                       note_utf8=note.decode('utf-8', errors='replace') if note is not None else None)
            shared.seq = sequence
            shared.argument0 = int(arguments[0])
            shared.argument1 = int(arguments[1])
            shared.argument2 = int(arguments[2])
            shared.command = int(command)
            shared.status = STATUS_PENDING
            if kernel32 is None or not kernel32.SetEvent(self._command_event):
                raise OSError(f"bridge SetEvent 失败: {ctypes.get_last_error()}")
            while time.monotonic() < deadline:
                self._check_closing()
                status = int(shared.status)
                if status in (STATUS_OK, STATUS_ERROR) and int(shared.ack_seq) == sequence:
                    note = bytes(shared.note).split(b"\0", 1)[0].decode("utf-8", errors="replace")
                    if trace_trading:
                        trading_trace.emit('bridge_command_ack', game_pid=self.pid, command=command, command_seq=sequence,
                                           status=status, bridge_note=note)
                    if status != STATUS_OK:
                        error = RuntimeError(note or "bridge 命令返回错误")
                        if trace_trading:
                            length = min(int(shared.response_len), len(shared.response))
                            diagnostic = bytes(shared.response[:length]).decode("utf-8", errors="replace")
                            prefix = "managed_exception_stack:\n"
                            stack = diagnostic[len(prefix):] if diagnostic.startswith(prefix) else None
                            error.trading_bridge_failure = {
                                'game_pid': self.pid, 'bridge_build': self.build_id,
                                'command': command, 'command_seq': sequence,
                                'bridge_ack_status': status, 'bridge_note': note,
                                'native_capture_status': 'returned' if stack else 'no_managed_diagnostic',
                                'managed_exception_stack': stack,
                            }
                            if stack:
                                error.add_note(stack)
                        raise error
                    return
                time.sleep(0.02)
            error = TimeoutError("等待 bridge 命令超时")
            if trace_trading:
                error.trading_bridge_failure = {
                    'game_pid': self.pid, 'bridge_build': self.build_id,
                    'command': command, 'command_seq': sequence,
                    'native_capture_status': 'no_ack_before_timeout',
                }
            raise error
        finally:
            if acquired:
                kernel32.ReleaseMutex(mutex)
            cost = time.monotonic() - command_started
            if track_slow and (wait_seconds >= SLOW_COMMAND_WAIT or cost >= SLOW_COMMAND_COST):
                try:
                    # Credentials are ephemeral command input and must never enter diagnostics.
                    note_text = "" if command == CMD_UI_LOGIN else bytes(shared.note).split(
                        b"\0", 1)[0].decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001 — 诊断信息失败不影响命令
                    note_text = ""
                _record_slow_command(self.pid, command, wait_seconds, cost, note_text)


def _native_paths() -> tuple[Path, Path]:
    root = Path(__file__).resolve().parents[1]
    native = root / "native" / "bin"
    stamped = native / f"xyjz_bridge_{BUILD_ID}.dll"
    stamped_injector = native / f"xyjz_inject_{BUILD_ID}.exe"
    injector = stamped_injector if stamped_injector.is_file() else native / "xyjz_inject.exe"
    return (stamped if stamped.is_file() else native / "xyjz_bridge.dll", injector)


def pe_machine(path: Path) -> int | None:
    """Return PE machine (0x8664 is x64) without loading the file."""
    try:
        raw = path.read_bytes()
        if len(raw) < 0x40 or raw[:2] != b"MZ":
            return None
        offset = int.from_bytes(raw[0x3C:0x40], "little")
        if raw[offset:offset + 4] != b"PE\0\0":
            return None
        return int.from_bytes(raw[offset + 4:offset + 6], "little")
    except (OSError, ValueError, IndexError):
        return None


def native_architecture() -> dict[str, int | None]:
    dll, injector = _native_paths()
    return {"dll_machine": pe_machine(dll), "injector_machine": pe_machine(injector)}


def target_architecture(pid: int) -> dict[str, object]:
    """Inspect only the selected challenge process executable."""
    try:
        import psutil

        process = psutil.Process(int(pid))
        path = Path(process.exe())
        machine = pe_machine(path)
        return {"path": str(path), "machine": machine, "is_x64": machine == 0x8664}
    except Exception as exc:
        return {"path": "", "machine": None, "is_x64": False, "error": str(exc)}


def loaded_bridge_modules(pid: int) -> list[str]:
    """Return bridge DLL paths already mapped in the selected target process."""
    import psutil

    process = psutil.Process(int(pid))
    paths: set[str] = set()
    for mapping in process.memory_maps(grouped=False):
        path = str(getattr(mapping, "path", "") or "")
        name = Path(path).name.lower()
        if name.startswith("xyjz_bridge") and name.endswith(".dll"):
            paths.add(path)
    return sorted(paths, key=str.lower)


_PE_MACHINE_NAMES = {0x8664: "x64", 0x14C: "x86", 0xAA64: "arm64"}


def _machine_name(machine: int | None) -> str:
    if not machine:
        return "未知"
    return _PE_MACHINE_NAMES.get(int(machine), f"0x{int(machine):X}")


def inject(pid: int, *, log: Callable[[str], None] | None = None, timeout: float = 20.0) -> str:
    log = log or (lambda _message: None)
    dll, injector = _native_paths()
    if not dll.is_file() or not injector.is_file():
        raise FileNotFoundError(
            f"缺少 x64 native 组件，请先运行 native\\xyjz_bridge\\build_x64.bat: {dll}, {injector}"
        )
    # 架构守卫：x86 DLL 注入 x64 进程必然失败，提前给出可行动的错误，
    # 不要等注入器返回一个笼统的 LoadLibrary 失败。
    native = native_architecture()
    target = target_architecture(pid)
    for label, machine in (("DLL", native.get("dll_machine")), ("注入器", native.get("injector_machine"))):
        if machine and target.get("machine") and int(machine) != int(target["machine"]):
            raise RuntimeError(
                f"bridge 架构不匹配：native {label} 是 {_machine_name(machine)}，"
                f"目标进程是 {_machine_name(int(target['machine']))}"
                f"（{target.get('path') or '未知 exe'}）；"
                "请在 x64 工具链下用 native\\xyjz_bridge\\build_x64.bat 重建后再注入"
            )
    command = [str(injector), str(int(pid)), str(dll.resolve())]
    log(f"注入器启动: pid={pid}, dll={dll}")
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                                cwd=str(injector.parent), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"注入器超时: {exc}") from exc
    output = ((result.stdout or "") + (result.stderr or "")).strip()
    if output:
        log(output)
    if result.returncode != 0:
        raise RuntimeError(f"注入失败，exit={result.returncode}: {output or '无输出'}")
    return output


def ensure_bridge(pid: int, *, log: Callable[[str], None] | None = None, wait: float = 8.0) -> tuple[XyjzBridge, BridgeInfo]:
    log = log or (lambda _message: None)
    bridge = XyjzBridge(pid, log=log)
    try:
        bridge.open()
    except FileNotFoundError:
        bridge.close()
        loaded = loaded_bridge_modules(pid)
        if loaded:
            expected, _ = _native_paths()
            expected_path = str(expected.resolve()).casefold()
            if any(str(Path(path).resolve()).casefold() == expected_path for path in loaded):
                raise RuntimeError(
                    "当前构建 bridge 已加载但 IPC 不可用；请重启游戏后再连接。"
                    f" 已加载: {', '.join(loaded)}"
                )
            raise RuntimeError(
                "检测到旧版 bridge 已加载；为避免重复注入和游戏卡死，请完全退出并重启游戏后再连接。"
                f" 已加载: {', '.join(loaded)}"
            )
    except OSError as exc:
        bridge.close()
        raise RuntimeError(
            "已有 bridge 共享内存拒绝读写访问；该进程必须重启后，由开发面板预创建 IPC 再注入。"
        ) from exc
    else:
        try:
            info = bridge.ping()
            log(f"复用已有 bridge: module=0x{info.module_base:X}, GameAssembly=0x{info.game_assembly_base:X}")
            return bridge, info
        except (RuntimeError, TimeoutError) as exc:
            bridge.close()
            raise RuntimeError(
                "检测到已有 bridge 但版本或通信不匹配；为避免重复注入，请重启游戏后重连。"
            ) from exc
    prepare_bridge_objects(pid, log=log)
    try:
        inject(pid, log=log)
        deadline = time.monotonic() + wait
        last_error = ""
        while time.monotonic() < deadline:
            candidate = XyjzBridge(pid, log=log)
            try:
                candidate.open()
                # The panel creates the mapping before injection. Its magic
                # alone does not mean the DLL has finished initializing it.
                if candidate._shared is None or int(candidate._shared.pid) != int(pid):
                    raise RuntimeError("bridge 正在初始化")
                info = candidate.ping(timeout=max(0.01, deadline - time.monotonic()))
                log(f"bridge 握手成功: module=0x{info.module_base:X}, GameAssembly=0x{info.game_assembly_base:X}")
                return candidate, info
            except (FileNotFoundError, RuntimeError, TimeoutError) as exc:
                last_error = str(exc)
                candidate.close()
                time.sleep(0.15)
        raise TimeoutError(f"注入完成但 bridge 握手失败: {last_error}")
    finally:
        # On success the injected DLL has its own handles; on failure this
        # removes stale panel-owned objects before the next retry.
        release_prepared_objects(pid)
