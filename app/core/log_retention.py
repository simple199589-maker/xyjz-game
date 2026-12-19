"""Retention for generated diagnostics only; user settings and exports are out of scope."""
from __future__ import annotations

import argparse
import os
import re
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.core.build_profile import verbose_diagnostics
from common.paths import PROJECT_ROOT, local_root

MIB = 1024 * 1024
DAY = 86400
ACTIVE_GRACE = 120  # Screenshot workers can still be filling a recent directory.
_WRITE_LOCK = threading.Lock()
_SWEEP_LOCK = threading.Lock()
_next_sweep = 0.0
_sweeping = False
_COMBAT_NAME = re.compile(r"combat_\d{8}_\d+\.jsonl(?:\.[12])?")


@dataclass(frozen=True)
class Policy:
    relative: str
    name: str | re.Pattern[str]
    days: int
    mib: int
    folders: bool = False


POLICIES = (
    Policy("updates", r"installer-[a-z0-9_]{8}\.exe", 2, 384),
    Policy("runtime/reports/combat_capture/warnings", r"\d{8}_\d{6}_\d{6}_[a-f0-9]{8}", 7, 512, True),
    Policy("runtime/reports/dungeon_capture", r"\d{8}_\d{6}_\d{3}_\d+_[\d_]*", 7, 256, True),
    Policy("runtime/reports/combat_capture", _COMBAT_NAME, 7, 384),
    Policy("runtime/reports/clawbot_shots", r"\d+_\d{8}_\d{6}_(?:watch|status|test|presence)\.(?:png|jpg)", 7, 24),
    Policy("runtime/chat", r"chat_\d{8}\.jsonl(?:\.[12])?", 7, 64),
    Policy("runtime/reports", r"chat_listen\.log(?:\.[12])?", 7, 24),
    Policy("runtime/reports", r"loot_diagnostics_\d+\.jsonl(?:\.1)?", 7, 32),
    Policy("logs", r"(?:XYJZ_helper_(?:error|operation)_\d{8}\.log|"
           r"XYJZ_helper_sweep_diagnostic_(?:dev|prod)\.jsonl|"
           r"trading_(?:(?:rpc|bridge)_failures_\d+|rpc_trace)\.jsonl)(?:\.[12])?", 14, 128),
)


PRODUCTION_POLICIES = tuple(
    Policy(p.relative, p.name, 0, 0, p.folders)
    for p in POLICIES if p.folders or p.name == _COMBAT_NAME
    or p.relative in {"runtime/chat", "runtime/reports/clawbot_shots"}
) + (
    Policy("logs", r"(?:XYJZ_helper_sweep_diagnostic_(?:dev|prod)|"
           r"trading_(?:(?:rpc|bridge)_failures_\d+|rpc_trace))\.jsonl(?:\.[12])?", 0, 0),
    Policy("runtime/reports", r"chat_listen\.log\.2", 0, 0),
    Policy("runtime/reports", r"chat_listen\.log(?:\.1)?", 2, 1),
    Policy("logs", r"XYJZ_helper_operation_\d{8}\.log(?:\.[12])?|"
           r"trading_sweep_opportunities_\d+\.jsonl(?:\.1)?", 0, 0),
    Policy("runtime/reports", r"loot_diagnostics_\d+\.jsonl(?:\.1)?", 0, 0),
    Policy("logs", r"(?:XYJZ_helper_error_\d{8}\.log|trading_faults\.jsonl)(?:\.[12])?", 3, 8),
    Policy("updates", r"installer-[a-z0-9_]{8}\.exe", 1, 128),
)


def active_policies() -> tuple[Policy, ...]:
    return POLICIES if verbose_diagnostics() else PRODUCTION_POLICIES


def _plain(info: os.stat_result, *, directory: bool = False) -> bool:
    return (not (getattr(info, "st_file_attributes", 0) & 0x400)
            and (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode))


def _safe_root(root: Path, relative: str) -> Path | None:
    folder = root.resolve()
    for part in Path(relative).parts:
        folder /= part
        if not _plain(folder.lstat(), directory=True):
            return None
    return folder


@dataclass(frozen=True)
class Entry:
    path: Path
    mtime: float
    size: int
    children: tuple[Path, ...] = ()


def _entry(path: Path, folders: bool) -> Entry | None:
    info = path.lstat()
    if not _plain(info, directory=folders):
        return None
    if not folders:
        return Entry(path, info.st_mtime, info.st_size)
    children = []
    mtime, size = info.st_mtime, 0
    for child in sorted(path.iterdir()):
        file_info = child.lstat()
        # Generated capture sets are flat. Leave mixed/linked directories alone.
        if not _plain(file_info) or child.suffix not in {".png", ".json", ".jsonl"}:
            return None
        mtime, size = max(mtime, file_info.st_mtime), size + file_info.st_size
        children.append(child)
    return Entry(path, mtime, size, tuple(children))


def prune(root: Path, policy: Policy, *, apply: bool = False, now: float | None = None) -> tuple[int, int]:
    """Return generated entries and bytes selected (deleted when apply=True)."""
    now = time.time() if now is None else now
    entries = []
    try:
        folder = _safe_root(root, policy.relative)
        if folder is None:
            return 0, 0
        for path in folder.iterdir():
            if re.fullmatch(policy.name, path.name):
                try:
                    entry = _entry(path, policy.folders)
                    if entry is not None:
                        entries.append(entry)
                except OSError:
                    continue
    except OSError:
        return 0, 0

    total = sum(entry.size for entry in entries)
    removed, count = 0, 0
    for entry in sorted(entries, key=lambda item: (item.mtime, item.path.name)):
        age = now - entry.mtime
        if age < ACTIVE_GRACE:
            break
        if age <= policy.days * DAY and total <= policy.mib * MIB:
            break
        if apply:
            try:
                # Revalidate immediately before unlinking; a writer may have resumed.
                current = _entry(entry.path, policy.folders)
                if current != entry:
                    continue
                if policy.folders:
                    for file in entry.children:
                        file.unlink()
                    entry.path.rmdir()
                else:
                    entry.path.unlink()
            except OSError:
                continue
        total -= entry.size
        removed += entry.size
        count += 1
    return count, removed


def schedule_maintenance() -> None:
    """Run bounded-frequency housekeeping in the background, never on the UI thread."""
    global _next_sweep, _sweeping
    now = time.monotonic()
    if now < _next_sweep:
        return
    with _SWEEP_LOCK:
        if _sweeping or now < _next_sweep:
            return
        _sweeping = True
        _next_sweep = now + 120

    def sweep() -> None:
        global _sweeping
        try:
            for policy in active_policies():
                prune(local_root(PROJECT_ROOT), policy, apply=True)
        finally:
            with _SWEEP_LOCK:
                _sweeping = False

    try:
        threading.Thread(target=sweep, daemon=True, name="diagnostic-retention").start()
    except RuntimeError:
        with _SWEEP_LOCK:
            _sweeping = False


def append_bounded(path: Path, data: bytes, *, max_bytes: int, backups: int = 1) -> bool:
    """Append a complete record and rotate closed files; do not split JSON lines."""
    if not data:
        return True
    if len(data) > max_bytes:
        return False
    schedule_maintenance()
    try:
        with _WRITE_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size + len(data) > max_bytes:
                for index in range(backups, 0, -1):
                    previous = path.with_name(f"{path.name}.{index - 1}") if index > 1 else path
                    if previous.is_file():
                        previous.replace(path.with_name(f"{path.name}.{index}"))
            with path.open("ab") as stream:
                stream.write(data)
        return True
    except OSError:
        return False


class DiagnosticTextSink:
    """Write-through text stream for diagnostics that used to hold a file open."""

    def __init__(self, path: Path | Callable[[], Path], max_bytes: int, *, backups: int = 2) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self.backups = backups

    def write(self, text: str) -> int:
        append_bounded(self.path() if callable(self.path) else self.path,
                       text.encode("utf-8", errors="replace"), max_bytes=self.max_bytes, backups=self.backups)
        return len(text)

    def reconfigure(self, **_kwargs: object) -> None:
        # Legacy CLI imports request UTF-8 with replacement, already used by write().
        self.flush()

    def flush(self) -> None:
        pass  # Each write closes and flushes its file.

    def close(self) -> None:
        self.flush()


def combat_log_paths(folder: Path) -> list[Path]:
    """Include rotated segments, oldest first within a date and process."""
    def order(path: Path) -> tuple[str, int]:
        base, _, suffix = path.name.partition('.jsonl')
        return base, -int(suffix[1:] or '0')

    return sorted((path for path in folder.glob('combat_*.jsonl*')
                   if _COMBAT_NAME.fullmatch(path.name)), key=order)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Delete; default is a preview.')
    args = parser.parse_args()
    for policy in active_policies():
        count, size = prune(local_root(PROJECT_ROOT), policy, apply=args.apply)
        print(f'{count:6d}  {size / MIB:10.1f} MiB  {policy.relative}')


if __name__ == '__main__':
    main()
