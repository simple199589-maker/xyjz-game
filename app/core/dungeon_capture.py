"""副本技能现场采集：保存技能前后截图和几何快照，便于复盘落点。"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.build_profile import verbose_diagnostics
from app.core.log_retention import schedule_maintenance

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[2]
CAPTURE_ROOT = local_root(ROOT) / "runtime" / "reports" / "dungeon_capture"


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        # Zone geometry is intentionally stored under private keys (for example
        # ``_center``); dropping those fields made the captures unusable.
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _capture_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    """取整个窗口的物理像素矩形。

    DPI 未感知的进程里 GetWindowRect 返回的是虚拟化尺寸（例如 125% 缩放下只有
    真实像素的 4/5），按它建位图会把游戏画面右侧和底部裁掉。DWM 扩展边框始终
    是物理像素，优先用它；取不到再退回 GetWindowRect。
    """
    from app.core.winutil import window_rect

    rect = wintypes.RECT()
    try:
        result = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), 9,  # DWMWA_EXTENDED_FRAME_BOUNDS
            ctypes.byref(rect), ctypes.sizeof(rect))
        if result == 0 and rect.right > rect.left and rect.bottom > rect.top:
            return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except (AttributeError, OSError):
        pass
    return window_rect(hwnd)


def _capture_window(pid: int, path: Path) -> str | None:
    """后台抓取游戏窗口；不要用屏幕 bbox，避免截到前台 Codex 桌面。"""
    if not verbose_diagnostics() or not sys.platform.startswith("win"):
        return None
    try:
        from PIL import Image
        from app.core.winutil import find_window_for_pid

        hwnd = find_window_for_pid(int(pid))
        rect = _capture_rect(hwnd)
        if not rect:
            return None
        left, top, right, bottom = rect
        width, height = int(right - left), int(bottom - top)
        if width <= 0 or height <= 0:
            return None

        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        hdc = user32.GetWindowDC(wintypes.HWND(hwnd))
        if not hdc:
            return None
        memdc = gdi32.CreateCompatibleDC(hdc)
        bitmap = gdi32.CreateCompatibleBitmap(hdc, width, height)
        if not memdc or not bitmap:
            if memdc:
                gdi32.DeleteDC(memdc)
            user32.ReleaseDC(wintypes.HWND(hwnd), hdc)
            return None
        previous = gdi32.SelectObject(memdc, bitmap)
        try:
            # PW_RENDERFULLCONTENT renders Chromium/DirectX content while the
            # game is covered or moved behind another window.
            rendered = user32.PrintWindow(wintypes.HWND(hwnd), memdc, 2)
            if not rendered:
                return None

            class BitmapInfoHeader(ctypes.Structure):
                _fields_ = [
                    ("biSize", wintypes.DWORD),
                    ("biWidth", wintypes.LONG),
                    ("biHeight", wintypes.LONG),
                    ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD),
                    ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD),
                    ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG),
                    ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD),
                ]

            class BitmapInfo(ctypes.Structure):
                _fields_ = [("bmiHeader", BitmapInfoHeader), ("bmiColors", wintypes.DWORD * 3)]

            info = BitmapInfo()
            info.bmiHeader.biSize = ctypes.sizeof(BitmapInfoHeader)
            info.bmiHeader.biWidth = width
            # Negative height requests a top-down DIB, avoiding a vertical flip.
            info.bmiHeader.biHeight = -height
            info.bmiHeader.biPlanes = 1
            info.bmiHeader.biBitCount = 32
            info.bmiHeader.biCompression = 0  # BI_RGB
            raw = ctypes.create_string_buffer(width * height * 4)
            copied = gdi32.GetDIBits(
                memdc,
                bitmap,
                0,
                height,
                raw,
                ctypes.byref(info),
                0,
            )
            if copied != height:
                return None
            image = Image.frombuffer("RGB", (width, height), raw, "raw", "BGRX", 0, 1)
            image.save(path, format="PNG")
        finally:
            if previous:
                gdi32.SelectObject(memdc, previous)
            gdi32.DeleteObject(bitmap)
            gdi32.DeleteDC(memdc)
            user32.ReleaseDC(wintypes.HWND(hwnd), hdc)
        return str(path)
    except Exception:
        return None


class DungeonCaptureRecorder:
    """低频、异步保存每次技能的 before/after 截图。"""

    def __init__(self, host: Any) -> None:
        self.host = host
        self._lock = threading.Lock()
        self._last: dict[tuple, tuple[float, Path]] = {}
        self._serial = 0

    def record(self, zones: list[dict], player: Any, now: float) -> Path | None:
        if not verbose_diagnostics():
            return None
        ids = tuple(sorted(int(z.get("skill_id") or 0) for z in zones))
        key = tuple(sorted((int(z.get("skill_id") or 0), int(z.get("source_address") or 0),
                            float(z.get("first_seen") or 0.0)) for z in zones))
        with self._lock:
            previous = self._last.get(key)
            if previous is not None and now - previous[0] < 1.0:
                return previous[1]
            self._last = {k: entry for k, entry in self._last.items() if now - entry[0] < 1.0}
            self._serial += 1
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
            folder = CAPTURE_ROOT / (f"{stamp}_{self._serial:03d}_" + "_".join(str(i) for i in ids if i))
            self._last[key] = (now, folder)
        folder.mkdir(parents=True, exist_ok=True)
        pid = int(getattr(self.host, "pid", 0) or 0)
        payload = {
            "captured_at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "phase": "warning",
            "skill_ids": list(ids),
            "player": _jsonable(player),
            "zones": _jsonable(zones),
            "pid": pid,
            "capture_method": "PrintWindow(PW_RENDERFULLCONTENT)",
        }
        if pid:
            try:
                from app.core.winutil import find_window_for_pid
                payload["hwnd"] = int(find_window_for_pid(pid) or 0)
            except Exception:
                payload["hwnd"] = 0
        (folder / "geometry.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        schedule_maintenance()

        def shot(delay: float, name: str) -> None:
            if delay:
                time.sleep(delay)
            result = _capture_window(pid, folder / f"{name}.png") if pid else None
            self._append(folder / "screenshots.jsonl", {
                "name": name, "path": result,
                "status": "ok" if result else "window_capture_failed" if pid else "missing_pid",
            })
        frames = [(0.0, "before"), (0.35, "after_035s"), (1.0, "after_1000ms")]
        if 512134 in ids:
            # 实战大圆的特效接管约在 2 秒后，再留一帧核对命中阶段的位置。
            frames.append((2.2, "after_2200ms"))
        # 范亮极的三招读条长度不同，择预计命中前一帧核对红区和真身。
        hit_delays = [float(z.get("hit_at") or now) - now for z in zones
                      if z.get("skill_id") in (521162, 521163, 521164, 513132, 513133, 513134)
                      or "范亮极" in str(z.get("label") or "")]
        if hit_delays and 1.3 <= min(hit_delays) <= 5.0:
            frames.append((min(hit_delays) - 0.15, "before_expected_hit"))
        for delay, name in frames:
            threading.Thread(target=shot, args=(delay, name), daemon=True).start()
        return folder

    def note(self, folder: Path, event: str, **fields: Any) -> None:
        if verbose_diagnostics():
            self._append(folder / "decisions.jsonl", {"event": event, **fields})

    def _append(self, path: Path, fields: dict) -> None:
        fields["captured_at"] = datetime.now().astimezone().isoformat(timespec="milliseconds")
        try:
            with self._lock, path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(_jsonable(fields), ensure_ascii=False) + "\n")
        except OSError:
            pass
