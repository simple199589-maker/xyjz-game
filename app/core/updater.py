"""Verify stable GitHub releases; only launch an authenticated installer."""
from __future__ import annotations

import base64
from collections.abc import Callable
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from common.paths import PROJECT_ROOT, local_root, program_root

MANIFEST = "xyjz-update.json"
PLATFORM = "windows-x64"
MAX_INSTALLER = 256 * 1024 * 1024
MAX_MANIFEST = 16 * 1024
_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
_GITHUB_HOSTS = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}


def version_tuple(value: str) -> tuple[int, ...]:
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise ValueError("版本必须为 x.y.z")
    result = tuple(map(int, value.split(".")))
    if any(part > 65535 for part in result):
        raise ValueError("版本号超出 Windows 文件版本范围")
    return result


def installer_name(version: str) -> str:
    version_tuple(version)
    return f"XYJZHelper-{version}-win-x64-setup.exe"


def canonical_json(data: dict) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def public_key(value: str) -> Ed25519PublicKey:
    return Ed25519PublicKey.from_public_bytes(base64.b64decode(value, validate=True))


@dataclass(frozen=True)
class Build:
    version: str
    repository: str
    public_key_b64: str

    def __post_init__(self) -> None:
        version_tuple(self.version)
        if not isinstance(self.repository, str) or not _REPO.fullmatch(self.repository):
            raise ValueError("GitHub 仓库必须为 owner/repo")
        if self.public_key_b64:
            public_key(self.public_key_b64)


def installed_build() -> Build | None:
    if not getattr(sys, "frozen", False):
        return None
    config = json.loads((PROJECT_ROOT / "release.json").read_bytes())
    return Build(config["version"], config["repository"], config["public_key"])


@dataclass(frozen=True)
class Update:
    version: str
    url: str
    sha256: str
    size: int


def verified_update(build: Build, content: bytes) -> Update | None:
    if len(content) > MAX_MANIFEST:
        raise ValueError("更新清单过大")
    envelope = json.loads(content)
    payload = envelope["payload"]
    signature = base64.b64decode(envelope["signature"], validate=True)
    public_key(build.public_key_b64).verify(signature, canonical_json(payload))
    if (set(payload) != {"schema", "platform", "repository", "version", "asset", "size", "sha256"}
            or payload["schema"] != 1 or payload["platform"] != PLATFORM
            or payload["repository"] != build.repository):
        raise ValueError("更新清单不适用于这个安装包")
    version = payload["version"]
    asset = installer_name(version)
    size = payload["size"]
    digest = payload["sha256"]
    if (payload["asset"] != asset or type(size) is not int or not 1 <= size <= MAX_INSTALLER
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("更新安装包信息无效")
    if version_tuple(version) <= version_tuple(build.version):
        return None
    url = f"https://github.com/{build.repository}/releases/download/v{version}/{asset}"
    return Update(version, url, digest, size)


def _validate_url(url: str) -> None:
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname not in _GITHUB_HOSTS
            or parsed.port not in {None, 443} or parsed.username is not None):
        raise ValueError("更新下载地址不在 GitHub 的允许范围内")


class _GitHubRedirects(HTTPRedirectHandler):
    max_redirections = 4

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str):
    _validate_url(url)
    return build_opener(_GitHubRedirects).open(url, timeout=12)


def check(build: Build) -> Update | None:
    if not build.public_key_b64:
        raise ValueError("当前构建没有配置已签名的更新渠道")
    url = f"https://github.com/{build.repository}/releases/latest/download/{MANIFEST}"
    try:
        with _open(url) as response:
            deadline = time.monotonic() + 25
            data = bytearray()
            while len(data) <= MAX_MANIFEST:
                chunk = response.read1(MAX_MANIFEST + 1 - len(data))
                if not chunk:
                    break
                data.extend(chunk)
                if time.monotonic() > deadline:
                    raise TimeoutError("读取更新清单超时")
    except HTTPError as exc:
        if exc.code == 404:
            raise ValueError("当前没有可下载的正式更新清单") from exc
        raise
    return verified_update(build, bytes(data))


def _check_file(file, update: Update) -> None:
    if os.fstat(file.fileno()).st_size != update.size or hashlib.file_digest(file, "sha256").hexdigest() != update.sha256:
        raise ValueError("安装包大小或 SHA-256 校验失败")


def download(update: Update, on_progress: Callable[[int, int], None] | None = None) -> Path:
    folder = local_root() / "updates"
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder, prefix="installer-", suffix=".exe", delete=False) as target:
        path = Path(target.name)
    try:
        if on_progress is not None:
            on_progress(0, update.size)
        with _open(update.url) as response, path.open("r+b") as file:
            deadline = time.monotonic() + 300
            received = 0
            while chunk := response.read1(256 * 1024):
                received += len(chunk)
                if received > update.size:
                    raise ValueError("下载大小超过签名清单中的记录")
                if time.monotonic() > deadline:
                    raise TimeoutError("下载更新超时")
                file.write(chunk)
                if on_progress is not None:
                    on_progress(received, update.size)
            file.seek(0)
            _check_file(file, update)
        return path
    except Exception:
        path.unlink(missing_ok=True)
        raise


def launch(path: Path, update: Update) -> None:
    """Keep a Windows handle that denies write/delete from verification through launch."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    open_file.restype = wintypes.HANDLE
    handle = open_file(str(path), 0x80000000, 1, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        kernel.CloseHandle(wintypes.HANDLE(handle))
        raise
    with os.fdopen(fd, "rb") as file:
        _check_file(file, update)
        subprocess.Popen(
            [str(path), "/SP-", "/SILENT", "/NORESTART", "/XYJZAUTOUPDATE=1", f"/DIR={program_root()}"],
            executable=str(path), close_fds=True,
        )
