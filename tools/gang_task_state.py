# -*- coding: utf-8 -*-
"""只读帮会任务状态；布局须来自当前游戏运行时反射。"""
from __future__ import annotations

import json
from typing import Any

from tools.mail_object_reader import _read_i32, _read_ptr
from tools.task_live_reader import _find_scene_component, _find_scene_component_by_class_name, _valid_game_scene


class GangCaptureBusy(Exception):
    """查询所需抓包资源已被其他功能使用。"""


def refresh_gang_task_state(*, bridge: Any, scene: int, read_state: Any, wait: Any) -> dict[str, int]:
    """查询并核对与请求 RPC 匹配的帮会任务状态。"""
    from tools.trading_rpc_router import TradingRpcRouter
    from tools.trading_rpc_query import _decode, _scalar

    router = TradingRpcRouter(bridge)
    try:
        try:
            _, body = router.call(2_000_135, 10_000_135, lambda fields: True,
                                  lambda: _send_info(bridge, scene),
                                  should_stop=lambda: wait(0))
        except RuntimeError as exc:
            if str(exc) == '抓包缓冲区正在使用':
                raise GangCaptureBusy('抓包资源正被其他功能使用，无法刷新帮会任务状态，本次跳过') from exc
            raise
        fields = _decode(body)
        error = _scalar(fields, 92)
        if error:
            raise RuntimeError(f"查询帮会任务失败，错误码 {error}")
        expected = (_scalar(fields, 3), _scalar(fields, 5), _scalar(fields, 6))
        for _ in range(25):
            if wait(0.2):
                raise RuntimeError("已停止")
            state = read_state()
            if (state['remaining'], state['stage'], state['current_type']) == expected:
                return state
        raise RuntimeError("帮会任务状态未同步，请稍后重试")
    finally:
        router.close()


def _send_info(bridge: Any, scene: int) -> None:
    response = json.loads(bridge.gang_task_info(scene_address=scene))
    if response.get('dispatched') is not True:
        raise RuntimeError("帮会任务信息请求未发出")


def reflected_layout(raw: str) -> tuple[int, dict[str, int]]:
    data = json.loads(raw)
    if data.get("class") != "TaskDataComponent" or data.get("namespace") != "Sining":
        raise ValueError("帮会任务状态反射类型不匹配")
    address = int(data.get("class_address") or "0", 0)
    fields = {field.get("name"): int(field.get("offset", -1)) for field in data.get("fields", [])}
    expected = {"m_gangTaskRemainCount": 112, "<m_gangTaskCurStage>k__BackingField": 128,
                "<m_curGangTaskType>k__BackingField": 132}
    if address < 0x10000 or any(fields.get(name) != offset for name, offset in expected.items()):
        raise ValueError("帮会任务字段布局变化，停止读取")
    return address, expected


def read_gang_task_state(pm: Any, scene: int, scene_layout: Any, raw_reflection: str,
                         component: int = 0) -> dict[str, int]:
    if not _valid_game_scene(pm, scene, scene_layout):
        raise RuntimeError("游戏场景无效或已切换")
    klass, fields = reflected_layout(raw_reflection)
    if not (component and _read_ptr(pm, component) == klass
            and _read_ptr(pm, component + 40) == scene and _read_ptr(pm, component + 56) == scene):
        candidate = _find_scene_component_by_class_name(pm, scene, "Sining.TaskDataComponent")
        if candidate and _read_ptr(pm, candidate) == klass and _read_ptr(pm, candidate + 40) == scene and _read_ptr(pm, candidate + 56) == scene:
            component = candidate
        else:
            component = _find_scene_component(pm, scene, klass)
    if not component:
        raise RuntimeError("尚未定位当前场景的帮会任务状态")
    values = [_read_i32(pm, component + fields[name]) for name in fields]
    if any(value is None for value in values):
        raise RuntimeError("读取帮会任务状态失败")
    remain, stage, current = values
    if not (0 <= remain <= 1000 and 0 <= stage <= 100 and 0 <= current <= 1000000):
        raise RuntimeError("帮会任务状态异常")
    return {"remaining": remain, "stage": stage, "current_type": current, "component": component}
