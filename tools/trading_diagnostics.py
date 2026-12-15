"""Best-effort, observational tracing for trading calls; no game commands."""
from __future__ import annotations

import contextvars
import functools
import inspect
import json
import os
import queue
import threading
import time
import traceback
import uuid
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from app.core.build_profile import verbose_diagnostics
from app.core.log_retention import append_bounded

from common.paths import local_root

_context = contextvars.ContextVar('trading_diagnostic_context', default={})
_queue = queue.Queue(maxsize=4096)
_worker_lock = threading.Lock()
_worker = None
_counts_lock = threading.Lock()
_inflight = 0
_dropped = 0
_path = local_root(Path(__file__).resolve().parents[1]) / 'logs' / 'trading_rpc_trace.jsonl'
_incident_dir = _path.parent
_incident_max_bytes = 8 * 1024 * 1024
_trace_max_bytes = 8 * 1024 * 1024
_prod_max_bytes = 512 * 1024
_prod_fault_interval = 60.0
_prod_lock = threading.Lock()
_prod_next_fault = float('-inf')
_trace_error_events = frozenset({
    'request_error', 'bridge_method_error', 'capture_release_error',
    'rpc_wait_error', 'rpc_dispatch_error', 'rpc_capture_error',
})
_timeline = deque(maxlen=768)
_timeline_events = frozenset({
    'request_start', 'request_end', 'request_error', 'bridge_method_start', 'bridge_method_end',
    'bridge_method_error', 'bridge_command_submit', 'bridge_command_ack', 'packet_send',
    'packet_response', 'packet_response_early_matched', 'unmatched_send', 'unmatched_response',
    'rpc_wait_abandoned', 'rpc_wait_error', 'rpc_dispatch_error', 'rpc_capture_error',
})
_timeline_fields = (
    'event', 'at', 'monotonic_ns', 'thread', 'game_pid', 'source', 'request_id', 'round', 'probe',
    'diagnostic_run_id', 'diagnostic_dispatch_thread',
    'opcode', 'response_opcode', 'in_flight', 'command', 'command_seq', 'status', 'bridge_note',
    'socket', 'conv', 'rpc_id', 'packet_capture_seq', 'packet_capture_filetime_us',
    'packet_capture_thread_id', 'association', 'reason', 'stage', 'response_observed',
    'exception_type', 'native_capture_status',
)


def _incident_timeline(record):
    game_pid = record.get('game_pid')
    request_id = record.get('request_id')
    if game_pid is None:
        return {}
    with _worker_lock:
        recent = tuple(_timeline)
    cutoff = record['monotonic_ns'] - 10_000_000_000
    recent = sorted((row for row in recent if row['game_pid'] == game_pid
                     and row['monotonic_ns'] <= record['monotonic_ns']), key=lambda row: row['monotonic_ns'])
    own = [row for row in recent if request_id and row.get('request_id') == request_id]
    return {'request_events': own[-24:],
            'recent_game_events': [row for row in recent if row['monotonic_ns'] >= cutoff][-96:]}


def _persist_incident(event, file_prefix, **fields):
    """Write a bounded fault record independent of the ordinary trace queue."""
    try:
        pid = os.getpid()
        record = {**current(), 'event': event,
                  'at': datetime.now(timezone.utc).isoformat(timespec='microseconds'),
                  'monotonic_ns': time.monotonic_ns(), 'pid': pid,
                  'thread': threading.current_thread().name, **fields}
        record.update(_incident_timeline(record))
        data = (json.dumps(record, ensure_ascii=False, default=str) + '\n').encode('utf-8')
        path = _incident_dir / f'{file_prefix}_{pid}.jsonl'
        return append_bounded(path, data, max_bytes=_incident_max_bytes)
    except Exception:
        return False


def _write_fault_summary(stage, exception_type, message):
    """At most one fault a minute across all trading sessions in this process."""
    global _prod_next_fault
    try:
        with _prod_lock:
            now = time.monotonic()
            if now < _prod_next_fault:
                return
            _prod_next_fault = now + _prod_fault_interval
        record = {'at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                  'stage': stage, 'exception_type': exception_type,
                  'message': ' '.join(str(message)[:300].split())}
        data = (json.dumps(record, ensure_ascii=False) + '\n').encode('utf-8', errors='replace')
        append_bounded(_incident_dir / 'trading_faults.jsonl', data, max_bytes=_prod_max_bytes)
    except Exception:
        pass


def production_fault(stage, exc):
    if isinstance(exc, Exception) and not isinstance(exc, InterruptedError):
        _write_fault_summary(stage, type(exc).__name__, exc)


def record_rpc_failure(stage, exc, **fields):
    """The assistant's traceback is not a managed game or response-handler stack."""
    if not verbose_diagnostics():
        production_fault(f'rpc:{stage}', exc)
        return
    try:
        event = {'packet_capture': 'rpc_capture_error', 'dispatch': 'rpc_dispatch_error'}.get(stage, 'rpc_wait_error')
        details = {'stage': stage, 'stack_origin': 'assistant_python',
                   'exception_type': type(exc).__name__, 'exception': str(exc),
                   'traceback': ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__)), **fields}
        saved = _persist_incident(event, 'trading_rpc_failures', **details)
        emit(event, incident_saved=saved, **details)
    except Exception:
        pass


def current():
    return _context.get()


def _write_worker():
    while True:
        record = _queue.get()
        try:
            data = (json.dumps(record, ensure_ascii=False, default=str) + '\n').encode('utf-8')
            append_bounded(_path, data, max_bytes=_trace_max_bytes)
        except Exception:
            pass
        finally:
            _queue.task_done()


def emit(event, context=None, **fields):
    """Never allow a diagnostic failure to change a trading operation."""
    global _worker, _dropped
    if not verbose_diagnostics():
        if event == 'capture_release_error':
            _write_fault_summary(event, fields.get('exception_type'), fields.get('exception'))
        return
    try:
        record = {**(current() if context is None else context), 'event': event,
                  'at': datetime.now(timezone.utc).isoformat(timespec='microseconds'),
                  'monotonic_ns': time.monotonic_ns(), 'pid': os.getpid(),
                  'thread': threading.current_thread().name, **fields}
        with _worker_lock:
            if record.get('game_pid') is not None and event in _timeline_events:
                _timeline.append({key: record[key] for key in _timeline_fields if key in record})
            # Success packets stay in the bounded in-memory incident timeline;
            # only error events reach disk. Detailed failure snapshots are
            # independently persisted by record_rpc_failure/bridge_entry.
            if event not in _trace_error_events:
                return
            if _worker is None:
                _worker = threading.Thread(target=_write_worker, name='trading-trace', daemon=True)
                _worker.start()
            record['diagnostic_dropped_before'] = _dropped
            try:
                _queue.put_nowait(record)
            except queue.Full:
                _dropped += 1
    except Exception:
        pass


@contextmanager
def context(**values):
    token = _context.set({**current(), **values})
    try:
        yield
    finally:
        _context.reset(token)


def run_with_context(values, function, *args, **kwargs):
    with context(**values):
        return function(*args, **kwargs)


@contextmanager
def request(opcode=None, response_opcode=None):
    global _inflight
    if not verbose_diagnostics():
        try:
            yield current()
        except Exception as exc:
            production_fault('rpc:request', exc)
            raise
        return
    with context(request_id=uuid.uuid4().hex, opcode=opcode, response_opcode=response_opcode):
        with _counts_lock:
            _inflight += 1
            count = _inflight
        emit('request_start', in_flight=count)
        try:
            yield current()
        except BaseException as exc:
            emit('request_error', exception_type=type(exc).__name__, exception=str(exc),
                 traceback=''.join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
            raise
        finally:
            with _counts_lock:
                _inflight -= 1
                count = _inflight
            emit('request_end', in_flight=count)


def bridge_entry(function):
    """Capture direct bridge callers as well as calls already owned by a router."""
    signature = inspect.signature(function)
    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        if not verbose_diagnostics():
            try:
                return function(*args, **kwargs)
            except Exception as exc:
                production_fault(f'bridge:{function.__name__}', exc)
                raise
        params = signature.bind(*args, **kwargs)
        params.apply_defaults()
        values = {k: v for k, v in params.arguments.items() if k != 'self'}
        method = function.__name__
        if method == 'trading_search':
            managed = {'entry': 'Sining.TradingBankMessage.TradingBankRequestSearch',
                       'scene': values['scene_address'], 'content_list': [values['attribute']] if values['attribute'] else [],
                       'name': values['keyword'], 'labels': values['labels'], 'quality': values['quality'],
                       'page': values['page'], 'sort': values['sort_type'], 'is_equip': bool(values['is_equip']), 'last': None}
        elif method == 'trading_item_detail':
            managed = {'entry': 'Sining.TradingBankMessage.RequestTradingItemInfoList',
                       'scene': values['scene_address'], 'config_id': values['config_id'],
                       'currency': values['money_type'], 'sort': values['sort_type'], 'page': values['page'],
                       'reset_sort': False, 'last': None}
        else:
            managed = {'entry': 'Sining.TradingBankMessage.TradingBankRequestBuyItem', **values}
        def invoke():
            emit('bridge_method_start', method=function.__name__, method_parameters=values,
                 expected_managed_parameters=managed,
                 parameter_observation='bridge_input_and_visible_native_mapping')
            try:
                result = function(*args, **kwargs)
            except BaseException as exc:
                failure = {'method': method, 'exception_type': type(exc).__name__, 'exception': str(exc),
                           'traceback': ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
                           'native_capture_status': 'no_native_result',
                           **getattr(exc, 'trading_bridge_failure', {})}
                saved = _persist_incident('bridge_method_error', 'trading_bridge_failures',
                                          **failure, method_parameters=values,
                                          expected_managed_parameters=managed)
                emit('bridge_method_error', **failure, incident_saved=saved)
                raise
            emit('bridge_method_end', method=function.__name__)
            return result
        opcodes = {'trading_search': (2_000_186, 10_000_186),
                   'trading_item_detail': (2_000_187, 10_000_187),
                   'trading_buy': (2_000_185, 10_000_185)}
        bridge = params.arguments.get('self')
        game_pid = getattr(bridge, 'pid', None) or current().get('game_pid')
        with context(game_pid=game_pid):
            if current().get('request_id'):
                return invoke()
            with context(source=current().get('source', '直接 bridge 调用')):
                with request(*opcodes[method]):
                    return invoke()
    return wrapped
