"""Read-only packet capture correlation for game RPC responses."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from tools.rpc_reassembly import KcpRpcReassembler


def _varint(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            raise ValueError('truncated varint')
        byte = data[pos]
        pos += 1
        if shift == 63 and byte > 1:
            raise ValueError('invalid varint')
        value |= (byte & 127) << shift
        if not byte & 128:
            return value, pos
    raise ValueError('invalid varint')


def _decode(data: bytes) -> dict[int, list[tuple[int, int | bytes]]]:
    result = {}
    pos = 0
    while pos < len(data):
        tag, pos = _varint(data, pos)
        field, wire = tag >> 3, tag & 7
        if not field:
            raise ValueError('无效协议字段')
        if wire == 0:
            value, pos = _varint(data, pos)
        elif wire == 2:
            size, pos = _varint(data, pos)
            if size > len(data) - pos:
                raise ValueError('协议数据不完整')
            value, pos = data[pos:pos + size], pos + size
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
            if size > len(data) - pos:
                raise ValueError('协议数据不完整')
            value, pos = data[pos:pos + size], pos + size
        else:
            raise ValueError('不支持的协议字段')
        result.setdefault(field, []).append((wire, value))
    return result


def _scalar(fields, field, default=0):
    values = fields.get(field, [])
    if not values:
        return default
    if len(values) != 1 or values[0][0] != 0:
        raise ValueError('协议数字字段不唯一或类型不匹配')
    return values[0][1]


@dataclass(eq=False)
class _Pending:
    request_opcode: int
    response_opcode: int
    matches: Callable
    event: threading.Event = field(default_factory=threading.Event)
    key: tuple | None = None
    body: bytes | None = None
    error: Exception | None = None
    created_at: float = field(default_factory=time.monotonic)


class PacketRpcRouter:
    """Own one passive capture listener and correlate RPC requests and replies."""

    def __init__(self, bridge):
        self.bridge = bridge
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._pending: list[_Pending] = []
        self._early = {}
        self._thread = None
        self._closed = False
        self._failure = None
        self._owns_capture = False
        self._stop = threading.Event()

    def _start(self):
        with self._lock:
            if self._closed:
                raise RuntimeError('抓包监听已关闭')
            if self._failure:
                if self._pending or (self._thread and self._thread.is_alive()):
                    raise RuntimeError('抓包监听已中断，请稍后重试') from self._failure
                self._failure = None
                self._thread = None
                self._early.clear()
            if self._thread:
                return
            if self.bridge.packet_capture_status()['enabled']:
                raise RuntimeError('抓包缓冲区正在使用')
            status = self.bridge.packet_capture_start()
            self._owns_capture = True
            if status['hook_status'] != 3 or not status['patch_count']:
                self.bridge.packet_capture_stop()
                self._owns_capture = False
                raise RuntimeError('响应监听未就绪')
            self._sequence, self._dropped = status['read_seq'], status['dropped']
            self._thread = threading.Thread(target=self._pump, name='packet-rpc-listener', daemon=True)
            try:
                self._thread.start()
            except Exception:
                self._thread = None
                self.bridge.packet_capture_stop()
                self._owns_capture = False
                raise

    def _stop_listener(self):
        with self._lock:
            self._stop.set()
            thread = self._thread
        if thread:
            thread.join(timeout=2)
            if thread.is_alive():
                raise RuntimeError('抓包监听未能停止')
        with self._lock:
            if self._owns_capture:
                try:
                    self.bridge.packet_capture_stop()
                finally:
                    self._owns_capture = False
            self._thread = None
            self._failure = None
            self._early.clear()
            if not self._closed:
                self._stop.clear()

    def _pump(self):
        decoder = KcpRpcReassembler()
        try:
            while not self._stop.is_set():
                events, status = self.bridge.read_packet_events(limit=256)
                if not status['enabled'] or status['dropped'] != self._dropped:
                    raise RuntimeError('抓包监听中断或丢包')
                for event in events:
                    if event.sequence != self._sequence + 1:
                        raise RuntimeError('抓包监听序列不连续')
                    self._sequence = event.sequence
                    if event.flags or event.return_value < 0:
                        continue
                    for frame in decoder.feed(event.socket, event.direction, event.payload,
                                              truncated=event.captured_len < event.payload_len):
                        self._route(frame)
                self._stop.wait(.01)
        except Exception as exc:
            if not self._stop.is_set():
                with self._lock:
                    self._failure = exc
                    if self._owns_capture:
                        try:
                            self.bridge.packet_capture_stop()
                        except Exception:
                            pass
                        else:
                            self._owns_capture = False
                    for pending in self._pending:
                        pending.error = exc
                        pending.event.set()

    def _route(self, frame):
        with self._lock:
            candidates = [p for p in self._pending
                          if (frame.direction == 'send' and p.request_opcode == frame.opcode)
                          or (frame.direction == 'recv' and p.response_opcode == frame.opcode)]
            if not candidates:
                return
            fields = _decode(frame.body)
            rpc = _scalar(fields, 91)
            if not rpc:
                return
            key = (frame.socket, frame.conv, rpc)
            now = time.monotonic()
            self._early = {k: v for k, v in self._early.items() if now - v[0] < 10}
            if frame.direction == 'send':
                for pending in candidates:
                    if pending.key is not None:
                        continue
                    try:
                        matched = bool(pending.matches(fields))
                    except Exception:
                        continue
                    if not matched:
                        continue
                    pending.key = key
                    early = self._early.pop((pending.response_opcode, key), None)
                    if early and early[0] >= pending.created_at:
                        pending.body = early[1]
                        pending.event.set()
                    break
            else:
                for pending in candidates:
                    if pending.key == key:
                        pending.body = frame.body
                        pending.event.set()
                        break
                else:
                    self._early[(frame.opcode, key)] = (now, frame.body)
                    if len(self._early) > 256:
                        self._early.pop(next(iter(self._early)))

    def call(self, request_opcode, response_opcode, matches, send, *, timeout=5.0, should_stop=None):
        with self._send_lock:
            self._start()
            if should_stop and should_stop():
                raise InterruptedError('请求已停止')
            pending = _Pending(request_opcode, response_opcode, matches)
            with self._lock:
                if self._closed:
                    raise RuntimeError('抓包监听已关闭')
                if self._failure:
                    raise RuntimeError('抓包监听已中断') from self._failure
                self._pending.append(pending)
            try:
                send()
            except Exception:
                with self._lock:
                    self._pending.remove(pending)
                raise
        try:
            deadline = time.monotonic() + timeout
            while not pending.event.wait(.02):
                if should_stop and should_stop():
                    raise InterruptedError('请求已停止')
                if time.monotonic() >= deadline:
                    raise TimeoutError('等待 RPC 响应超时')
            if pending.error:
                raise RuntimeError('抓包监听中断') from pending.error
            return pending.key, pending.body
        finally:
            with self._lock:
                if pending in self._pending:
                    self._pending.remove(pending)

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for pending in self._pending:
                pending.error = RuntimeError('抓包监听已关闭')
                pending.event.set()
        self._stop_listener()
