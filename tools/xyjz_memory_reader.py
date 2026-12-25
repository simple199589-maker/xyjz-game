# -*- coding: utf-8 -*-
"""侠义九州 S5 只读内存研究工具。

该模块仅封装进程发现、字符串扫描和已验证 binding 的读取。未知字段一律
不写入目标进程，任务/NPC 对象由原生 bridge 在目标线程内单独枚举。
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.paths import REPORT_DIR, ensure_runtime_dirs, local_root
from memory.proc_inspect import (
    DEFAULT_MAX_SCAN_BYTES,
    DEFAULT_SCAN_TIMEOUT_SECONDS,
    find_processes,
    scan_process_strings,
)


DEFAULT_PATTERNS = [
    "飞行", "坐标", "加速", "速度", "MaxSpeed", "Position", "Velocity",
    "Acceleration", "Transform", "Player", "Flight", "Move", "Controller",
    "视野", "镜头", "Camera", "CameraHeight", "Height", "FieldOfView", "FOV", "ViewDistance",
]
TASK_PATTERNS = ["主线", "支线", "帮会", "任务", "Quest", "Task"]
ENTITY_PATTERNS = ["NPC", "Npc", "Monster", "怪物", "敌人", "Enemy"]
_BINDINGS_PATH = local_root(ROOT) / "config" / "flight_bindings.json"


@dataclass(frozen=True)
class FlightSnapshot:
    position: tuple[float, float, float] | None
    velocity: tuple[float, float, float] | None
    acceleration: tuple[float, float, float] | None
    source: str
    verified: bool
    note: str = ""


def find_game_process() -> int | None:
    """返回第一个已发现的九州客户端 PID。"""
    processes = find_processes()
    return processes[0].pid if processes else None


def list_game_instances() -> list[dict[str, Any]]:
    """枚举全部九州客户端进程，供多开时选择注入目标。

    返回字段：``pid``/``name``/``exe``/``directory``/``create_time``/``rss``。
    按启动时间升序，方便区分同一台机器上的多个客户端实例。
    """
    import psutil

    output: list[dict[str, Any]] = []
    for proc in find_processes():
        try:
            exe = proc.exe()
            output.append(
                {
                    "pid": proc.pid,
                    "name": proc.name(),
                    "exe": exe,
                    "directory": os.path.basename(os.path.dirname(exe)) if exe else "",
                    "create_time": proc.create_time(),
                    "rss": proc.memory_info().rss,
                }
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.Error):
            continue
    output.sort(key=lambda item: item["create_time"])
    return output


def read_vector3(pm: Any, base: int) -> tuple[float, float, float]:
    """读取经验证地址指向的 ``Vector3``。"""
    import struct

    values = struct.unpack("<3f", bytes(pm.read_bytes(int(base), 12)))
    if not all(math.isfinite(value) for value in values):
        raise ValueError(f"non-finite Vector3 at 0x{int(base):X}")
    return values


def get_memory_maps(pm: Any) -> list[Any]:
    process = getattr(pm, "process", None)
    if process is None:
        import psutil

        process = psutil.Process(int(getattr(pm, "process_id")))
    return list(process.memory_maps(grouped=False))


def scan_strings_in_memory(
    pm: Any,
    patterns: Iterable[str],
    max_results: int = 50,
    *,
    max_per_pattern: int | None = None,
    module_name: str | None = None,
    max_scan_bytes: int | None = DEFAULT_MAX_SCAN_BYTES,
    timeout_seconds: float | None = DEFAULT_SCAN_TIMEOUT_SECONDS,
    diagnostics: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """扫描目标进程中给定字符串，返回 JSON 友好的命中信息。"""
    hits = scan_process_strings(
        pm,
        patterns,
        max_hits=max_results,
        max_hits_per_needle=max_per_pattern,
        module_name=module_name,
        max_scan_bytes=max_scan_bytes,
        timeout_seconds=timeout_seconds,
        diagnostics=diagnostics,
    )
    return [
        {
            "addr": hit.address,
            "address": hit.address,
            "keyword": hit.needle,
            "encoding": hit.encoding,
            "snippet": hit.context,
        }
        for hit in hits
    ]


def scanner_self_test() -> str:
    """不访问游戏进程的扫描器自检。"""
    class Region:
        addr = "1000-1020"

    class Process:
        def memory_maps(self, grouped: bool = False) -> list[Any]:
            return [Region()]

    class FakePymem:
        process = Process()

        def read_bytes(self, address: int, size: int) -> bytes:
            data = b"xx__xyjz_scanner_self_test__yy"
            return data[address - 0x1000:address - 0x1000 + size]

    result = scan_process_strings(FakePymem(), ["__xyjz_scanner_self_test__"], max_hits=1)
    if len(result) != 1 or result[0].address != 0x1002:
        raise RuntimeError(f"scanner self-test failed: {result!r}")
    return "扫描器离线自检通过（未访问游戏进程）。"


def _load_bindings(pm: Any | None = None) -> dict[str, Any]:
    path = Path(os.environ.get("XYJZ_FLIGHT_BINDINGS", str(_BINDINGS_PATH)))
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"无法读取绑定文件 {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("verified") is not True:
        return {}
    # Heap addresses are process-specific.  A binding produced for a previous
    # client must never be reused after restart, even when verified is true.
    if pm is not None and data.get("pid") is not None:
        try:
            current_pid_value = getattr(pm, "process_id", None)
            if current_pid_value is None:
                current_pid_value = getattr(pm, "pid", None)
            if current_pid_value is None:
                return {}
            current_pid = int(current_pid_value)
            if int(data["pid"]) != current_pid:
                return {}
        except (TypeError, ValueError, AttributeError):
            return {}
    return data


def _binding_address(bindings: dict[str, Any], name: str) -> int | None:
    value = bindings.get(name)
    if isinstance(value, str):
        try:
            value = int(value, 0)
        except ValueError:
            return None
    return value if isinstance(value, int) and value > 0 else None


def read_player_stats(pm: Any) -> tuple[tuple[float, float, float] | None, tuple[float, float, float] | None, tuple[float, float, float] | None]:
    """仅读取 binding 文件中经过验证的位置、速度、加速度字段。"""
    bindings = _load_bindings(pm)
    if not bindings:
        return None, None, None
    values: list[tuple[float, float, float] | None] = []
    for name in ("position", "velocity", "acceleration"):
        address = _binding_address(bindings, name)
        try:
            values.append(read_vector3(pm, address) if address is not None else None)
        except Exception:
            values.append(None)
    return values[0], values[1], values[2]


def read_camera_height(pm: Any) -> float | None:
    import struct

    address = _binding_address(_load_bindings(pm), "camera_height")
    if address is None:
        return None
    value = struct.unpack("<f", bytes(pm.read_bytes(address, 4)))[0]
    return value if math.isfinite(value) else None


def write_report(payload: dict[str, Any], prefix: str = "memory") -> Path:
    ensure_runtime_dirs()
    path = REPORT_DIR / f"{prefix}_{time.strftime('%Y%m%d_%H%M%S')}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def test_boundary(position: tuple[float, float, float] | None, velocity: tuple[float, float, float] | None, acceleration: tuple[float, float, float] | None, *, max_speed: float = 100.0, max_accel: float = 50.0) -> dict[str, Any]:
    if position is None or velocity is None or acceleration is None:
        return {"verified": False, "status": "missing_binding", "note": "缺少完整坐标/速度/加速度绑定"}
    speed = math.sqrt(sum(value * value for value in velocity))
    accel = math.sqrt(sum(value * value for value in acceleration))
    return {
        "verified": True,
        "status": "ok" if speed <= max_speed and accel <= max_accel else "out_of_bounds",
        "speed": speed,
        "acceleration": accel,
        "max_speed": max_speed,
        "max_accel": max_accel,
    }
