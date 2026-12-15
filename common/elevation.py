# -*- coding: utf-8 -*-
"""Windows 启动提权辅助。"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from pathlib import Path
from typing import Sequence


def is_elevated() -> bool:
    """Return whether the current Windows token has administrator rights."""
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def relaunch_elevated(*, script: Path, args: Sequence[str] | None = None) -> bool:
    """Start the current entry point with UAC and return whether it was already elevated.

    The caller must exit normally when this returns ``False``: the elevated
    child owns the GUI lifetime. ``script`` is used only for source runs;
    frozen builds restart their executable directly.
    """
    if is_elevated():
        return True
    if os.name != "nt":
        raise OSError("此程序需要 Windows 管理员权限")

    child_args = list(sys.argv[1:] if args is None else args)
    if bool(getattr(sys, "frozen", False)):
        executable = sys.executable
        parameters = subprocess.list2cmdline(child_args)
    else:
        executable = sys.executable
        parameters = subprocess.list2cmdline([str(script.resolve()), *child_args])
    result = ctypes.windll.shell32.ShellExecuteW(None, "runas", executable, parameters, None, 1)
    if int(result) <= 32:
        raise OSError(f"请求管理员权限失败，ShellExecuteW={result}")
    return False
