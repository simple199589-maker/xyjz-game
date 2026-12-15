# -*- coding: utf-8 -*-
"""给 ClawBot 推送用的游戏窗口截图：抓窗口 → 压缩 → 返回本地文件路径。

复用副本/战斗采集那套 PrintWindow(PW_RENDERFULLCONTENT) 抓图，避免截到桌面；
压缩成 JPEG 后再上传微信 CDN，控制推送体积。
"""
from __future__ import annotations

import time
from pathlib import Path

from app.core.build_profile import verbose_diagnostics

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[1]
SHOT_DIR = local_root(ROOT) / "runtime" / "reports" / "clawbot_shots"


def capture_shot(pid: int, *, tag: str = "watch", max_width: int = 1280,
                 quality: int = 82) -> Path | None:
    """抓一张游戏窗口截图并压成 JPEG；任何失败都返回 None，不抛异常。"""
    if not pid or not verbose_diagnostics():
        return None
    try:
        from app.core.dungeon_capture import _capture_window
    except Exception:  # noqa: BLE001 — 截图不可用不影响通知
        return None
    try:
        SHOT_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    raw_path = SHOT_DIR / f"{int(pid)}_{time.strftime('%Y%m%d_%H%M%S')}_{tag}.png"
    if not _capture_window(int(pid), raw_path):
        return None
    jpg_path = raw_path.with_suffix(".jpg")
    try:
        from PIL import Image
        with Image.open(raw_path) as image:
            shot = image.convert("RGB")
        if shot.width > max_width:
            height = max(1, round(shot.height * max_width / shot.width))
            shot = shot.resize((max_width, height), Image.LANCZOS)
        shot.save(jpg_path, format="JPEG", quality=quality, optimize=True)
    except Exception:  # noqa: BLE001 — 压缩失败就退化成原 PNG
        _unlink(jpg_path)
    if jpg_path.is_file():
        _unlink(raw_path)
        _cleanup()
        return jpg_path
    if raw_path.is_file():
        return raw_path
    return None


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _cleanup(keep: int = 20) -> None:
    """只留最近若干张，避免截图目录长期堆积。"""
    try:
        files = sorted(SHOT_DIR.glob("*.jpg"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    for old in files[keep:]:
        _unlink(old)
