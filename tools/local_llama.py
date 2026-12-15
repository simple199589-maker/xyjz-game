# -*- coding: utf-8 -*-
"""项目内 llama.cpp 运行时的启动、停止与健康检查。

运行时：runtime/tools/llama/llama-server.exe
模型：  runtime/models/<模型目录>/<gguf>，由 tools/llm_decision.py 的注册表指定。
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[1]
TOOL_DIR = local_root(ROOT) / "runtime" / "tools" / "llama"
MODEL_PATH = (local_root(ROOT) / "runtime" / "models" / "Qwen2.5-0.5B-Instruct"
              / "qwen2.5-0.5b-instruct-q4_0.gguf")
PORT = 11435
BASE_URL = f"http://127.0.0.1:{PORT}"
_PROCESS = None


def server_installed() -> bool:
    return server_path() is not None


def server_path() -> Path | None:
    direct = TOOL_DIR / "llama-server.exe"
    if direct.is_file():
        return direct
    return next(TOOL_DIR.rglob("llama-server.exe"), None)


def model_downloaded() -> bool:
    return MODEL_PATH.is_file()


def ready(timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(f"{BASE_URL}/health", timeout=timeout):
            return True
    except Exception:  # noqa: BLE001
        return False


def server_model_path(timeout: float = 1.5) -> str | None:
    """读取当前服务加载的模型路径；服务不可用时返回 None。"""
    try:
        with urllib.request.urlopen(f"{BASE_URL}/props", timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    path = str(data.get("model_path") or "").strip()
    return path or None


def _same_file(left: Path, right: Path) -> bool:
    try:
        return os.path.normcase(left.resolve()) == os.path.normcase(right.resolve())
    except OSError:
        return False


def _listening_pid(port: int = PORT) -> int | None:
    try:
        import psutil
    except ImportError:
        return None
    try:
        for conn in psutil.net_connections(kind="inet"):
            if (conn.laddr and conn.laddr.port == port
                    and conn.status == psutil.CONN_LISTEN and conn.pid):
                return conn.pid
    except Exception:  # noqa: BLE001
        return None
    return None


def stop_server(timeout: float = 8.0) -> bool:
    """停止本机 llama-server（含上一个助手进程遗留的实例）。"""
    global _PROCESS
    proc, _PROCESS = _PROCESS, None
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except Exception:  # noqa: BLE001
            proc.kill()
    pid = _listening_pid(PORT)
    if pid:
        try:
            import psutil
            process = psutil.Process(pid)
            if "llama" not in process.name().lower():
                return not ready()
            process.terminate()
            process.wait(timeout=timeout)
        except Exception:  # noqa: BLE001
            pass
    for _ in range(40):
        if not ready(timeout=0.2):
            return True
        time.sleep(0.2)
    return not ready(timeout=0.2)


def ensure_server(model_path: Path | str | None = None, *, ctx: int = 2048,
                  threads: int = 4) -> bool:
    """复用已运行的同模型服务；模型不同则先停旧服务再启动。"""
    global _PROCESS
    target = Path(model_path or MODEL_PATH)
    if ready():
        current = server_model_path()
        if current and _same_file(Path(current), target):
            return True
        if not stop_server():
            raise RuntimeError("旧的 llama-server 无法停止，请手动结束进程后重试")
    exe = server_path()
    if exe is None:
        raise RuntimeError(
            "未找到 runtime/tools/llama/llama-server.exe；"
            "请下载 llama.cpp 的 win-avx2-x64 zip 并用 install_llama.py 安装")
    if not target.is_file():
        raise RuntimeError(f"决策模型尚未下载：{target.name}")
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    _PROCESS = subprocess.Popen(
        [str(exe), "-m", str(target), "--host", "127.0.0.1",
         "--port", str(PORT), "-c", str(ctx), "-t", str(threads), "--jinja"],
        cwd=str(exe.parent),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creation,
    )
    for _ in range(240):
        time.sleep(0.5)
        if ready():
            current = server_model_path()
            if current is None or _same_file(Path(current), target):
                return True
    raise RuntimeError("llama-server 启动超时")
