"""聊天监听子进程入口：源码用 Python，生产包用自身 EXE。"""
from __future__ import annotations

import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from app.core.build_profile import verbose_diagnostics
from app.core.log_retention import MIB, DiagnosticTextSink
from common.paths import PROJECT_ROOT, local_root

# 保留 chat_listen 字样，兼容现有共享监听锁的进程身份检查。
CHAT_LISTEN_ARG = "--XYJZ-chat_listen"
CHAT_LOG_RELATIVE = Path("runtime") / "reports" / "chat_listen.log"


def listener_command(root: Path = PROJECT_ROOT, *, parent_pid: int | None = None) -> list[str]:
    if bool(getattr(sys, "frozen", False)):
        command = [sys.executable, CHAT_LISTEN_ARG]
    else:
        command = [sys.executable, "-u", str(root / "main.py"), CHAT_LISTEN_ARG]
    command.extend(("--parent-pid", str(os.getpid() if parent_pid is None else parent_pid)))
    if verbose_diagnostics():
        command.append("--save")
    return command


def listener_log_path(root: Path | None = None) -> Path:
    return local_root(root or PROJECT_ROOT) / CHAT_LOG_RELATIVE


def run_listener(argv: list[str]) -> int:
    """无控制台 EXE 的标准流为 None，显式落盘后再导入、运行监听。"""
    verbose = verbose_diagnostics()
    sink = DiagnosticTextSink(listener_log_path(), 8 * MIB if verbose else 256 * 1024,
                              backups=2 if verbose else 1)
    with open(os.devnull, 'w', encoding='utf-8', errors='replace') as discard:
        with redirect_stdout(sink if verbose else discard), redirect_stderr(sink):
            from tools.chat_listen import main

            return main(argv)
