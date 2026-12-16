# -*- coding: utf-8 -*-
"""在游戏场景中读取邮箱并逐封领取附件，不依赖邮箱窗口。"""
from __future__ import annotations

import json
from typing import Any, Callable

from tools.mail_object_reader import _read_i32, _read_i64, _read_ptr, layout_from_reflection, read_utf16_string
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


def read_mail_details(pm: Any, bridge: Any, scene: int) -> list[dict[str, Any]]:
    """读取邮件标题、正文、通宝和附件道具，用于统计售出记录。"""
    layout = layout_from_reflection(bridge.mail_reflect())
    scene_layout = task_layout(bridge.task_reflect())
    if not _valid_game_scene(pm, scene, scene_layout):
        raise RuntimeError("游戏场景不可用")
    component = find_scene_component(pm, scene, 'Sining.MailComponent')
    if not component or _read_ptr(pm, component) != layout.mail_component_class:
        raise RuntimeError("邮箱尚未加载，无法读取邮件详情")
    container = _read_ptr(pm, component + layout.mail_items)
    if 'List<' not in layout.mail_items_type or not container:
        raise RuntimeError("邮箱列表不可用或布局已变化")
    array, size = _read_ptr(pm, container + 16), _read_i32(pm, container + 24)
    length = _read_i64(pm, array + 24) if array else None
    if size is None or length is None or not 0 <= size <= length <= 200:
        raise RuntimeError("邮箱列表不完整")
    names: dict[int, str] = {}
    if layout.mail_info_class and layout.mail_info_items:
        try:
            from tools.bag_preview import item_config_names
            names = item_config_names()
        except Exception:
            names = {}
    result = []
    for index in range(size):
        item = _read_ptr(pm, array + 32 + index * 8)
        if not item or _read_ptr(pm, item) != layout.mail_item_class:
            raise RuntimeError("邮箱列表含无效邮件")
        mail_id = _read_i64(pm, item + layout.mail_id)
        state = _read_i32(pm, item + layout.mail_state)
        if not mail_id or mail_id <= 0 or state not in (0, 1, 2, 3, 4):
            raise RuntimeError("邮件状态不可确认")
        row = {
            "mail_id": int(mail_id),
            "state": int(state),
            "title": read_utf16_string(pm, _read_ptr(pm, item + layout.title)),
            "content": read_utf16_string(pm, _read_ptr(pm, item + layout.content)),
            "money": 0,
            "items": [],
        }
        info = _read_ptr(pm, item + layout.mail_item_info) if layout.mail_item_info else 0
        if info and layout.mail_info_class and _read_ptr(pm, info) == layout.mail_info_class:
            if layout.mail_info_money:
                money = _read_i64(pm, info + layout.mail_info_money)
                if money is not None and money > 0:
                    row["money"] = int(money)
            items_ptr = _read_ptr(pm, info + layout.mail_info_items) if layout.mail_info_items else 0
            if items_ptr:
                item_array = _read_ptr(pm, items_ptr + 16)
                item_size = _read_i32(pm, items_ptr + 24)
                if item_array and item_size is not None and 0 <= item_size <= 200:
                    for j in range(item_size):
                        obj = _read_ptr(pm, item_array + 32 + j * 8)
                        if not obj:
                            continue
                        config_id = _read_i32(pm, obj + 84)
                        count = _read_i32(pm, obj + 88)
                        if not config_id or config_id <= 0 or not count or count <= 0:
                            continue
                        row["items"].append({
                            "config_id": int(config_id),
                            "name": names.get(config_id, ""),
                            "count": int(count),
                        })
        result.append(row)
    if _read_ptr(pm, component + layout.mail_items) != container or not _valid_game_scene(pm, scene, scene_layout):
        raise RuntimeError("读取邮箱期间场景发生变化")
    return result


def claim_all(*, read: Callable[[], dict[int, int]], claim: Callable[[int], Any],
              wait: Callable[[float], bool], log: Callable[[str], None], attempts: int = 25) -> int:
    # 1=未读，2=已读无待领附件，3=未领取，4=已领取。
    initial = read()
    ids = [mail_id for mail_id, state in initial.items() if state in (1, 3)]
    count = 0
    for mail_id in ids:
        if wait(0):
            raise RuntimeError("已停止")
        before = read().get(mail_id)
        if before is None or before in (2, 4):
            # 邮件已被移除、已读无附件或已领取，都无需再次领取。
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
            if after == 2 or after is None:
                # 未读邮件本身可能没有附件，领取后只会转为“已读无待领附件”；
                # 或邮件已被服务端移除。两种都不应继续等待“已领取”状态。
                log("邮件已处理（无待领附件或已移除）")
                break
        else:
            raise RuntimeError("邮件领取后状态未确认，请检查邮箱")
    return count
