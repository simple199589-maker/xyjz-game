# -*- coding: utf-8 -*-
"""磁盘日志：只记录启动、注入、状态机异常和退出重置失败。

正常瞬移和滑块操作不刷盘；面板内保留最近 5 条结果。
"""
from __future__ import annotations

import traceback
from datetime import datetime
from pathlib import Path

from app.core.build_profile import verbose_diagnostics
from app.core.log_retention import MIB, append_bounded

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[2]
LOG_DIR = local_root(ROOT) / "logs"


def _daily_log(kind: str, tag: str, message: str) -> None:
    now = datetime.now()
    path = LOG_DIR / f"XYJZ_helper_{kind}_{now:%Y%m%d}.log"
    line = f"[{now.isoformat(timespec='seconds')}] [{tag}] {message}\n"
    verbose = verbose_diagnostics()
    if not verbose:
        line = line[:4000].rstrip('\n') + '\n'
    append_bounded(path, line.encode("utf-8", errors="replace"), max_bytes=(8 if verbose else 1) * MIB)


def disk_log(tag: str, message: str) -> None:
    """Append one line to today's disk log (UTF-8, replace errors)."""
    _daily_log("error", tag, message)


def disk_log_exception(tag: str, exc: BaseException) -> None:
    """Append the exception type/message and its traceback to the disk log."""
    detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()
    disk_log(tag, detail)


def disk_operation_log(tag: str, message: str) -> None:
    """把面板每次操作结果持续写入 operation 日志，便于事后排查报错。

    与 error 日志分开：error 只记启动/注入/异常，operation 记录全部面板操作。
    """
    _daily_log("operation", tag, message)


def disk_sweep_diagnostic(record: dict, *, max_bytes: int = 2 * 1024 * 1024) -> None:
    """Write bounded JSON lines separately from the panel and error logs."""
    if not verbose_diagnostics():
        return
    import json

    path = LOG_DIR / "XYJZ_helper_sweep_diagnostic_dev.jsonl"
    line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
        "utf-8", errors="replace"
    )
    append_bounded(path, line, max_bytes=max_bytes)
