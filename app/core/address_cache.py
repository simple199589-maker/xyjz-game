# -*- coding: utf-8 -*-
"""地址缓存：把全进程扫描定位到的运行时地址持久化到磁盘。

定位成本（全进程扫描）：
- GameScene 实例 ~4.6s
- MapSceneDataComponent 类/实例 ~2.6s + 2.5s
- CameraSmoothFollow 实例 ~2.8s

缓存以 (pid, game_assembly_base) 为键。游戏进程重启后 PID 变化，缓存自然失效，
回退到全进程扫描。缓存文件放 runtime/captures/xyjz_address_cache.json。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[2]
CACHE_PATH = local_root(ROOT) / "runtime" / "captures" / "xyjz_address_cache.json"
_LOCK = threading.Lock()


def _load() -> dict[str, Any]:
    try:
        if CACHE_PATH.is_file():
            data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError):
        pass
    return {}


def _save(data: dict[str, Any]) -> None:
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(CACHE_PATH)
    except OSError:
        pass


def _key(pid: int, game_assembly_base: int) -> str:
    return f"{int(pid)}:0x{int(game_assembly_base):X}"


def load_addresses(pid: int, game_assembly_base: int) -> dict[str, Any] | None:
    """返回该 (pid, base) 的缓存地址字典；不存在返回 None。"""
    if not pid or not game_assembly_base:
        return None
    with _LOCK:
        data = _load()
    entry = data.get(_key(pid, game_assembly_base))
    return dict(entry) if isinstance(entry, dict) else None


def store_addresses(pid: int, game_assembly_base: int, addresses: dict[str, Any]) -> None:
    """写入缓存（带时间戳）；失败静默。"""
    if not pid or not game_assembly_base:
        return
    entry = dict(addresses)
    entry["saved_at"] = time.time()
    with _LOCK:
        data = _load()
        data[_key(pid, game_assembly_base)] = entry
        _save(data)


def clear_addresses(pid: int, game_assembly_base: int) -> None:
    """游戏退出/会话失效时删除该条目。"""
    if not pid or not game_assembly_base:
        return
    with _LOCK:
        data = _load()
        if _key(pid, game_assembly_base) in data:
            data.pop(_key(pid, game_assembly_base), None)
            _save(data)
