# -*- coding: utf-8 -*-
"""Read chat channels and correlate new messages with new bag item identities."""
from __future__ import annotations

import re
import time
from collections import Counter
from typing import Any

from tools.bag_preview import _layout, _list_pointers
from tools.mail_object_reader import _read, _read_i32, _read_i64, _read_ptr, read_utf16_string
from tools.task_live_reader import _valid_game_scene, find_scene_component

# Sining.ChatChannelType（客户端 HybridCLR 热更程序集）。
CHAT_AREA = 2
CHAT_PRIVATE = 8
CHAT_SYSTEM = 16
CHAT_TEAM = 128
CHAT_RECORD = 256
CHAT_NEAR = 1024
CHAT_CHANNEL_NAMES = {
    CHAT_AREA: '区域',
    CHAT_PRIVATE: '私聊',
    CHAT_SYSTEM: '系统',
    CHAT_TEAM: '队伍',
    CHAT_RECORD: '记录',
    CHAT_NEAR: '附近',
}

_TAG = re.compile(r'\[/?color(?:=[^\]]+)?\]', re.IGNORECASE)
_ACQUIRED = re.compile(r'^获得：\s*(.+?)\s*[xX]\s*(\d+)\s*$')
_CHAT_LAYOUTS: dict[tuple[int, int], tuple[int, int, int]] = {}


class _MessagesChanged(RuntimeError):
    """A message list changed while a snapshot was being read."""


def _stable_message_snapshot(snapshot, attempts: int = 3):
    for attempt in range(attempts):
        try:
            first = snapshot()
            if snapshot() != first:
                raise _MessagesChanged('聊天消息读取期间发生变化')
            return first
        except _MessagesChanged:
            if attempt + 1 == attempts:
                raise
            time.sleep(0.05)


def acquisition(message: str) -> tuple[str, int] | None:
    plain = _TAG.sub('', message).strip()
    match = _ACQUIRED.fullmatch(plain)
    if not match:
        return None
    name = re.sub(r'\s*[（(]绑[）)]\s*$', '', match.group(1)).strip()
    quantity = int(match.group(2))
    return (name, quantity) if name and 0 < quantity <= 600 else None


def read_chat_messages(reader: Any, scene: int, channels=(CHAT_SYSTEM,), *,
                       required=(), stable: bool = True, tail: int | None = None) -> dict[int, list[tuple[int, int, str, str]]]:
    """读取指定频道的聊天快照，返回 {频道: [(消息ID, 会话UnitID, 发送者, 内容)]}。

    同一频道可能有多个列表（例如多个私聊会话），按消息 ID 合并去重。
    会话 UnitID 对私聊是对方角色 ID，用于回复。
    请求但尚未创建的频道返回空列表；``required`` 中的频道缺失则报错。
    ``stable=False`` 供持续监听使用：只读一次，避免活跃频道因双次快照
    不一致而反复重试。`tail` 只解析每个列表最后指定条数，适用于高频轮询。
    """
    pm, bridge = reader.pm, reader.bridge
    layout_key = (int(pm.process_id), int(bridge.build_id))
    layouts = _CHAT_LAYOUTS.get(layout_key)
    if layouts is None:
        layouts = (
            _layout(bridge, 'Sining.ChatComponent', {'ChatContent': 80}),
            _layout(bridge, 'Sining.ChatMessageList',
                    {'ChatChannelType': 80, 'UnitID': 88, 'Content': 104}),
            _layout(bridge, 'Sining.ChatItemTree', {'Name': 96, 'Message': 128}),
        )
        _CHAT_LAYOUTS[layout_key] = layouts
    chat_class, list_class, item_class = layouts
    wanted = tuple(dict.fromkeys(int(channel) for channel in channels))
    required = {int(channel) for channel in required}

    def snapshot():
        if not _valid_game_scene(pm, scene, reader.layout):
            raise RuntimeError('场景不可用')
        chat = find_scene_component(pm, scene, 'Sining.ChatComponent')
        if (not chat or _read_ptr(pm, chat) != chat_class or _read(pm, chat + 32, 1) != b'\x00'
                or _read_ptr(pm, chat + 56) != scene):
            raise RuntimeError('聊天组件不可读取')
        groups = _list_pointers(pm, _read_ptr(pm, chat + 80), 512)
        selected = []
        for obj in groups:
            if _read_ptr(pm, obj) != list_class:
                continue
            channel = _read_i32(pm, obj + 80)
            if channel in wanted:
                selected.append((channel, obj))
        missing = required.difference(channel for channel, _ in selected)
        if missing:
            names = '、'.join(CHAT_CHANNEL_NAMES.get(channel, str(channel))
                             for channel in sorted(missing))
            raise RuntimeError(f'{names}频道未找到')
        # 游戏切换界面时可能同时保留多个同类频道。合并它们并按消息 ID
        # 去重，避免把短暂的重复频道误报成结构错误；同一 ID 内容冲突仍视为不稳定。
        result: dict[int, dict[int, tuple[int, str, str]]] = {channel: {} for channel in wanted}
        for channel, channel_obj in selected:
            session_unit = _read_i64(pm, channel_obj + 88)
            if session_unit is None:
                raise RuntimeError('聊天会话不可读取')
            listing = _read_ptr(pm, channel_obj + 104)
            items = _list_pointers(pm, listing, 1000)
            recent = items if tail is None else items[-max(1, tail):]
            for obj in recent:
                ident = _read_i64(pm, obj + 16)
                name = read_utf16_string(pm, _read_ptr(pm, obj + 96))
                text = read_utf16_string(pm, _read_ptr(pm, obj + 128))
                if _read_ptr(pm, obj) != item_class or not ident:
                    raise RuntimeError('聊天消息不可读取')
                if not text:  # 物品、表情等非文本消息没有可读内容。
                    continue
                old = result[channel].get(ident)
                if old is not None and old != (session_unit, name, text):
                    raise _MessagesChanged('聊天消息读取不稳定')
                result[channel][ident] = (session_unit, name, text)
            if _list_pointers(pm, listing, 1000) != items:
                raise _MessagesChanged('聊天消息读取不稳定')
        return {channel: [(ident, session_unit, name, text)
                          for ident, (session_unit, name, text) in sorted(messages.items())]
                for channel, messages in result.items()}
    return _stable_message_snapshot(snapshot) if stable else snapshot()


def read_system_messages(reader: Any, scene: int) -> list[tuple[int, str]]:
    messages = read_chat_messages(reader, scene, (CHAT_SYSTEM,), required=(CHAT_SYSTEM,))
    return [(ident, text) for ident, _unit, _name, text in messages[CHAT_SYSTEM]]


def correlate(previous_messages: list[tuple[int, str]], messages: list[tuple[int, str]],
              previous_items: dict, current_items: dict, rows: list[dict]) -> list[dict]:
    """Only return uniquely counted new IDs corroborated by new acquisition messages."""
    previous_ids = {x[0] for x in previous_messages}
    if previous_messages and not previous_ids.intersection(x[0] for x in messages):
        return []  # possible overwritten messages; do not infer their contents
    obtained = Counter()
    for ident, message in messages:
        if ident not in previous_ids:
            entry = acquisition(message)
            if entry:
                obtained[entry[0]] += entry[1]
    added = set(current_items) - set(previous_items)
    by_name: dict[str, list[dict]] = {}
    for row in rows:
        if row['item_id'] in added:
            by_name.setdefault(row['name'], []).append(row)
    result = []
    for name, quantity in obtained.items():
        matches = by_name.get(name, [])
        if len(matches) == quantity:
            result.extend(matches)
    return result
