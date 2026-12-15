# -*- coding: utf-8 -*-
"""全局异常捕获：主线程与后台线程异常统一写入磁盘日志。"""
from __future__ import annotations

import sys
import threading
from typing import Any


def _write_exception(tag: str, exc: BaseException) -> None:
    try:
        from app.core.logging import disk_log_exception

        disk_log_exception(tag, exc)
    except Exception:
        pass


def _excepthook(exc_type: Any, exc: BaseException, _tb: Any) -> None:
    _write_exception("未捕获异常", exc)


def _thread_excepthook(args: Any) -> None:
    exc = getattr(args, "exc_value", None)
    if exc is not None:
        _write_exception("线程异常", exc)


def install_crash_handlers() -> None:
    """幂等安装；不覆盖用户可能已有的自定义钩子之外的任何逻辑。"""
    if not getattr(sys, "excepthook", None) or getattr(sys, "excepthook", None) is sys.__excepthook__:
        sys.excepthook = _excepthook
    try:
        threading.excepthook = _thread_excepthook
    except (AttributeError, NotImplementedError):
        pass
