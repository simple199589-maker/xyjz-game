# -*- coding: utf-8 -*-
"""Bridge 版本兼容层。

游戏进程内注入的 bridge DLL 可能落后于工作区源码（例如工作区已升级到
v137，但游戏内还挂着 v136）。ensure_bridge_compat() 先按当前构建连接，
失败时检测游戏内已加载的旧版 DLL，自动降级到对应命名空间复用。

用法：
    from tools._bridge_compat import ensure_bridge_compat
    bridge, info = ensure_bridge_compat(pid)
"""
from __future__ import annotations

import sys
from typing import Callable

if sys.stdout is not None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, ".")

import memory.xyjz_bridge as _bridge


def _probe_loaded_version(pid: int) -> int:
    """从游戏进程已加载模块名里找出旧版 bridge DLL 的 build id。"""
    try:
        loaded = _bridge.loaded_bridge_modules(int(pid))
    except Exception:
        return 0
    for path in loaded:
        for token in str(path).split("\\"):
            if token.startswith("xyjz_bridge_2026"):
                try:
                    return int(token[len("xyjz_bridge_"):-len(".dll")])
                except ValueError:
                    continue
    return 0


def ensure_bridge_compat(
    pid: int,
    *,
    log: Callable[[str], None] | None = None,
    wait: float = 8.0,
):
    """连接游戏进程内的 bridge；当前构建不可用时自动降级到已注入的旧版。"""
    try:
        return _bridge.ensure_bridge(int(pid), log=log, wait=wait)
    except Exception as first_error:
        legacy = _probe_loaded_version(pid)
        if not legacy or legacy == _bridge.BUILD_ID:
            raise first_error
        (log or print)(f"当前构建 {_bridge.BUILD_ID} 连接失败，降级复用游戏内 v{legacy}")
        # 仅连接已加载版本；绝不再次注入，也不修改其他连接的全局配置。
        protocol = 8 if legacy <= 2026080136 else _bridge.PROTOCOL_VERSION
        bridge = _bridge.XyjzBridge(int(pid), log=log, build_id=legacy,
                                    protocol_version=protocol)
        try:
            bridge.open()
            return bridge, bridge.ping()
        except Exception as exc:
            bridge.close()
            raise RuntimeError(f"降级连接 v{legacy} 也失败: {exc}") from first_error
