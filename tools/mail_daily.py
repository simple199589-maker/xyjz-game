# -*- coding: utf-8 -*-
"""在游戏场景中读取邮箱并逐封领取附件，不依赖邮箱窗口。"""
from __future__ import annotations

import json
from typing import Any, Callable

from tools.mail_object_reader import _read_i32, _read_i64, _read_ptr, layout_from_reflection
from tools.task_live_reader import find_scene_component, layout_from_reflection as task_layout, _valid_game_scene


def read_mail_states(pm: Any, bridge: Any, scene: int) -> dict[int, int]:
    layout = layout_from_reflection(bridge.mail_reflect())
    scene_layout = task_layout(bridge.task_reflect())
    if not _valid_game_scene(pm, scene, scene_layout):
        raise RuntimeError("游戏场景不可用")
    component = find_scene_component(pm, scene, 'Sining.MailComponent')
    if not component or _read_ptr(pm, component) != layout.mail_component_class:
        raise RuntimeError("邮箱尚未加载，无法确认邮件列表")
    container = _read_ptr(pm, component + layout.mail_items)
    if 'List<' not in layout.mail_items_type or not container:
        raise RuntimeError("邮箱列表不可用或布局已变化")
    array, size = _read_ptr(pm, container + 16), _read_i32(pm, container + 24)
    length = _read_i64(pm, array + 24) if array else None
    if size is None or length is None or not 0 <= size <= length <= 200:
        raise RuntimeError("邮箱列表不完整")
    result = {}
    for index in range(size):
        item = _read_ptr(pm, array + 32 + index * 8)
        if not item or _read_ptr(pm, item) != layout.mail_item_class:
            raise RuntimeError("邮箱列表含无效邮件")
        mail_id, state = _read_i64(pm, item + layout.mail_id), _read_i32(pm, item + layout.mail_state)
        if not mail_id or mail_id <= 0 or state not in (0, 1, 2, 3, 4) or mail_id in result:
            raise RuntimeError("邮件状态不可确认")
        result[mail_id] = state
    if _read_ptr(pm, component + layout.mail_items) != container or not _valid_game_scene(pm, scene, scene_layout):
        raise RuntimeError("读取邮箱期间场景发生变化")
    return result


def claim_all(*, read: Callable[[], dict[int, int]], claim: Callable[[int], Any],
              wait: Callable[[float], bool], log: Callable[[str], None], attempts: int = 25) -> int:
    # 1=未读，3=未领取；2=已读无待领附件，4=已领取。
    initial = read()
    ids = [mail_id for mail_id, state in initial.items() if state in (1, 3)]
    count = 0
    for mail_id in ids:
        if wait(0):
            raise RuntimeError("已停止")
        before = read().get(mail_id)
        if before == 4:
            continue
        if before not in (1, 3):
            raise RuntimeError("邮件状态已变化，请检查邮箱")
        try:
            response = json.loads(claim(mail_id))
        except Exception as exc:
            raise RuntimeError(f"邮件领取结果不明，请检查邮箱后再操作：{exc}") from exc
        if response.get('dispatched') != 1:
            raise RuntimeError("邮件领取结果不明，请检查邮箱后再操作")
        for _ in range(attempts):
            if wait(0.2):
                raise RuntimeError("已停止；请检查邮件领取状态")
            after = read().get(mail_id)
            if after == 4:
                count += 1
                log("邮件附件已领取")
                break
        else:
            raise RuntimeError("邮件领取后状态未确认，请检查邮箱")
    return count
