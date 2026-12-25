# -*- coding: utf-8 -*-
"""Durable packet-capture records for passive protocol research.

The writer is deliberately independent from the native bridge.  It accepts
plain mappings or ``memory.xyjz_bridge.PacketEvent`` objects, which keeps
offline fixtures and live captures on the same format.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any, Mapping


SCHEMA = "xyjz.packet_capture.v1"


@dataclass(frozen=True)
class PacketRecord:
    sequence: int
    timestamp_us: int
    direction: str
    api: str
    flags: int
    socket: int
    thread_id: int
    payload_len: int
    captured_len: int
    return_value: int
    error_code: int
    local_addr_hex: str
    remote_addr_hex: str
    payload_hex: str
    session_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "session_id": self.session_id,
            "sequence": self.sequence,
            "timestamp_us": self.timestamp_us,
            "direction": self.direction,
            "api": self.api,
            "flags": self.flags,
            "socket": self.socket,
            "thread_id": self.thread_id,
            "payload_len": self.payload_len,
            "captured_len": self.captured_len,
            "return_value": self.return_value,
            "error_code": self.error_code,
            "local_addr_hex": self.local_addr_hex,
            "remote_addr_hex": self.remote_addr_hex,
            "payload_hex": self.payload_hex,
            "truncated": bool(self.flags & 1),
            "failed": bool(self.flags & 2),
            "async": bool(self.flags & 4),
            "connection": bool(self.flags & 8),
        }


class PacketCaptureWriter:
    """Write an ordered capture as JSONL plus per-event binary payloads."""

    def __init__(self, output_dir: str | os.PathLike[str], *, session_id: str) -> None:
        self.output_dir = Path(output_dir)
        self.raw_dir = self.output_dir / "raw"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.session_id = session_id
        self.jsonl_path = self.output_dir / "packets.jsonl"
        self.meta_path = self.output_dir / "session.json"
        self._lock = Lock()
        self._file = self.jsonl_path.open("a", encoding="utf-8", buffering=1)
        self.started_at = time.time()
        self.counts = {"send": 0, "recv": 0, "meta": 0, "unknown": 0, "gap": 0}
        self.last_sequence = 0
        self.dropped = 0
        self._write_meta("started")

    def _write_meta(self, state: str) -> None:
        payload = {
            "schema": SCHEMA,
            "session_id": self.session_id,
            "state": state,
            "started_at": self.started_at,
            "last_sequence": self.last_sequence,
            "counts": dict(self.counts),
            "dropped": self.dropped,
        }
        if state == "finished":
            payload["finished_at"] = time.time()
        self.meta_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    @staticmethod
    def _get(event: Any, name: str, default: Any = None) -> Any:
        if isinstance(event, Mapping):
            return event.get(name, default)
        return getattr(event, name, default)

    def write(self, event: Any) -> PacketRecord:
        payload = bytes(self._get(event, "payload", b"") or b"")
        sequence = int(self._get(event, "sequence", 0) or 0)
        timestamp_us = int(self._get(event, "timestamp_us", int(time.time() * 1_000_000)) or 0)
        record = PacketRecord(
            sequence=sequence,
            timestamp_us=timestamp_us,
            direction=str(self._get(event, "direction", "unknown")),
            api=str(self._get(event, "api", "unknown")),
            flags=int(self._get(event, "flags", 0) or 0),
            socket=int(self._get(event, "socket", 0) or 0),
            thread_id=int(self._get(event, "thread_id", 0) or 0),
            payload_len=int(self._get(event, "payload_len", len(payload)) or 0),
            captured_len=int(self._get(event, "captured_len", len(payload)) or 0),
            return_value=int(self._get(event, "return_value", 0) or 0),
            error_code=int(self._get(event, "error_code", 0) or 0),
            local_addr_hex=self._bytes_hex(self._get(event, "local_addr", b"")),
            remote_addr_hex=self._bytes_hex(self._get(event, "remote_addr", b"")),
            payload_hex=payload.hex(),
            session_id=self.session_id,
        )
        with self._lock:
            self._file.write(json.dumps(record.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n")
            self._file.flush()
            raw_name = "{}_{}_{}.bin".format(
                f"{record.sequence:020d}",
                self._safe_component(record.direction),
                self._safe_component(record.api),
            )
            (self.raw_dir / raw_name).write_bytes(payload)
            self.counts[record.direction] = self.counts.get(record.direction, 0) + 1
            self.last_sequence = max(self.last_sequence, record.sequence)
        return record

    def write_gap(self, *, from_sequence: int, to_sequence: int, dropped: int) -> None:
        if to_sequence < from_sequence:
            return
        item = {
            "schema": SCHEMA,
            "session_id": self.session_id,
            "kind": "gap",
            "from_sequence": int(from_sequence),
            "to_sequence": int(to_sequence),
            "dropped": int(dropped),
            "timestamp_us": int(time.time() * 1_000_000),
        }
        with self._lock:
            self._file.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
            self._file.flush()
            self.counts["gap"] += 1
            self.dropped += max(0, int(dropped))
            self.last_sequence = max(self.last_sequence, int(to_sequence))

    @staticmethod
    def _bytes_hex(value: Any) -> str:
        if isinstance(value, str):
            return value
        try:
            return bytes(value or b"").hex()
        except (TypeError, ValueError):
            return ""

    @staticmethod
    def _safe_component(value: Any) -> str:
        text = str(value or "unknown")
        return re.sub(r"[^A-Za-z0-9_.-]", "_", text)[:80] or "unknown"

    def close(self) -> None:
        with self._lock:
            if self._file.closed:
                return
            self._write_meta("finished")
            self._file.close()

    def __enter__(self) -> "PacketCaptureWriter":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class PacketRecorder:
    """Small compatibility adapter for manually supplied observations."""

    def __init__(self, output_dir: str | os.PathLike[str], *, session_id: str = "manual") -> None:
        self.writer = PacketCaptureWriter(output_dir, session_id=session_id)
        self._sequence = 0

    def record(self, payload: bytes, direction: str, *, source: str = "manual", note: str | None = None) -> PacketRecord:
        self._sequence += 1
        return self.writer.write(
            {
                "sequence": self._sequence,
                "timestamp_us": int(time.time() * 1_000_000),
                "direction": direction,
                "api": source,
                "flags": 0,
                "payload": bytes(payload),
                "payload_len": len(payload),
                "captured_len": len(payload),
                "note": note,
            }
        )

    def send(self, payload: bytes, *, source: str = "manual", note: str | None = None) -> PacketRecord:
        return self.record(payload, "send", source=source, note=note)

    def recv(self, payload: bytes, *, source: str = "manual", note: str | None = None) -> PacketRecord:
        return self.record(payload, "recv", source=source, note=note)

    def close(self) -> None:
        self.writer.close()

    def __enter__(self) -> "PacketRecorder":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
