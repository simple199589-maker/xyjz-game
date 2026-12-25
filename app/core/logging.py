# -*- coding: utf-8 -*-
"""磁盘日志：正式版只落盘警告和错误，开发版可保留完整诊断。"""
from __future__ import annotations

import traceback
from datetime import datetime
from logging import ERROR, INFO, WARNING, getLevelName
from pathlib import Path

from app.core.build_profile import verbose_diagnostics
from app.core.log_retention import MIB, append_bounded

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[2]
LOG_DIR = local_root(ROOT) / "logs"


def _daily_log(kind: str, tag: str, message: str, *, level: int) -> None:
    verbose = verbose_diagnostics()
    if not verbose and level < WARNING:
        return
    now = datetime.now()
    path = LOG_DIR / f"XYJZ_helper_{kind}_{now:%Y%m%d}.log"
    severity = f" [{getLevelName(level)}]" if level >= WARNING else ""
    line = f"[{now.isoformat(timespec='seconds')}]{severity} [{tag}] {message}\n"
    if not verbose:
        line = line[:4000].rstrip('\n') + '\n'
    append_bounded(path, line.encode("utf-8", errors="replace"), max_bytes=(8 if verbose else 1) * MIB)


def disk_log(tag: str, message: str, *, level: int = INFO) -> None:
    """普通诊断默认是 INFO；异常调用方显式指定 WARNING 或 ERROR。"""
    _daily_log("error", tag, message, level=level)


def disk_log_exception(tag: str, exc: BaseException) -> None:
    """Append the exception type/message and its traceback to the disk log."""
    detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()
    disk_log(tag, detail, level=ERROR)


def disk_operation_log(tag: str, message: str) -> None:
    """开发版的面板操作流水；正式版不写 operation 文件。"""
    _daily_log("operation", tag, message, level=INFO)
