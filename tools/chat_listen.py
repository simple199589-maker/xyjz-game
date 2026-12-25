# -*- coding: utf-8 -*-
"""持续监听游戏聊天频道（附近/区域/私聊/队伍/系统），只读打印或保存新消息。"""
from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import re
import sys
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.paths import local_root

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

from app.core.build_profile import verbose_diagnostics
from app.core.log_retention import MIB, DiagnosticTextSink
from app.core.logging import disk_log
from tools.bag_acquisition import (
    CHAT_AREA, CHAT_CHANNEL_NAMES, CHAT_NEAR, CHAT_PRIVATE, CHAT_RECORD,
    CHAT_SYSTEM, CHAT_TEAM, read_chat_messages,
)

DEFAULT_CHANNELS = ('附近', '区域', '私聊', '队伍')
EXTRA_CHANNELS = {'世界': 1, '公告': 64, '记录': CHAT_RECORD, '帮派': 2048, '喇叭': 4096}
CHANNEL_ALIASES = {name: value for value, name in CHAT_CHANNEL_NAMES.items()} | EXTRA_CHANNELS

_TAG_RE = re.compile(r'\[/?[^\]]+\]|<[^>]+>')
_LINK_TAG_RE = re.compile(r'<a[^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
_STYLE_TAG_RE = re.compile(r'\[/?[A-Za-z][^\]]*\]')


def notice_text(text: str, limit: int = 500) -> str:
    """推送用正文：保留链接里显示的文字（如 [黑风寨 0/3]），只剥样式标签。

    游戏里的组队/报名消息常是 ``[color=...]<a href=0>[黑风寨 0/3]</a>[/color]``，
    直接按标签全剥会变成空串，推出去的告警就只剩来源和原因、看不到内容。
    """
    plain = _LINK_TAG_RE.sub(r'\1', str(text or ''))
    plain = _STYLE_TAG_RE.sub('', plain)
    plain = re.sub(r'<[^>]+>', '', plain).strip()
    if not plain:
        # 纯标签消息兜底：宁可推原文，也别推一条没有内容的告警。
        plain = _TAG_RE.sub('', str(text or '')).strip() or str(text or '').strip()
    return plain[:limit]

_QUESTION_WORDS = ('答题', '题目', '请问', '抢答', '选择题', '判断题', '回答问题', '脚本巡检')
_QUESTION_NO_RE = re.compile(r'第[一二三四五六七八九十百\d]+题')
_OPTION_RE = re.compile(r'(?m)(?:^|[\s，,；;])(?:[A-Da-d]|[1-9１-９])[.、)）:：]\s*\S')
_ANSWER_PREFIX_RE = re.compile(r'答案\s*(?:是|为)?\s*[：:]?\s*[A-Da-d1-9１-９]')
_ANSWER_RE = re.compile(r'^\s*(?:[A-Da-d]|[1-9１-９])\s*$')
_ARITH_RE = re.compile(r'(\d+(?:\.\d+)?)\s*([+\-*/×÷])\s*(\d+(?:\.\d+)?)')
_ARITH_HINT_RE = re.compile(r'请问|等于|是几|多少|=|几|\?|？')
_AUDIT_WORDS = ('审核部门', '封号处理', '多次回答错误', '拒不回答', '脚本巡检', '自动辅助工具')
_QUESTION_MEMORY_SECONDS = 120.0
DEFAULT_WATCH_NAMES = (
    '异常数据', '异常巡察', '巡察', '巡查', '巡视', '审核',
)
ANOMALY_CONTENT_WORDS = (
    '审核部门', '封号处理', '多次回答错误', '拒不回答',
    '加群', 'QQ群', '微信群', 'http://', 'https://',
    '脚本巡检', '自动辅助工具', '证据收集', '核实完毕', '进行处罚',
    '异常巡察', '异常数据', '异常监查', '异常监测',
    '巡察', '巡查', '巡视',
    'V群', 'v群', '加V', '加v', '+V', '+v', '交易群', '交流群', '搬砖群',
)
# 广告/引流天天刷屏，只记日志，不置顶窗口也不推微信；真正要打断玩家的
# 是审核/封号/巡查/威胁这类。判定时审核词优先：审核号顺手带个群号仍然算异常。
AD_WORDS = (
    '广告', '引流', '推广', '拉群', '加群', 'qq群', '微信群', 'v群',
    '加v', '+v', '交易群', '交流群', '搬砖群', 'http://', 'https://',
    '代练', '充钱', '充值', '收金', '出金', '工作室', '卖号',
)
AUDIT_WORDS = (
    '审核', '封号', '巡查', '巡察', '巡视', '处罚', '威胁', '诈骗',
    '脚本', '辅助工具', '异常数据', '异常监', '名单', '监测词',
)
_PRIVATE_ADVICE_TIMEOUT = 3.0
_PRIVATE_ACKS = frozenset(('好', '好的', '好吧', '好嘞', '好滴', '嗯', '嗯嗯', '哦', '行',
                           '行的', '可以', '收到', '知道了', '明白了', '了解', '谢谢', 'ok', 'okay'))
_REPEAT_WINDOW_SECONDS = 60.0
_REPEAT_LIMIT = 3
_REPEAT_REASON_MARK = '秒内重复'
_INSTANCE_STATE_FRESH_SECONDS = 15.0
_DEATH_KILLED_RE = re.compile(r'^(?P<killer>.+?)击杀了你$')
_DEATH_BEATEN_RE = re.compile(r'^你被(?P<killer>.+?)(?:击杀|击败)$')


def death_killer(text: str) -> str:
    """从“记录”频道文本提取击杀者；不是死亡消息返回空串。"""
    plain = _TAG_RE.sub('', text).strip()
    match = _DEATH_KILLED_RE.match(plain) or _DEATH_BEATEN_RE.match(plain)
    return match.group('killer').strip() if match else ''


def farm_running(pid: int) -> bool:
    """读取面板写入的实例状态：普通或范围挂机正在运行且心跳新鲜时返回 True。"""
    path = local_root(ROOT) / 'runtime' / 'reports' / f'instance_state_{pid}.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    try:
        updated_at = float(data.get('updated_at') or 0)
    except (TypeError, ValueError):
        return False
    if time.time() - updated_at > _INSTANCE_STATE_FRESH_SECONDS:
        return False
    return bool(data.get('farm') or data.get('range_farm'))


def any_farm_running() -> bool:
    """任意实例正在挂机（心跳新鲜）时返回 True；多开共用一份告警开关。"""
    try:
        paths = list((local_root(ROOT) / 'runtime' / 'reports').glob('instance_state_*.json'))
    except OSError:
        return False
    now = time.time()
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                continue
            if now - float(data.get('updated_at') or 0) > _INSTANCE_STATE_FRESH_SECONDS:
                continue
        except (OSError, ValueError, TypeError):
            continue
        if data.get('farm') or data.get('range_farm'):
            return True
    return False


def _process_alive(pid: int) -> bool:
    try:
        import psutil
        return bool(pid) and psutil.pid_exists(int(pid))
    except Exception:  # noqa: BLE001
        return True


def claim_listener_lock() -> Path | None:
    """全局只允许一个共享监听进程；已有存活监听时返回 None。"""
    lock_path = local_root(ROOT) / 'runtime' / 'reports' / 'chat_listen.lock'
    try:
        other = int(lock_path.read_text(encoding='utf-8').strip())
    except (OSError, ValueError):
        other = 0
    if other and other != os.getpid() and _process_alive(other):
        try:
            import psutil
            cmdline = ' '.join(psutil.Process(other).cmdline())
        except Exception:  # noqa: BLE001
            cmdline = ''
        if 'chat_listen' in cmdline:
            print(f'[监听] 已有共享监听进程 {other} 在运行，本次退出')
            return None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text(str(os.getpid()), encoding='utf-8')
    except OSError:
        pass
    return lock_path


def release_listener_lock(lock_path: Path | None) -> None:
    if lock_path is None:
        return
    try:
        if int(lock_path.read_text(encoding='utf-8').strip()) == os.getpid():
            lock_path.unlink()
    except (OSError, ValueError):
        pass


def arithmetic_answer(text: str) -> str:
    """提取“2+3=几”这类简单算术题的答案；不是算术题时返回空串。"""
    plain = _TAG_RE.sub('', text)
    match = _ARITH_RE.search(plain)
    if not match or not _ARITH_HINT_RE.search(plain):
        return ''
    left, operator, right = float(match.group(1)), match.group(2), float(match.group(3))
    try:
        if operator == '+':
            value = left + right
        elif operator == '-':
            value = left - right
        elif operator in ('*', '×'):
            value = left * right
        elif operator in ('/', '÷'):
            if right == 0:
                return ''
            value = left / right
        else:
            return ''
    except (ValueError, OverflowError):
        return ''
    return f'{value:.6g}'


def due_answers(pending: dict[int, dict], now: float, delay: float) -> list[int]:
    """返回已经等够秒数、可以自动作答的频道；delay<=0 表示关闭。"""
    if delay <= 0:
        return []
    return [channel for channel, item in pending.items()
            if now - float(item.get("at") or 0.0) >= delay]


def quiz_kind(text: str) -> str:
    """粗筛答题消息：question=疑似题目，answer=带答案前缀，short=待上下文确认。"""
    plain = _TAG_RE.sub('', text).strip()
    if not plain:
        return ''
    if _ANSWER_PREFIX_RE.search(plain):
        return 'answer'
    if any(word in plain for word in _AUDIT_WORDS):
        return 'question'
    if _ARITH_RE.search(plain) and _ARITH_HINT_RE.search(plain):
        return 'question'
    if any(word in plain for word in _QUESTION_WORDS) or _QUESTION_NO_RE.search(plain):
        return 'question'
    if len(_OPTION_RE.findall(plain)) >= 2:
        return 'question'
    if _ANSWER_RE.fullmatch(plain):
        return 'short'
    return ''


def anomaly_reasons(name: str, text: str, watch_names: tuple[str, ...] = (),
                    watch_keywords: tuple[str, ...] = DEFAULT_WATCH_NAMES) -> list[str]:
    """标记异常发送者名称或审核/引流类内容。

    ``watch_names`` 是设置页配置的玩家名单，按完整名字精确匹配；
    ``watch_keywords`` 是内置监测词，按包含匹配（如“异常数据”“异常巡察”）。
    """
    reasons = []
    if name:
        if any(word and name == word for word in watch_names):
            reasons.append('发送者命中异常判定名单')
        elif any(word and word in name for word in watch_keywords):
            reasons.append('发送者名称命中监测词')
    plain = _TAG_RE.sub('', text).lower()
    matched = [word for word in ANOMALY_CONTENT_WORDS if word.lower() in plain]
    if matched:
        reasons.append('内容命中：' + '、'.join(matched))
    return reasons


def advertisement_only(reasons: list[str], model_reason: str = '') -> bool:
    """只有广告/引流时才为 True：这类消息不告警也不推送。"""
    text = (' '.join(reasons) + ' ' + (model_reason or '')).lower()
    if any(word in text for word in AUDIT_WORDS):
        return False
    return any(word in text for word in AD_WORDS)


def repeat_only(reasons: list[str]) -> bool:
    """只有刷屏重复、没有其它异常原因时为 True。"""
    if not reasons:
        return False
    return all(_REPEAT_REASON_MARK in reason for reason in reasons)


# 非关注发送者必须有原文里的明确审核/处罚证据；普通“巡查/封号”讨论、
# 模型推测和刷屏本身都不能触发置顶/声音。保留具体的审核话术作为兜底。
_EXPLICIT_AUDIT_WORDS = (
    '封号处理', '多次回答错误', '拒不回答', '脚本巡检',
)
_OFFICIAL_AUDIT_RE = re.compile(
    r'^(?:[【\[])?(?:审核部门|异常巡察|异常数据(?:监查|监测)?)'
    r'(?:[】\]])?\s*(?:[:：]|通知|公告|提醒|\d+\s*[+\-*/×÷])'
    r'|(?:我是|我们是|这里是)(?:游戏)?(?:审核部门|异常巡察)'
)
_DIRECT_AUDIT_RE = re.compile(
    r'(?:你(?:们)?(?:的(?:游戏)?账号)?|该账号|当前账号|本账号)'
    r'[^。！？!?；;\n]{0,18}(?:涉嫌使用(?:脚本|外挂|辅助工具)|已被(?:举报|封禁|列入监测名单)|'
    r'将被(?:封号|封禁|处罚)|(?:进行|接受)(?:账号)?审核)'
    r'|(?:将|要|马上|现在)(?:对|把|给)?你(?:们)?(?:的账号)?'
    r'[^。！？!?；;\n]{0,12}(?:封号|封禁|处罚|进行审核)'
    r'|(?:请|要求|限你)[^。！？!?；;\n]{0,12}(?:配合(?:审核|巡查|巡察)|接受审核|证明(?:不是|未使用)(?:脚本|外挂))'
    r'|(?:你(?:们)?[^。！？!?；;\n]{0,8})?不(?:回答|配合)[^。！？!?；;\n]{0,12}(?:就|将|会)(?:被|给你)?(?:封号|封禁|处罚)'
)



def explicit_audit_reasons(text: str) -> list[str]:
    """从聊天原文提取明确审核/处罚证据，不使用模型生成的理由。"""
    plain = notice_text(text, limit=max(500, len(text or '')))
    matches = [word for word in _EXPLICIT_AUDIT_WORDS if word in plain]
    for pattern in (_OFFICIAL_AUDIT_RE, _DIRECT_AUDIT_RE):
        match = pattern.search(plain)
        if match and match.group() not in matches:
            matches.append(match.group())
    return ['原文命中：' + '、'.join(matches)] if matches else []


def classify_category(model_category: str, model_reason: str, reasons: list[str],
                      kind: str, watch_hit: bool = False, *, text: str = '') -> str:
    """先信任本地关注名单；普通玩家只有明确原文证据才能触发异常告警。"""
    evidence = explicit_audit_reasons(text)
    if watch_hit:
        # 关注对象无论说什么都值得提醒，不让模型把它降级为普通聊天。
        return 'anomaly' if evidence else 'watch'
    if evidence:
        return 'anomaly'
    if advertisement_only(reasons, model_reason):
        return 'chat'
    if repeat_only(reasons):
        return 'chat'
    # 答题仍走原来的独立识别、推送逻辑，但 AI 的 anomaly 不能单独触发告警。
    if kind in ('question', 'answer') or model_category == 'quiz':
        return 'quiz'
    return 'chat'


def alert_reasons(name: str, text: str, watch_names: tuple[str, ...],
                  watch_hit: bool) -> list[str]:
    """告警解释只引用可信的名单、名称和聊天原文。"""
    reasons = []
    if watch_hit:
        reasons.append('发送者命中异常判定名单' if str(name or '').strip() in watch_names
                       else '发送者名称命中监测词')
    return reasons + explicit_audit_reasons(text)


def watch_alert_path(pid: int) -> Path:
    """面板每秒读取的“监测对象在提问”文件；每个实例一份。"""
    return local_root(ROOT) / 'runtime' / 'reports' / f'watch_alert_{int(pid)}.json'


def sender_on_watch_list(name: str, watch_names: tuple[str, ...] = (),
                         watch_keywords: tuple[str, ...] = DEFAULT_WATCH_NAMES) -> bool:
    """发送者是否命中所配置的异常判定名单或内置监测词。"""
    text = str(name or '').strip()
    if not text:
        return False
    if any(word and text == word for word in watch_names):
        return True
    return any(word and word in text for word in watch_keywords)


def write_watch_alert(pid: int, *, name: str, channel: str, text: str,
                      answer: str = '') -> None:
    """把“名单/内置监测的人在提问”落盘，供面板暂停攻击。"""
    payload = {
        'at': time.time(),
        'pid': int(pid),
        'name': str(name or ''),
        'channel': str(channel or ''),
        'text': str(text or '')[:200],
        'answer': str(answer or ''),
    }
    path = watch_alert_path(pid)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        tmp.replace(path)
    except OSError:
        pass


def alert_game_window(pid: int) -> bool:
    """把指定游戏进程的主窗口提到最前，短暂置顶并闪烁任务栏。"""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        candidates: list[tuple[int, int]] = []
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd, _lparam):
            process_id = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
            if process_id.value == int(pid) and user32.IsWindowVisible(hwnd):
                rect = wintypes.RECT()
                if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    area = (max(0, rect.right - rect.left)
                            * max(0, rect.bottom - rect.top))
                    candidates.append((area, hwnd))
            return True

        user32.EnumWindows(callback_type(callback), 0)
        if not candidates:
            return False
        # 取面积最大的窗口，避免误选输入法/提示小窗。
        hwnd = max(candidates)[1]
        swp = 0x0001 | 0x0002 | 0x0040  # NOSIZE | NOMOVE | SHOWWINDOW
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, swp)  # HWND_TOPMOST
        # 模拟一次 ALT 按键，解除系统对后台进程抢前台的限制。
        vk_menu, key_up = 0x12, 0x0002
        user32.keybd_event(vk_menu, 0, 0, 0)
        user32.keybd_event(vk_menu, 0, key_up, 0)
        foreground = user32.GetForegroundWindow()
        current_tid = kernel32.GetCurrentThreadId()
        foreground_tid = 0
        if foreground:
            foreground_tid = user32.GetWindowThreadProcessId(
                foreground, ctypes.byref(wintypes.DWORD()))
        attached = False
        if foreground_tid and foreground_tid != current_tid:
            attached = bool(user32.AttachThreadInput(foreground_tid, current_tid, True))
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.SetFocus(hwnd)
        if attached:
            user32.AttachThreadInput(foreground_tid, current_tid, False)

        class FlashInfo(ctypes.Structure):
            _fields_ = [('cbSize', wintypes.UINT), ('hwnd', wintypes.HWND),
                        ('dwFlags', wintypes.DWORD), ('uCount', wintypes.UINT),
                        ('dwTimeout', wintypes.DWORD)]

        flash = FlashInfo(ctypes.sizeof(FlashInfo), hwnd,
                          0x00000003 | 0x0000000C, 4, 0)  # FLASHW_ALL|TIMERNOFG
        user32.FlashWindowEx(ctypes.byref(flash))

        def unpin() -> None:
            time.sleep(2.0)
            try:
                user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0001 | 0x0002)
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=unpin, daemon=True).start()
        return True
    except Exception:  # noqa: BLE001
        return False


def play_alert_sound() -> None:
    """播放双音警示音；不依赖系统声音方案，避免静音时完全没声。"""
    try:
        import io
        import math
        import struct
        import wave
        import winsound

        rate, seconds = 22050, 0.6
        frames = bytearray()
        for index in range(int(rate * seconds)):
            moment = index / rate
            frequency = 1000 if int(moment * 6) % 2 == 0 else 700
            frames += struct.pack(
                '<h', int(12000 * math.sin(2 * math.pi * frequency * moment)))
        wav = io.BytesIO()
        with wave.open(wav, 'wb') as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(rate)
            handle.writeframes(bytes(frames))
        winsound.PlaySound(wav.getvalue(),
                           winsound.SND_MEMORY | winsound.SND_NODEFAULT)
    except Exception:  # noqa: BLE001
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONHAND)
        except Exception:  # noqa: BLE001
            pass


def idle_seconds() -> float:
    """Windows 最后一次键鼠输入距今的秒数；非 Windows 或读取失败返回 0。"""
    try:
        import ctypes
        from ctypes import wintypes

        class LastInputInfo(ctypes.Structure):
            _fields_ = [('cbSize', wintypes.UINT), ('dwTime', wintypes.DWORD)]

        info = LastInputInfo()
        info.cbSize = ctypes.sizeof(info)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        now = int(ctypes.windll.kernel32.GetTickCount64()) & 0xFFFFFFFF
        return max(0.0, ((now - int(info.dwTime)) & 0xFFFFFFFF) / 1000.0)
    except Exception:  # noqa: BLE001
        return 0.0


def parse_channels(values: list[str]) -> tuple[int, ...]:
    channels: list[int] = []
    for value in values:
        text = str(value).strip()
        if not text:
            continue
        if text.lstrip('-').isdigit():
            channel = int(text)
        else:
            channel = CHANNEL_ALIASES.get(text)
            if channel is None:
                raise ValueError(f"未知频道：{text}（可选：{'、'.join(CHANNEL_ALIASES)}）")
        if channel not in channels:
            channels.append(channel)
    if not channels:
        raise ValueError('至少选择一个频道')
    return tuple(channels)


def find_pid(explicit: int | None) -> int:
    if explicit:
        return int(explicit)
    from memory.proc_inspect import find_processes
    processes = find_processes()
    if not processes:
        raise RuntimeError('未找到侠义九州进程，请先启动游戏或指定 --pid')
    if len(processes) > 1:
        pids = '、'.join(str(process.pid) for process in processes)
        raise RuntimeError(f'找到多个游戏进程（{pids}），请用 --pid 指定')
    return int(processes[0].pid)


def channel_label(channel: int) -> str:
    return CHAT_CHANNEL_NAMES.get(channel) or str(channel)


def discover_game_pids() -> list[int]:
    """返回当前所有侠义九州进程 PID；多开时由一个共享监听进程统一处理。"""
    from memory.proc_inspect import find_processes
    return sorted(int(process.pid) for process in find_processes())


def _private_ack(text: str) -> bool:
    clean = notice_text(text).strip().rstrip('。.!！~～，, ').casefold()
    return clean in _PRIVATE_ACKS


def _send_private_notice(item: dict, binding: dict, decision: dict | None = None) -> None:
    """Send the private message once, with optional advice in the same notification."""
    from tools import clawbot

    text = notice_text(item['text'])
    lines = [text]
    if decision and decision.get('action') in ('notify', 'reply'):
        reply = str(decision.get('reply') or '').strip()
        if reply and not _private_ack(text):
            lines.append(f'建议回复：{reply}')
    unit = item.get('unit')
    unit_note = f'（unit={unit}）' if unit else ''
    role = item['role']
    tag = role or f"PID {item['pid']}"
    sender = item['sender']
    clawbot.send_text(clawbot.format_notice(
        '私聊', role=role, channel=item['channel'],
        fields=[('来自', f'{sender}{unit_note}')], body='\n'.join(lines)), binding)
    print(f'[{tag}] [私聊] 已推送：{sender}')


def _private_notice_worker(llm_module, notices: queue.Queue) -> None:
    from tools import clawbot

    last_model_error = last_push_error = float('-inf')
    while True:
        item = notices.get()
        if item is None:
            return
        try:
            binding = clawbot.load_binding()
            if not (binding.get('context_token') and binding.get('private_notify_enabled', True)):
                continue
            decision = None
            remaining = item['deadline'] - time.monotonic()
            if remaining > 0 and binding.get('notify_enabled', True) and llm_module.enabled():
                try:
                    decision = llm_module.decide(
                        item['text'], role=item['role'], channel=item['channel'],
                        sender=item['sender'], timeout=remaining)
                except Exception as exc:  # noqa: BLE001
                    # 模型仅补建议，不能影响原文送达。
                    now = time.monotonic()
                    if now - last_model_error >= 30:
                        print(f'[监听] 私聊建议不可用，仍推送原文：{exc}', file=sys.stderr)
                        last_model_error = now
            _send_private_notice(item, binding, decision)
        except Exception as exc:  # noqa: BLE001
            now = time.monotonic()
            if now - last_push_error >= 30:
                print(f'[监听] 私聊推送失败：{exc}', file=sys.stderr)
                last_push_error = now


def _watch_instance(pid: int, *, channels, args, interval: float, idle_threshold: float,
                    llm_module, llm_state: dict, decision_queue: queue.Queue,
                    save_handle, save_lock: threading.Lock,
                    shared_events: dict, shared_alerts: dict,
                    shared_lock: threading.Lock,
                    stop_event: threading.Event) -> None:
    """监听单个游戏实例；每个实例独立维护场景、去重和推送节流。"""
    import pymem
    from tools._bridge_compat import ensure_bridge_compat
    from tools.bag_preview import BagReader, resolve_scene

    last_setup_error_at = 0.0
    while not stop_event.is_set():
        pm = None
        bridge = None
        process_gone = False
        role_name = ''
        tag = f'PID {pid}'
        try:
            pm = pymem.Pymem()
            pm.open_process_from_id(pid)
            bridge, _ = ensure_bridge_compat(pid)
            reader = BagReader(pm, bridge)
            cache_path = local_root(ROOT) / 'runtime' / 'cache' / f'bag_scene_{pid}.json'
            scene = resolve_scene(pm, reader.layout, cache_path)
            try:
                from tools.bag_operations import read_role
                role_name = read_role(reader, scene)[2]
            except Exception:  # noqa: BLE001
                role_name = ''
            tag = role_name or f'PID {pid}'
            print(f'监听 PID {pid}（角色：{role_name or "未知"}）'
                  f' 频道：{"、".join(channel_label(channel) for channel in channels)}')
            seen = {channel: set() for channel in channels}
            question_at = {channel: 0.0 for channel in channels}
            watch_keywords = tuple(DEFAULT_WATCH_NAMES) + tuple(
                str(word) for word in args.watch_name if str(word).strip())
            recent_text: dict[tuple, deque] = defaultdict(deque)
            pushed_at: dict[tuple, float] = {}
            push_error_at = [0.0]
            push_skip_at = [0.0]
            death_error_at = [0.0]
            alert_at = [0.0]
            shot_at = [0.0]
            # 高置信度算术题：等玩家 answer_delay 秒没回应就自动作答。
            pending_answers: dict[int, dict] = {}
            initialize = True
            history_anomalies = 0
            last_error_at = 0.0
            while not stop_event.is_set():
                binding_now: dict = {}
                try:
                    from tools import clawbot
                    binding_now = clawbot.load_binding()
                    watch_names = tuple(
                        str(item).strip() for item in
                        (binding_now.get('watch_names') or [])
                        if str(item).strip())
                except Exception:  # noqa: BLE001
                    watch_names = ()
                try:
                    auto_answer_delay = float(
                        binding_now.get('auto_answer_delay_seconds', 5) or 0)
                except (TypeError, ValueError):
                    auto_answer_delay = 5.0
                auto_answer_delay = min(120.0, max(0.0, auto_answer_delay))
                try:
                    messages = read_chat_messages(reader, scene, channels, stable=False)
                    for channel in channels:
                        for ident, session_unit, name, text in messages.get(channel, []):
                            if ident in seen[channel]:
                                continue
                            if channel == CHAT_RECORD:
                                # 记录频道：只关心死亡/击杀，无人值守时才推送。
                                seen[channel].add(ident)
                                killer = death_killer(text)
                                if killer:
                                    print(f'[{tag}] [死亡] 击杀者：{killer}')
                                    if not history and idle_seconds() >= idle_threshold:
                                        try:
                                            from tools import clawbot
                                            binding = clawbot.load_binding()
                                            if (binding.get('notify_enabled', True)
                                                    and binding.get('context_token')):
                                                clawbot.send_text(
                                                    clawbot.format_notice(
                                                        '死亡', role=role_name,
                                                        fields=[('击杀者', killer)]))
                                                print(f'[{tag}] [死亡] 已推送', flush=True)
                                        except Exception as death_exc:  # noqa: BLE001
                                            now_death = time.monotonic()
                                            if now_death - death_error_at[0] >= 30:
                                                print(f'[{tag}] [死亡] 推送失败：{death_exc}',
                                                      file=sys.stderr)
                                                death_error_at[0] = now_death
                                continue
                            history = initialize
                            kind = quiz_kind(text)
                            answer = arithmetic_answer(text) if kind == 'question' else ''
                            if kind == 'short':
                                recent = (time.monotonic() - question_at[channel]
                                          <= _QUESTION_MEMORY_SECONDS)
                                kind = 'answer' if recent else ''
                            if kind == 'question':
                                question_at[channel] = time.monotonic()
                            reasons = anomaly_reasons(name, text, watch_names, watch_keywords)
                            now = time.monotonic()
                            is_self = bool(name and role_name and name == role_name)
                            watch_hit = (not is_self
                                         and sender_on_watch_list(name, watch_names,
                                                                  watch_keywords))
                            if kind == 'question' and not history and watch_hit:
                                # 名单/内置监测的人在提问：面板读到后会暂停攻击等用户处理。
                                write_watch_alert(pid, name=name,
                                                  channel=channel_label(channel),
                                                  text=text, answer=answer)
                            if is_self or kind in ('answer', 'short'):
                                # 玩家自己作答或已有人给出答案，取消自动作答。
                                pending_answers.pop(channel, None)
                            if kind == 'question' and answer and not history and not is_self:
                                # 高置信度（确定性算式）答案先挂起，等玩家几秒没回应再发。
                                pending_answers[channel] = {
                                    'answer': answer,
                                    'question': _TAG_RE.sub('', text).strip()[:120],
                                    'at': now,
                                    'target': (int(session_unit or 0)
                                               if channel == CHAT_PRIVATE else 0),
                                    'sender': name or '',
                                }
                            # 重复刷屏检测先做，结果一并交给模型/规则判定。
                            key = (channel, session_unit or name or '')
                            bucket = recent_text[key]
                            while bucket and now - bucket[0][0] > _REPEAT_WINDOW_SECONDS:
                                bucket.popleft()
                            repeat = sum(1 for _at, value in bucket if value == text) + 1
                            if repeat >= _REPEAT_LIMIT:
                                reasons.append(f'{_REPEAT_WINDOW_SECONDS:g}秒内重复{repeat}次')
                            bucket.append((now, text))
                            # 关注发送者已有确定的提醒依据，不等待模型；其他消息由模型辅助分辨答题。
                            model_verdict: dict = {}
                            if (not history and not is_self and not watch_hit and llm_module is not None
                                    and llm_state['ready']
                                    and channel not in (CHAT_SYSTEM, CHAT_PRIVATE)):
                                try:
                                    model_verdict = llm_module.classify_message(
                                        text, role=role_name,
                                        channel=channel_label(channel),
                                        sender=name or str(session_unit or '未知'))
                                except Exception as model_exc:  # noqa: BLE001
                                    if not llm_state['error_reported']:
                                        print(f'[{tag}] [决策模型] 分类失败，回退关键词：'
                                              f'{model_exc}', file=sys.stderr)
                                        llm_state['error_reported'] = True
                                    model_verdict = {}
                            model_reason = str(model_verdict.get('reason') or '').strip()
                            category = classify_category(
                                str(model_verdict.get('category') or ''), model_reason,
                                reasons, kind, watch_hit, text=text)
                            trigger_reasons = alert_reasons(name, text, watch_names, watch_hit)
                            if history and category in ('anomaly', 'watch'):
                                history_anomalies += 1
                            quiz_push = (category == 'quiz' and not args.no_quiz_push)
                            notify_needed = category in ('anomaly', 'watch') or quiz_push
                            event_key = (channel, name or session_unit or '', text)
                            duplicate = False
                            if notify_needed and not history and not is_self:
                                # 多开时同一条消息会出现在多个实例里，全局只推送一次。
                                with shared_lock:
                                    last_at = shared_events.get(event_key, 0.0)
                                    if 0.0 <= now - last_at < _REPEAT_WINDOW_SECONDS:
                                        duplicate = True
                                    else:
                                        shared_events[event_key] = now
                                        if len(shared_events) > 500:
                                            cutoff = now - _REPEAT_WINDOW_SECONDS
                                            stale = [k for k, at in shared_events.items()
                                                     if at < cutoff]
                                            for stale_key in stale:
                                                shared_events.pop(stale_key, None)
                            if (category in ('anomaly', 'watch') and not history
                                    and not args.no_alert and not is_self):
                                try:
                                    from tools import clawbot
                                    alert_on = bool(clawbot.load_binding().get(
                                        'alert_on_anomaly', True))
                                except Exception:  # noqa: BLE001
                                    alert_on = True
                                if (alert_on and any_farm_running()
                                        and now - alert_at[0] >= 10.0):
                                    # 告警单独去重：多个实例只响一次。
                                    alert_duplicate = False
                                    with shared_lock:
                                        last_alert = shared_alerts.get(event_key, 0.0)
                                        if 0.0 <= now - last_alert < _REPEAT_WINDOW_SECONDS:
                                            alert_duplicate = True
                                        else:
                                            shared_alerts[event_key] = now
                                    if not alert_duplicate:
                                        alert_at[0] = now
                                        topmost = alert_game_window(pid)
                                        play_alert_sound()
                                        shown = trigger_reasons or ['关注名单发言']
                                        alert_label = ('异常巡察' if category == 'anomaly'
                                                       else '关注名单')
                                        print(f'[{tag}] [告警] {alert_label}：'
                                              f'{"已置顶游戏窗口" if topmost else "置顶窗口失败"}，'
                                              f'已播放警示音（{name or "未知"}：'
                                              f'{"；".join(shown)}）',
                                              file=sys.stderr, flush=True)
                                        disk_log('聊天告警',
                                                 f'PID {pid} {role_name}｜{channel_label(channel)}｜'
                                                 f'{name or "未知"}：{notice_text(text)!r}｜'
                                                 f'{alert_label}｜原因：{"；".join(shown)}｜'
                                                 f'窗口置顶={topmost}，已播放警示音',
                                                 level=logging.WARNING)
                            if (notify_needed and not args.no_push
                                    and not history and not duplicate and not is_self):
                                push_key = (channel, session_unit or name or '', text)
                                if now - pushed_at.get(push_key, 0) >= _REPEAT_WINDOW_SECONDS:
                                    try:
                                        from tools import clawbot
                                        binding = clawbot.load_binding()
                                        # 检测类通知一直推，不再按无人值守过滤。
                                        if (binding.get('notify_enabled', True)
                                                and binding.get('context_token')):
                                            clean = notice_text(text)
                                            sender = name or session_unit or '未知'
                                            lines = [clean]
                                            if category == 'anomaly':
                                                label = '异常'
                                                shown = trigger_reasons
                                                lines.append(f'原因：{"；".join(shown)}')
                                            elif category == 'watch':
                                                label = '私聊' if channel == CHAT_PRIVATE else '名单'
                                            else:
                                                label = '答题'
                                                if model_reason:
                                                    lines.append(f'原因：{model_reason}')
                                            if answer:
                                                lines.append(f'算术答案：{answer}')
                                            text_out = clawbot.format_notice(
                                                label, role=role_name,
                                                channel=channel_label(channel),
                                                fields=[('来源', sender)],
                                                body='\n'.join(lines))
                                            shot = None
                                            if (verbose_diagnostics() and bool(binding.get('watch_screenshot_enabled', True))
                                                    and watch_hit
                                                    and now - shot_at[0] >= 30.0):
                                                shot_at[0] = now
                                                try:
                                                    from tools import clawbot_shot
                                                    shot = clawbot_shot.capture_shot(
                                                        pid, tag='watch')
                                                except Exception:  # noqa: BLE001
                                                    shot = None
                                            if shot is not None:
                                                clawbot.send_text_and_image(
                                                    text_out, shot, binding)
                                            else:
                                                clawbot.send_text(text_out, binding)
                                            pushed_at[push_key] = now
                                            print(f'[{tag}] [推送] 已发送：{label} '
                                                  f'{channel_label(channel)} {sender}'
                                                  f'{"（含截图）" if shot is not None else ""}',
                                                  flush=True)
                                        elif now - push_skip_at[0] >= 30:
                                            if not binding.get('notify_enabled', True):
                                                skip = '设置中关闭了异常/答题推送'
                                            elif not binding.get('context_token'):
                                                skip = ('ClawBot 没有推送凭证，'
                                                        '请先在微信给机器人发消息')
                                            else:
                                                skip = ''
                                            if skip:
                                                print(f'[{tag}] [推送] 未发送（{skip}）',
                                                      file=sys.stderr if binding.get('notify_enabled', True) else sys.stdout)
                                                push_skip_at[0] = now
                                    except Exception as push_exc:  # noqa: BLE001
                                        if now - push_error_at[0] >= 30:
                                            print(f'[{tag}] ClawBot 推送失败：{push_exc}',
                                                  file=sys.stderr)
                                            push_error_at[0] = now
                            if (channel == CHAT_PRIVATE and not reasons and not notify_needed and not history
                                    and not args.no_push and not args.no_private_push
                                    and not is_self):
                                push_key = (channel, session_unit or name or '', text)
                                if now - pushed_at.get(push_key, 0) >= _REPEAT_WINDOW_SECONDS:
                                    try:
                                        from tools import clawbot
                                        binding = clawbot.load_binding()
                                        if not binding.get('private_notify_enabled', True):
                                            skip = '设置中关闭了普通私聊推送'
                                        elif not binding.get('context_token'):
                                            skip = ('ClawBot 没有推送凭证，'
                                                    '请先在微信给机器人发消息')
                                        else:
                                            skip = ''
                                        talker = name or (
                                            f'unit {session_unit}' if session_unit else '未知')
                                        if skip:
                                            print(f'[{tag}] [私聊] 未推送（{skip}）：{talker}',
                                                  file=sys.stderr if binding.get('private_notify_enabled', True) else sys.stdout)
                                        else:
                                            item = {
                                                'text': text, 'channel': channel_label(channel),
                                                'sender': talker, 'role': role_name, 'pid': pid,
                                                'unit': session_unit,
                                                'deadline': time.monotonic() + _PRIVATE_ADVICE_TIMEOUT,
                                            }
                                            queued = False
                                            if (not kind and llm_module is not None and llm_state['ready']
                                                    and binding.get('notify_enabled', True)
                                                    and not _private_ack(text)):
                                                try:
                                                    decision_queue.put_nowait(item)
                                                    queued = True
                                                except queue.Full:
                                                    pass
                                            if not queued:
                                                _send_private_notice(item, binding)
                                            pushed_at[push_key] = now
                                    except Exception as push_exc:  # noqa: BLE001
                                        if now - push_error_at[0] >= 30:
                                            print(f'[{tag}] ClawBot 推送失败：{push_exc}',
                                                  file=sys.stderr)
                                            push_error_at[0] = now
                            if len(pushed_at) > 500:
                                cutoff = now - _REPEAT_WINDOW_SECONDS
                                pushed_at = {key: at for key, at in pushed_at.items()
                                             if at >= cutoff}
                            if save_handle is not None:
                                with save_lock:
                                    save_handle.write(json.dumps({
                                        'time': time.strftime('%Y-%m-%d %H:%M:%S'),
                                        'epoch': time.time(),
                                        'pid': pid,
                                        'role': role_name,
                                        'channel': channel,
                                        'channel_name': channel_label(channel),
                                        'unit': session_unit,
                                        'sender': name,
                                        'message_id': ident,
                                        'text': text,
                                        'quiz': kind,
                                        'answer': answer,
                                        'anomaly': category == 'anomaly',
                                        'anomaly_reasons': trigger_reasons if category == 'anomaly' else [],
                                        'category': category,
                                        'watch_hit': watch_hit,
                                        'alert_reasons': trigger_reasons,
                                        'rule_reasons': reasons,
                                        'model_category': model_verdict.get('category', ''),
                                        'model_reason': model_reason,
                                        'history': history,
                                    }, ensure_ascii=False) + '\n')
                                    save_handle.flush()
                            if not (history and args.no_history):
                                show = True
                                if args.quiz or args.anomaly:
                                    show = ((args.quiz and kind) or
                                            (args.anomaly and category in ('anomaly', 'watch')))
                                if show:
                                    prefix = f'[{tag}] [{channel_label(channel)}] '
                                    mark = {'question': '[疑似题目] ',
                                            'answer': '[疑似答案] '}.get(kind, '')
                                    anomaly_mark = {'anomaly': '[异常] ', 'watch': '[名单] '}.get(category, '')
                                    talker = f'{name}：' if name else ''
                                    extra = (f', unit={session_unit}'
                                             if channel == CHAT_PRIVATE and session_unit else '')
                                    solved = f'  [算术答案: {answer}]' if answer else ''
                                    why = f'  [告警依据: {"；".join(trigger_reasons)}]' if category in ('anomaly', 'watch') else ''
                                    print(f'{prefix}{anomaly_mark}{mark}{talker}{text}'
                                          f'  (id={ident}{extra}){solved}{why}')
                            seen[channel].add(ident)
                    for channel in due_answers(pending_answers, time.monotonic(),
                                               auto_answer_delay):
                        item = pending_answers.pop(channel, None)
                        if not item:
                            continue
                        target = int(item.get('target') or 0)
                        if channel == CHAT_PRIVATE and target <= 0:
                            # 私聊没有目标 unit 发不出去，别让异常打断监听。
                            print(f'[{tag}] [自动作答] 私聊缺少目标 unit，已跳过',
                                  file=sys.stderr)
                            continue
                        try:
                            bridge.chat_send(scene_address=scene, channel=channel,
                                             text=item['answer'],
                                             target_unit_id=target,
                                             timeout=3.0)
                        except Exception as send_exc:  # noqa: BLE001
                            print(f'[{tag}] [自动作答] 发送失败：{send_exc}',
                                  file=sys.stderr)
                            continue
                        print(f'[{tag}] [自动作答] {channel_label(channel)} '
                              f'答案：{item["answer"]}', flush=True)
                        try:
                            from tools import clawbot
                            clawbot.send_text(clawbot.format_notice(
                                '答题', role=role_name, channel=channel_label(channel),
                                fields=[('来源', '自动回复'),
                                        ('题目', item.get('question') or '')],
                                body=f'答案：{item["answer"]}'))
                        except Exception:  # noqa: BLE001
                            pass
                    if initialize and history_anomalies:
                        print(f'[{tag}] 启动时跳过 {history_anomalies} 条历史异常消息'
                              '（不推送、不告警；新消息才会触发）')
                        history_anomalies = 0
                    initialize = False
                except Exception as exc:  # noqa: BLE001 - 监听循环需要持续存活
                    now = time.monotonic()
                    if now - last_error_at >= 3:
                        print(f'[{tag}] 读取失败：{exc}', file=sys.stderr)
                        last_error_at = now
                    if '场景' in str(exc):
                        try:
                            scene = resolve_scene(pm, reader.layout, cache_path)
                            from tools.bag_operations import read_role
                            role_name = read_role(reader, scene)[2]
                            tag = role_name or f'PID {pid}'
                        except Exception:  # noqa: BLE001
                            pass
                        # 换图后聊天列表会重建，重新建立基线。
                        seen = {channel: set() for channel in channels}
                        question_at = {channel: 0.0 for channel in channels}
                        pending_answers.clear()
                        recent_text.clear()
                        initialize = not args.no_history
                time.sleep(interval)
        except Exception as exc:  # noqa: BLE001
            if not _process_alive(pid):
                process_gone = True
                break
            now = time.monotonic()
            if now - last_setup_error_at >= 30.0:
                print(f'[监听] PID {pid} 暂时不可用：{exc}', file=sys.stderr)
                last_setup_error_at = now
            stop_event.wait(3.0)
        finally:
            if bridge is not None:
                try:
                    bridge.close()
                except Exception:
                    pass
            if pm is not None:
                # open_process_from_id 失败或游戏在清理期间退出时，pymem 的
                # close_process 会抛 ProcessError；收尾不能再制造线程异常。
                try:
                    if getattr(pm, 'process_handle', None):
                        pm.close_process()
                except Exception:
                    pass
        if process_gone:
            print(f'[监听] PID {pid} 已退出，停止该实例监听')
            break
    print(f'[监听] 已停止监听 PID {pid}（{tag}）')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='持续监听游戏聊天频道（只读；多开共享一个监听进程）')
    parser.add_argument('--pid', type=int, nargs='*', default=[],
                        help='只监听指定 PID（可多个）；不传时自动监听所有游戏进程')
    parser.add_argument('--channel', nargs='*', default=list(DEFAULT_CHANNELS),
                        help='频道名称或 ChatChannelType 数值')
    parser.add_argument('--interval', type=float, default=0.5, help='轮询间隔秒数，默认 0.5')
    parser.add_argument('--no-history', action='store_true', help='不打印启动时已有的消息')
    parser.add_argument('--save', nargs='?', const='', default=None,
                        help='追加保存 JSONL；不传路径时写 runtime/chat/chat_日期.jsonl')
    parser.add_argument('--quiz', action='store_true', help='控制台只显示疑似答题/答案消息')
    parser.add_argument('--watch-name', nargs='*', default=[],
                        help='额外监测的发送者名称关键词，默认已含“异常数据”“异常巡察”')
    parser.add_argument('--anomaly', action='store_true', help='控制台只显示异常玩家/异常消息')
    parser.add_argument('--no-push', action='store_true', help='不把任何消息推送到 ClawBot')
    parser.add_argument('--no-alert', action='store_true',
                        help='识别到异常且正在挂机时不置顶游戏窗口、不播放警示音')
    parser.add_argument('--no-private-push', action='store_true', help='不推送普通私聊消息')
    parser.add_argument('--no-quiz-push', action='store_true', help='不推送答题类消息')
    parser.add_argument('--idle-seconds', type=float, default=120.0,
                        help='判定无人值守的空闲秒数，默认 120')
    parser.add_argument('--no-model', action='store_true', help='不使用本地小模型辅助识别')
    parser.add_argument('--parent-pid', type=int, default=0,
                        help='父进程 PID（面板）；父进程退出后监听自动结束')
    parser.add_argument('--startup-check', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    try:
        channels = parse_channels(args.channel)
    except ValueError as exc:
        print(f'[监听] {exc}', file=sys.stderr)
        return 2
    # 记录频道固定加入：死亡/击杀信息从这里取。
    channels = tuple(dict.fromkeys(tuple(channels) + (CHAT_RECORD,)))

    if args.startup_check:
        # 与实际监听使用相同的导入；不读游戏、不发消息、不占共享监听锁。
        import pymem  # noqa: F401
        from tools._bridge_compat import ensure_bridge_compat  # noqa: F401
        from tools.bag_preview import BagReader, resolve_scene  # noqa: F401
        from tools import clawbot, clawbot_shot, llm_decision  # noqa: F401

        print('[监听自检] 聊天监听入口与依赖加载成功', flush=True)
        return 0

    explicit = [int(value) for value in (args.pid or [])]
    if not explicit:
        explicit = discover_game_pids()
        if not explicit:
            print('[监听] 未找到侠义九州进程，请先启动游戏或指定 --pid', file=sys.stderr)
            return 2

    interval = max(0.2, float(args.interval))
    idle_threshold = max(0.0, float(args.idle_seconds))
    lock_path = claim_listener_lock()
    if lock_path is None:
        return 0

    save_handle = None
    save_lock = threading.Lock()
    shared_events: dict[tuple, float] = {}
    shared_alerts: dict[tuple, float] = {}
    shared_lock = threading.Lock()
    llm_module = None
    llm_state = {'ready': False, 'error_reported': False}
    decision_queue: queue.Queue = queue.Queue(maxsize=8)
    stop_events: dict[int, threading.Event] = {}
    threads: dict[int, threading.Thread] = {}
    try:
        if args.save is not None:
            if args.save:
                save_path = Path(args.save)
                save_path.parent.mkdir(parents=True, exist_ok=True)
                save_handle = save_path.open('a', encoding='utf-8')
                print(f'消息追加保存到 {save_path}')
            elif verbose_diagnostics():
                chat_dir = local_root(ROOT) / 'runtime' / 'chat'

                def today_chat_log() -> Path:
                    return chat_dir / f'chat_{time.strftime("%Y%m%d")}.jsonl'

                chat_dir.mkdir(parents=True, exist_ok=True)
                with today_chat_log().open('ab'):
                    pass  # Create the initial log before the first message arrives.
                save_handle = DiagnosticTextSink(today_chat_log, 8 * MIB)
                print(f'消息追加保存到 {chat_dir}（按天轮转）')

        if not args.no_model:
            from tools import llm_decision
            llm_module = llm_decision
            if llm_decision.enabled():
                def warm_llm() -> None:
                    print('[决策模型] 首次使用会按需下载本地决策模型到 runtime/models')
                    result = llm_decision.warm_up()
                    llm_state['ready'] = bool(result.get('ready'))
                    if not llm_state['ready']:
                        reason = (result.get('error') or result.get('hint')
                                  or result.get('reason'))
                        print(f'[决策模型] 未启用：{reason}', file=sys.stderr)
                threading.Thread(target=warm_llm, daemon=True,
                                 name='chat-llm').start()

                threading.Thread(target=_private_notice_worker, args=(llm_module, decision_queue),
                                 daemon=True, name='chat-decision').start()
            else:
                print('[决策模型] 已在设置中关闭')

        def start(pid: int) -> None:
            event = threading.Event()
            thread = threading.Thread(
                target=_watch_instance, daemon=True, name=f'chat-watch-{pid}',
                kwargs=dict(pid=pid, channels=channels, args=args, interval=interval,
                            idle_threshold=idle_threshold, llm_module=llm_module,
                            llm_state=llm_state, decision_queue=decision_queue,
                            save_handle=save_handle, save_lock=save_lock,
                            shared_events=shared_events, shared_alerts=shared_alerts,
                            shared_lock=shared_lock,
                            stop_event=event))
            stop_events[pid] = event
            threads[pid] = thread
            thread.start()

        def stop(pid: int) -> None:
            event = stop_events.pop(pid, None)
            if event is not None:
                event.set()
            threads.pop(pid, None)

        for pid in explicit:
            start(pid)
        print(f'[监听] 共享监听已启动：{", ".join(str(pid) for pid in explicit)}'
              '（Ctrl+C 停止）')

        last_discover = time.monotonic()
        while True:
            if args.parent_pid and not _process_alive(args.parent_pid):
                print('[监听] 所属面板已退出，监听结束')
                return 0
            if not args.pid:
                now = time.monotonic()
                if now - last_discover >= 10.0:
                    last_discover = now
                    current = set(discover_game_pids())
                    for pid in current - set(threads):
                        print(f'[监听] 发现新实例 {pid}，加入监听')
                        start(pid)
                    for pid in set(threads) - current:
                        print(f'[监听] 实例 {pid} 已退出，停止监听')
                        stop(pid)
            time.sleep(2.0)
    except KeyboardInterrupt:
        print('\n[监听] 已停止')
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f'[监听] 启动失败：{exc}', file=sys.stderr)
        return 1
    finally:
        for event in stop_events.values():
            event.set()
        for thread in list(threads.values()):
            thread.join(timeout=3.0)
        release_listener_lock(lock_path)
        if save_handle is not None:
            save_handle.close()


if __name__ == '__main__':
    raise SystemExit(main())
