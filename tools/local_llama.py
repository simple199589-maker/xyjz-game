# -*- coding: utf-8 -*-
"""项目内 llama.cpp 运行时的启动、停止与健康检查。

运行时：runtime/tools/llama/llama-server.exe
模型：  runtime/models/<模型目录>/<gguf>，由 tools/llm_decision.py 的注册表指定。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
import zipfile
from collections.abc import Callable
from pathlib import Path

from common.paths import LLAMA_DIR, MODEL_DIR

TOOL_DIR = LLAMA_DIR
MODEL_PATH = (MODEL_DIR / "Qwen2.5-0.5B-Instruct"
              / "qwen2.5-0.5b-instruct-q4_0.gguf")
PORT = 11435
BASE_URL = f"http://127.0.0.1:{PORT}"
_PROCESS = None
_RUNTIME_BUILD = "b13145"
# Official ggml-org/llama.cpp Windows CPU x64 release asset for this build.
_RUNTIME_ASSET = "https://api.github.com/repos/ggml-org/llama.cpp/releases/assets/860397386?download=1"
_RUNTIME_SIZE = 25_674_735
_RUNTIME_SHA256 = "133c17df7c92dca90e69a66f986448286f0fe83f79df602e4fef8f91f4bbb5e8"
DownloadProgress = Callable[[int, int | None], None]


def server_installed() -> bool:
    return server_path() is not None


def server_path() -> Path | None:
    direct = TOOL_DIR / "llama-server.exe"
    if direct.is_file():
        return direct
    return next(TOOL_DIR.rglob("llama-server.exe"), None)


def download_runtime(*, on_progress: DownloadProgress | None = None) -> Path:
    """Install the verified CPU server and its DLLs beside the program."""
    installed = server_path()
    if installed is not None:
        return installed
    TOOL_DIR.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".llama-download-", dir=TOOL_DIR.parent) as temporary:
        work = Path(temporary)
        archive = work / "llama.zip"
        request = urllib.request.Request(_RUNTIME_ASSET, headers={
            "Accept": "application/octet-stream", "User-Agent": "XYJZHelper",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        digest = hashlib.sha256()
        received = 0
        if on_progress:
            on_progress(0, _RUNTIME_SIZE)
        with urllib.request.urlopen(request, timeout=25) as response, archive.open("wb") as output:
            while chunk := response.read(256 * 1024):
                received += len(chunk)
                if received > _RUNTIME_SIZE:
                    raise ValueError("llama.cpp 下载超过官方安装包大小")
                digest.update(chunk)
                output.write(chunk)
                if on_progress:
                    on_progress(received, _RUNTIME_SIZE)
        if received != _RUNTIME_SIZE or digest.hexdigest() != _RUNTIME_SHA256:
            raise ValueError("llama.cpp 下载不完整或校验失败")
        staged = work / "server"
        staged.mkdir()
        with zipfile.ZipFile(archive) as package:
            # The pinned archive is flat. Write only the server, DLLs and license.
            for name in package.namelist():
                if Path(name).name != name or ':' in name:
                    continue
                if name == "llama-server.exe" or name.endswith(".dll") or name.startswith("LICENSE"):
                    with package.open(name) as source, (staged / name).open("xb") as output:
                        shutil.copyfileobj(source, output)
        if not all((staged / name).is_file() for name in
                   ("llama-server.exe", "llama-server-impl.dll", "llama.dll", "ggml.dll", "libomp.dll")):
            raise ValueError("llama.cpp 安装包缺少运行文件")
        TOOL_DIR.mkdir(exist_ok=True)
        destination = TOOL_DIR / _RUNTIME_BUILD
        try:
            staged.rename(destination)
        except OSError:
            installed = server_path()
            if installed is not None:
                return installed
            raise
        return destination / "llama-server.exe"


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
            f"未找到 {TOOL_DIR / 'llama-server.exe'}；"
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
