"""挂机与副本的低开销战斗时间线；磁盘写入不占用战斗线程。"""
from __future__ import annotations

import json
import queue
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.dungeon_capture import _jsonable
from app.core.build_profile import verbose_diagnostics
from app.core.log_retention import MIB, append_bounded, schedule_maintenance

from common.paths import local_root

COMBAT_ROOT = local_root(Path(__file__).resolve().parents[2]) / "runtime" / "reports" / "combat_capture"


class CombatRecorder:
    def __init__(self, pid: int) -> None:
        self.pid = int(pid)
        self.queue: queue.Queue = queue.Queue(maxsize=2048)
        self.dropped = 0
        self.last_sample = 0.0
        self.last_health: tuple[int, int] | None = None
        self.health_identity: tuple[int, int] | None = None
        self._capture_slots = threading.BoundedSemaphore(2)
        if verbose_diagnostics():
            threading.Thread(target=self._write, daemon=True, name="combat-capture").start()

    def note(self, event: str, **fields: Any) -> None:
        if not verbose_diagnostics():
            return
        stamp = datetime.now().astimezone()
        row = _jsonable({"event": event, "captured_at": stamp.isoformat(timespec="milliseconds"),
                         "monotonic": time.monotonic(), "pid": self.pid, **fields})
        try:
            self.queue.put_nowait((stamp.strftime("%Y%m%d"), row))
        except queue.Full:
            self.dropped += 1

    def _write(self) -> None:
        while True:
            day, row = self.queue.get()
            try:
                path = COMBAT_ROOT / f"combat_{day}_{self.pid}.jsonl"
                data = (json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
                if not append_bounded(path, data, max_bytes=32 * MIB, backups=2):
                    self.dropped += 1
            except (OSError, ValueError, TypeError):
                self.dropped += 1
            finally:
                self.queue.task_done()

    def warning_capture(self, effect: dict, player: Any) -> str | None:
        """预警截图放到独立线程，忙时跳过以免阻塞战斗。"""
        if not verbose_diagnostics():
            return None
        if not self._capture_slots.acquire(blocking=False):
            self.note("warning_capture_skipped", reason="capture_busy", effect=effect, player=player)
            return None
        stamp = datetime.now().astimezone()
        folder = COMBAT_ROOT / "warnings" / (stamp.strftime("%Y%m%d_%H%M%S_%f") + "_" + uuid.uuid4().hex[:8])
        self.note("warning_capture_started", capture_folder=str(folder), effect=effect, player=player)

        def capture() -> None:
            try:
                from app.core.dungeon_capture import _capture_window
                folder.mkdir(parents=True, exist_ok=True)
                start = time.monotonic()
                for delay, name in ((0.0, "warning"), (0.35, "after_035s"), (1.0, "after_1000ms"), (2.0, "after_2000ms")):
                    remaining = start + delay - time.monotonic()
                    if remaining > 0:
                        time.sleep(remaining)
                    result = _capture_window(self.pid, folder / f"{name}.png") if self.pid else None
                    self.note("warning_capture_frame", capture_folder=str(folder), frame=name,
                              path=result, status="ok" if result else "window_capture_failed")
            except Exception as exc:  # noqa: BLE001 — 采集故障不能影响战斗。
                self.note("warning_capture_failed", capture_folder=str(folder), error=str(exc))
            finally:
                self._capture_slots.release()
                schedule_maintenance()

        threading.Thread(target=capture, daemon=True, name="farm-warning-capture").start()
        return str(folder)
