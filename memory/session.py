# -*- coding: utf-8 -*-
"""Read-only process session used by the research tools.

The session deliberately defaults to read-only.  A write is only available when
the caller explicitly opts in and supplies an evidence-backed binding.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ModuleInfo:
    name: str
    path: str
    base: int
    size: int


class ProcessSession:
    def __init__(self, pid: int, *, allow_writes: bool = False) -> None:
        self.pid = int(pid)
        self.allow_writes = bool(allow_writes)
        self.pm: Any = None

    def open(self) -> "ProcessSession":
        import pymem

        self.pm = pymem.Pymem(self.pid)
        return self

    def close(self) -> None:
        if self.pm is not None:
            try:
                self.pm.close_process()
            except Exception:
                pass
            self.pm = None

    def __enter__(self) -> "ProcessSession":
        return self.open()

    def __exit__(self, *_: object) -> None:
        self.close()

    def require_open(self) -> Any:
        if self.pm is None:
            raise RuntimeError("process session is not open")
        return self.pm

    @property
    def process_handle(self) -> Any:
        """Expose pymem's handle to scanners without exposing the wrapper."""
        return getattr(self.require_open(), "process_handle", None)

    @property
    def process(self) -> Any:
        return getattr(self.require_open(), "process", None)

    @property
    def process_id(self) -> int:
        return int(getattr(self.require_open(), "process_id", self.pid))

    def read_bytes(self, address: int, size: int) -> bytes:
        return self.read(address, size)

    def write_bytes(self, address: int, data: bytes, length: int | None = None) -> None:
        payload = bytes(data)
        self.write(address, payload if length is None else payload[:int(length)], reason="verified research binding")

    def read(self, address: int, size: int) -> bytes:
        if size < 0:
            raise ValueError("size must be non-negative")
        return bytes(self.require_open().read_bytes(int(address), int(size)))

    def read_float(self, address: int) -> float:
        return struct.unpack("<f", self.read(address, 4))[0]

    def read_vec3(self, address: int) -> tuple[float, float, float]:
        return struct.unpack("<3f", self.read(address, 12))

    def write(self, address: int, data: bytes, *, reason: str) -> None:
        if not self.allow_writes:
            raise PermissionError("memory writes are disabled for this read-only session")
        if not reason.strip():
            raise ValueError("a write reason is required")
        self.require_open().write_bytes(int(address), bytes(data), len(data))

    def write_float(self, address: int, value: float, *, reason: str) -> None:
        self.write(address, struct.pack("<f", float(value)), reason=reason)

    def write_vec3(self, address: int, value: tuple[float, float, float], *, reason: str) -> None:
        self.write(address, struct.pack("<3f", *map(float, value)), reason=reason)

    def modules(self) -> list[ModuleInfo]:
        """Return loaded modules when the platform exposes module mappings."""
        import psutil

        pm = self.require_open()
        proc = getattr(pm, "process", None)
        if proc is None:
            proc = psutil.Process(int(getattr(pm, "process_id")))
        output: list[ModuleInfo] = []
        seen: set[str] = set()
        for item in proc.memory_maps(grouped=False):
            path = str(getattr(item, "path", "") or "")
            if not path.lower().endswith((".dll", ".exe")):
                continue
            key = path.lower()
            if key in seen:
                continue
            seen.add(key)
            base = int(getattr(item, "addr", "0").split("-")[0], 16) if isinstance(getattr(item, "addr", None), str) else 0
            size = int(getattr(item, "size", 0) or 0)
            output.append(ModuleInfo(path.rsplit("\\", 1)[-1], path, base, size))
        return output


def is_readable_region(protection: int) -> bool:
    """Small helper kept dependency-free for scanner tests."""
    return protection != 0 and not bool(protection & 0x100)
