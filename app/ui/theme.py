# -*- coding: utf-8 -*-
"""正式面板朴素样式：普通 Windows 控件样板（不自定义明亮配色）。

只用系统默认 ttk 主题（vista/xpnative），保留微软雅黑字体与灰色弱化标签。
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

FONT_FAMILY = "Microsoft YaHei UI"
TEXT = "#000000"
MUTED = "#555555"
SUCCESS = "#107C10"
ERROR = "#C42B1C"
WARN = "#9D6B00"

PHASE_TEXT = {
    "INJECTING": "正在注入",
    "WAITING_ROLE": "等待进入角色",
    "INITIALIZING": "初始化中",
    "READY": "就绪",
    "TRANSITION": "场景切换中",
    "STALE": "读取失效",
    "CLOSING": "关闭中",
}


def phase_text(phase: str) -> str:
    return PHASE_TEXT.get(str(phase), str(phase))


def phase_color(phase: str) -> str:
    return {
        "READY": SUCCESS,
        "TRANSITION": WARN,
        "STALE": ERROR,
        "CLOSING": ERROR,
    }.get(str(phase), TEXT)


def apply_theme(root: tk.Misc) -> None:
    """套用 Windows 原生控件外观：不换主题、不加彩色按钮。"""
    style = ttk.Style(root)
    try:
        style.theme_use("vista")
    except tk.TclError:
        pass
    # 只做最小定制：弱化标签 + 统一控件高度风格
    style.configure("Muted.TLabel", foreground=MUTED, font=(FONT_FAMILY, 9))
    style.configure("Status.TLabel", font=(FONT_FAMILY, 9))
    style.configure("Card.TLabelframe.Label", font=(FONT_FAMILY, 10, "bold"))
    style.configure("TNotebook.Tab", padding=(18, 0))
    style.configure("Uniform.TButton", padding=(8, 4))
    style.configure("Uniform.TEntry", padding=(4, 4))
    style.configure("Uniform.TCombobox", padding=(4, 4))
    # 高度收紧的滑块：避免 vista 主题下 Scale 占过高垂直空间挤掉下方文本。
    style.configure("Slim.Horizontal.TScale", padding=(0, 0))
