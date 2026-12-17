"""Single packet consumer that correlates trading RPC requests and responses."""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

from tools.trading_timeout import dispatch_lock
from tools.trading_rpc_query import _decode, _scalar
from tools.trading_rpc_reassembly import KcpRpcReassembler
from tools import trading_diagnostics as trace


_TRADING_REQUESTS = (2_000_185, 2_000_186, 2_000_187)
_TRADING_RESPONSES = (10_000_185, 10_000_186, 10_000_187)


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
    trace_context: dict = field(default_factory=lambda: dict(trace.current()))


class TradingRpcRouter:
    """One capture owner and dispatcher shared by simultaneous callers."""

    def __init__(self, bridge):
        self.bridge = bridge
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._pending = []
        self._early = {}
        # Retransmitted send frames retain RpcId, including after a caller timed out.
        # Bound identities only: no raw packet retention and bounded memory use.
        self._seen_sends = {}
        self._thread = None
        self._closed = False
        self._failure = None
        self._owns_capture = False
        self._release_when_idle = False
        # Background tasks borrow one listener.  Never stop a healthy capture
        # merely because a second task starts or because one task exits.
        self._capture_leases = 0
        self._stop = threading.Event()
        self._diag_lock = threading.Lock()
        self._diag_sent = {}
        self._diag_dispatched = {}
        self._diag_send_failed = {}
        self._diag_last_rpc = {}
        self._diag_errors = {}
        self._diag_dropped = 0
        self._observed_frames = deque(maxlen=8192)

    def diagnostics(self):
        with self._diag_lock:
            return {'sent': dict(self._diag_sent), 'dispatched': dict(self._diag_dispatched),
                    'send_failed': dict(self._diag_send_failed), 'last_rpc': dict(self._diag_last_rpc),
                    'socket_errors': dict(self._diag_errors),
                    'capture_dropped': self._diag_dropped}

    def incident_snapshot(self):
        """Observe router state; this does not describe the game's internal state."""
        now = time.monotonic()
        with self._lock:
            pending = [
                {'request_id': p.trace_context.get('request_id'), 'opcode': p.request_opcode,
                 'source': p.trace_context.get('source'), 'age_ms': round((now - p.created_at) * 1000, 1),
                 'socket': p.key[0] if p.key else None, 'conv': p.key[1] if p.key else None,
                 'rpc_id': p.key[2] if p.key else None, 'response_observed': p.body is not None}
                for p in self._pending
            ]
            early_count = len(self._early)
            with self._diag_lock:
                events = tuple(self._observed_frames)
                dropped = self._diag_dropped
        rates = {}
        for seconds in (1, 10, 60):
            subset = [entry for entry in events if now - entry[0] <= seconds]
            rates[str(seconds)] = {
                'send': sum(entry[1] == 'send' for entry in subset),
                'recv': sum(entry[1] == 'recv' for entry in subset),
            }
        by_opcode = {}
        for seconds in (1, 10, 60):
            counts = {}
            for stamp, direction, opcode in events:
                if now - stamp <= seconds:
                    key = f'{direction}:{opcode}'
                    counts[key] = counts.get(key, 0) + 1
            by_opcode[str(seconds)] = counts
        return {'observation': 'assistant_capture_only', 'pending': pending, 'early_unmatched_count': early_count,
                'observed_trading_frames': rates, 'observed_frames_by_opcode': by_opcode,
                'capture_dropped': dropped, 'frame_history_limit': self._observed_frames.maxlen,
                'frame_history_saturated': len(events) == self._observed_frames.maxlen}

    def _start(self, *, recover_stale=False):
        with self._lock:
            if self._closed:
                raise RuntimeError('交易行监听已关闭')
            if self._failure:
                if self._pending or (self._thread and self._thread.is_alive()):
                    raise RuntimeError('交易行监听已中断，请稍后重试') from self._failure
                self._failure = None
                self._thread = None
                self._early.clear()
                self._seen_sends.clear()
            if self._thread:
                return
            if recover_stale:
                status = self.bridge.packet_capture_start(recover_stale=True)
            else:
                if self.bridge.packet_capture_status()['enabled']:
                    raise RuntimeError('抓包缓冲区正在使用')
                status = self.bridge.packet_capture_start()
            self._owns_capture = True
            if status['hook_status'] != 3 or not status['patch_count']:
                self.bridge.packet_capture_stop()
                self._owns_capture = False
                raise RuntimeError('交易行响应监听未就绪')
            self._sequence, self._dropped = status['read_seq'], status['dropped']
            self._thread = threading.Thread(target=self._pump, name='trading-rpc-listener', daemon=True)
            try:
                self._thread.start()
            except Exception:
                self._thread = None
                self.bridge.packet_capture_stop()
                self._owns_capture = False
                raise
            return bool(status.get('recovered_stale'))

    def _stop_listener(self):
        # Join without _lock: the listener can be finishing a packet callback.
        with self._lock:
            self._stop.set()
            thread = self._thread
        if thread:
            thread.join(timeout=2)
            if thread.is_alive():
                raise RuntimeError('交易行监听未能停止')
        with self._lock:
            if self._owns_capture:
                self.bridge.packet_capture_stop()
                self._owns_capture = False
            self._thread = None
            self._failure = None
            self._early.clear()
            self._seen_sends.clear()
            if not self._closed:
                self._stop.clear()

    def restart_for_sweep(self) -> bool:
        """Acquire one lease on the shared response listener."""
        with self._send_lock:
            failed = False
            with self._lock:
                if self._closed:
                    raise RuntimeError('交易行监听已关闭')
                self._capture_leases += 1
                self._release_when_idle = False
            try:
                # _start is a no-op when a manual query or another task already
                # owns a healthy listener, so all concurrent RPCs share it.
                self._start(recover_stale=True)
            except Exception:
                failed = True
                raise
            finally:
                if failed:
                    with self._lock:
                        self._capture_leases = max(0, self._capture_leases - 1)
            return True

    def release_for_sweep(self) -> None:
        """Release one task lease; stop capture only after the final lease."""
        stop_now = False
        with self._send_lock:
            with self._lock:
                if self._closed:
                    return
                if self._capture_leases <= 0:
                    return
                self._capture_leases -= 1
                if self._capture_leases:
                    return
                self._release_when_idle = True
                stop_now = not self._pending
            if stop_now:
                self._stop_listener()

    def _release_idle_capture(self):
        def ready():
            return (self._capture_leases == 0 and self._release_when_idle
                    and not (self._closed or self._pending) and self._owns_capture)

        with self._lock:
            if not ready():
                return
        with self._send_lock:
            with self._lock:
                if not ready():
                    return
            self._stop_listener()

    def _pump(self):
        decoder = KcpRpcReassembler()
        try:
            while not self._stop.is_set():
                events, status = self.bridge.read_packet_events(limit=256)
                with self._diag_lock:
                    self._diag_dropped = status['dropped']
                if not status['enabled'] or status['dropped'] != self._dropped:
                    raise RuntimeError('交易行监听中断或丢包')
                for event in events:
                    if event.sequence != self._sequence + 1:
                        raise RuntimeError('交易行监听序列不连续')
                    self._sequence = event.sequence
                    if event.return_value < 0:
                        with self._diag_lock:
                            code = str(getattr(event, 'error_code', 0))
                            self._diag_errors[code] = self._diag_errors.get(code, 0) + 1
                    if event.flags or event.return_value < 0:
                        continue
                    for frame in decoder.feed(event.socket, event.direction, event.payload,
                                              truncated=event.captured_len < event.payload_len):
                        self._route(frame, capture={
                            'game_pid': getattr(self.bridge, 'pid', None),
                            # This datagram completed reassembly; not time of managed dispatch.
                            'packet_capture_seq': event.sequence,
                            'packet_capture_filetime_us': getattr(event, 'timestamp_us', None),
                            'packet_capture_thread_id': getattr(event, 'thread_id', None),
                        })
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
                    pending_count = len(self._pending)
                    for pending in self._pending:
                        pending.error = exc
                        pending.event.set()
                trace.record_rpc_failure('packet_capture', exc, game_pid=getattr(self.bridge, 'pid', None),
                                         pending_count=pending_count, last_capture_sequence=self._sequence)

    def _trace_unmatched(self, frame, rpc, capture):
        if frame.direction == 'recv' and frame.opcode in _TRADING_RESPONSES:
            trace.emit('unmatched_response', context={}, opcode=frame.opcode,
                       socket=frame.socket, conv=frame.conv, rpc_id=rpc,
                       association='unknown', **capture)
        elif frame.direction == 'send' and frame.opcode in _TRADING_REQUESTS:
            trace.emit('unmatched_send', context={}, opcode=frame.opcode,
                       socket=frame.socket, conv=frame.conv, rpc_id=rpc,
                       association='unknown', **capture)

    def _route(self, frame, *, capture):
        with self._lock:
            if frame.opcode in (_TRADING_REQUESTS if frame.direction == 'send' else _TRADING_RESPONSES):
                with self._diag_lock:
                    self._observed_frames.append((time.monotonic(), frame.direction, frame.opcode))
            if frame.direction == 'send' and frame.opcode in _TRADING_REQUESTS:
                rpc = _scalar(_decode(frame.body), 91)
                if rpc:
                    identity = (frame.opcode, frame.socket, frame.conv, rpc)
                    if identity in self._seen_sends:
                        trace.emit('packet_send_repeated', context={}, opcode=frame.opcode,
                                   socket=frame.socket, conv=frame.conv, rpc_id=rpc, **capture)
                        return
                    self._seen_sends[identity] = None
                    if len(self._seen_sends) > 8192:
                        self._seen_sends.pop(next(iter(self._seen_sends)))
            candidates = [p for p in self._pending if (frame.direction == 'send' and p.request_opcode == frame.opcode)
                          or (frame.direction == 'recv' and p.response_opcode == frame.opcode)]
            if not candidates:
                if frame.opcode in (_TRADING_REQUESTS if frame.direction == 'send' else _TRADING_RESPONSES):
                    try:
                        observed_rpc = _scalar(_decode(frame.body), 91) or None
                    except Exception:
                        observed_rpc = None
                    self._trace_unmatched(frame, observed_rpc, capture)
                return
            fields = _decode(frame.body)
            rpc = _scalar(fields, 91)
            if not rpc:
                return
            if frame.direction == 'send':
                with self._diag_lock:
                    self._diag_last_rpc[str(frame.opcode)] = rpc
            key = (frame.socket, frame.conv, rpc)
            now = time.monotonic()
            self._early = {k: v for k, v in self._early.items() if now - v[0] < 10}
            if frame.direction == 'send':
                # A bound request keeps its RpcId. Another send with equal purchase
                # parameters does not invalidate that association.
                for p in candidates:
                    if p.key is None and p.matches(fields):
                        p.key = key
                        trace.emit('packet_send', context=p.trace_context, socket=frame.socket,
                                   conv=frame.conv, rpc_id=rpc, **capture)
                        early = self._early.pop((p.response_opcode, key), None)
                        if early and early[0] >= p.created_at:
                            trace.emit('packet_response_early_matched', context=p.trace_context,
                                       socket=frame.socket, conv=frame.conv, rpc_id=rpc,
                                       **early[2])
                            p.body = early[1]
                            p.event.set()
                        break
                else:
                    self._trace_unmatched(frame, rpc, capture)
            else:
                for p in candidates:
                    if p.key == key:
                        trace.emit('packet_response', context=p.trace_context, socket=frame.socket,
                                   conv=frame.conv, rpc_id=rpc, **capture)
                        p.body = frame.body
                        p.event.set()
                        break
                else:
                    self._trace_unmatched(frame, rpc, capture)
                    self._early[(frame.opcode, key)] = (now, frame.body, capture)
                    if len(self._early) > 256:
                        self._early.pop(next(iter(self._early)))

    def call(self, request_opcode, response_opcode, matches, send, *, timeout=5.0, should_stop=None,
             dispatch_deadline=None):
        with trace.context(game_pid=getattr(self.bridge, 'pid', None)), trace.request(request_opcode, response_opcode):
            try:
                return self._call(request_opcode, response_opcode, matches, send, timeout=timeout,
                                  should_stop=should_stop, dispatch_deadline=dispatch_deadline)
            finally:
                try:
                    self._release_idle_capture()
                except Exception as exc:
                    trace.emit('capture_release_error', game_pid=getattr(self.bridge, 'pid', None),
                               exception_type=type(exc).__name__, exception=str(exc))

    def _call(self, request_opcode, response_opcode, matches, send, *, timeout=5.0, should_stop=None,
             dispatch_deadline=None):
        with dispatch_lock(self._send_lock, dispatch_deadline):
            self._start()
            pending = _Pending(request_opcode, response_opcode, matches)
            with self._lock:
                if self._closed:
                    raise RuntimeError('交易行监听已关闭')
                if self._failure:
                    raise RuntimeError('交易行监听已中断') from self._failure
                self._pending.append(pending)
            try:
                with self._diag_lock:
                    opcode = str(request_opcode)
                    self._diag_sent[opcode] = self._diag_sent.get(opcode, 0) + 1
                send()
                with self._diag_lock:
                    self._diag_dispatched[opcode] = self._diag_dispatched.get(opcode, 0) + 1
            except Exception as exc:
                with self._diag_lock:
                    self._diag_send_failed[opcode] = self._diag_send_failed.get(opcode, 0) + 1
                try:
                    if trace.verbose_diagnostics():
                        trace.record_rpc_failure('dispatch', exc, router_state=self.incident_snapshot())
                    else:
                        trace.record_rpc_failure('dispatch', exc)
                except Exception:
                    pass  # Diagnostics must never replace the actual dispatch error.
                with self._lock:
                    self._pending.remove(pending)
                raise
        abandoned = None
        wait_error = None
        started_wait = time.monotonic()
        try:
            deadline = started_wait + timeout
            while not pending.event.wait(.02):
                if should_stop and should_stop():
                    abandoned = 'cancelled'
                    raise InterruptedError('交易行请求已停止')
                if time.monotonic() >= deadline:
                    abandoned = 'timeout'
                    raise TimeoutError('等待交易行 RPC 响应超时')
            if pending.error:
                raise RuntimeError('交易行监听中断') from pending.error
            return pending.key, pending.body
        except Exception as exc:
            if abandoned != 'cancelled':
                wait_error = exc
            raise
        finally:
            with self._lock:
                if pending in self._pending:
                    self._pending.remove(pending)
                if abandoned or wait_error is not None:
                    socket, conv, rpc = pending.key or (None, None, None)
                    wait_context = {'socket': socket, 'conv': conv, 'rpc_id': rpc, 'timeout_s': timeout,
                                    'wait_ms': round((time.monotonic() - started_wait) * 1000, 1),
                                    'response_observed': pending.body is not None}
            if abandoned:
                trace.emit('rpc_wait_abandoned', context=pending.trace_context,
                           game_pid=getattr(self.bridge, 'pid', None), reason=abandoned, **wait_context)
            if wait_error is not None:
                try:
                    if trace.verbose_diagnostics():
                        trace.record_rpc_failure('response_wait', wait_error, reason=abandoned or 'wait_error',
                                                 router_state=self.incident_snapshot(), **wait_context)
                    else:
                        trace.record_rpc_failure('response_wait', wait_error)
                except Exception:
                    pass  # Preserve the original wait error.

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for pending in self._pending:
                pending.error = RuntimeError('交易行监听已关闭')
                pending.event.set()
        self._stop_listener()
