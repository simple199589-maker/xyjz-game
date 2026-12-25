# -*- coding: utf-8 -*-
"""构建渠道判定：源码运行为 dev，冻结打包默认为 prod。

只做渠道判断，不读不存在的 build_profile.json；需要强制渠道时用
``XYJZ_CHANNEL=dev|prod`` 覆盖。
"""
from __future__ import annotations

import os
import sys


def channel() -> str:
    """返回 ``dev`` 或 ``prod``；未知环境变量值忽略。"""
    override = os.environ.get("XYJZ_CHANNEL", "").strip().lower()
    if override in {"dev", "prod"}:
        return override
    return "prod" if bool(getattr(sys, "frozen", False)) else "dev"


def is_dev_build() -> bool:
    """开发构建才显示测试面板入口等开发能力。"""
    return channel() == "dev"


def is_source_runtime() -> bool:
    """源码启动与冻结程序使用不同入口，和渠道覆盖设置无关。"""
    return not bool(getattr(sys, "frozen", False))


def verbose_diagnostics() -> bool:
    """Heavy diagnostics are available from development source runs only."""
    return is_source_runtime() and is_dev_build()


def panel_hotkey() -> str:
    from app.core.hotkey_config import load
    return load(0x7b if is_source_runtime() else 0x2e)["panel"]


__all__ = ["channel", "is_dev_build"]
