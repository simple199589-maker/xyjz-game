# -*- coding: utf-8 -*-
"""收集资源执行循环；接取调用必须通过状态回读确认。"""
from __future__ import annotations

from typing import Any, Callable


def run_resource_tasks(*, read_state: Callable[[], dict[str, Any]],
                       receive: Callable[[], Any], wait: Callable[[float], bool],
                       log: Callable[[str], None], polls: int = 10) -> None:
    """每次只发一个请求；状态未确认或出现进行中任务时停止。"""
    while True:
        if wait(0):
            raise RuntimeError("已停止")
        before = read_state()
        remain = int(before["remaining"])
        if int(before["current_type"]):
            raise RuntimeError("已有帮会任务进行中，请手动完成后重试")
        if remain == 0:
            log("收集资源：今日次数已用完")
            return
        log(f"收集资源：准备领取，剩余 {remain} 次")
        result = receive()
        if not isinstance(result, dict) or result.get("dispatched") is not True:
            raise RuntimeError("接取请求未确认发出，停止处理")
        for _ in range(polls):
            if wait(1):
                raise RuntimeError("已停止；上次领取结果尚未确认，请检查游戏任务状态")
            after = read_state()
            current = int(after["current_type"])
            remaining = int(after["remaining"])
            if current:
                raise RuntimeError("帮会任务进行中，可能缺少材料，请手动处理")
            if remaining == remain - 1:
                log(f"收集资源：完成一次，剩余 {remaining} 次")
                break
            if remaining != remain:
                raise RuntimeError("剩余次数变化异常，请检查游戏状态")
        else:
            raise RuntimeError("接取后未确认完成，可能缺少材料或请求失败，请手动检查")
