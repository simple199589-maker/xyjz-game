# -*- coding: utf-8 -*-
"""跨面板寻路占用锁。

自动任务/NPC 导航期间写一个带过期的锁文件；正式面板的「范围挂机」在锁
有效期内不再执行“走回挂机点”，避免两个进程互相把角色拉来拉去。

只写项目 ``runtime`` 目录，不写系统目录。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[1]
LOCK_PATH = local_root(ROOT) / "runtime" / "task_navigation.lock"


def acquire(owner: str, ttl: float = 30.0, *, game_pid: int | None = None) -> None:
    """占用寻路锁，``ttl`` 秒后自动过期（防止异常退出后长期挡住宿主）。"""
    try:
        LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        LOCK_PATH.write_text(
            json.dumps(
                {"owner": str(owner), "pid": os.getpid(), "game_pid": int(game_pid) if game_pid else None, "expires_at": time.time() + float(ttl)},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass


def refresh(owner: str, ttl: float = 30.0, *, game_pid: int | None = None) -> None:
    acquire(owner, ttl, game_pid=game_pid)


def release(owner: str | None = None, *, game_pid: int | None = None) -> None:
    try:
        data = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if owner is not None and str(data.get("owner") or "") != str(owner):
        return
    if game_pid and int(data.get("game_pid") or 0) != int(game_pid):
        return
    try:
        LOCK_PATH.unlink()
    except OSError:
        pass


def active() -> dict | None:
    """返回有效锁信息；过期或不存在时返回 ``None``。"""
    try:
        data = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if float(data.get("expires_at") or 0) < time.time():
        return None
    return data
