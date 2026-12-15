"""Read-only KCP message reconstruction for transaction RPC investigation."""
from __future__ import annotations

from dataclasses import dataclass
import struct
import time


@dataclass(frozen=True)
class RpcFrame:
    socket: int
    direction: str
    conv: int
    opcode: int
    body: bytes


class KcpRpcReassembler:
    """Reassemble complete fragments by connection, direction and KCP sequence.

    It is intentionally observational: loss, inconsistent data and incomplete
    messages are discarded and never interpreted as a successful response.
    """

    def __init__(self, max_fragments: int = 256, ttl: float = 10.0):
        self.max_fragments = max_fragments
        self.ttl = ttl
        self._parts = {}
        self._emitted = {}

    def feed(self, socket: int, direction: str, payload: bytes, *, truncated: bool = False) -> list[RpcFrame]:
        if truncated or direction not in ('send', 'recv') or len(payload) < 29:
            return []
        now = time.monotonic()
        self._parts = {k: v for k, v in self._parts.items() if now - v[0] < self.ttl}
        self._emitted = {k: v for k, v in self._emitted.items() if now - v < self.ttl}
        offset = 5
        segments = []
        while offset < len(payload):
            if offset + 24 > len(payload):
                return []
            conv, cmd, frag, _wnd, _ts, sn, _una, length = struct.unpack_from('<IBBHIIII', payload, offset)
            offset += 24
            if length > len(payload) - offset:
                return []
            data = payload[offset:offset + length]
            offset += length
            if cmd == 81:
                segments.append((conv, frag, sn, data))
        output = []
        for conv, frag, sn, data in segments:
            conn = (socket, direction, conv)
            key = (*conn, sn)
            old = self._parts.get(key)
            if old and old[1:] != (frag, data):
                self._parts.clear()
                return []
            self._parts[key] = (now, frag, data)
            if len(self._parts) > self.max_fragments:
                self._parts.pop(min(self._parts, key=lambda k: self._parts[k][0]))
            for first_key, (_, first_frag, first_data) in list(self._parts.items()):
                if first_key[:3] != conn or first_frag >= self.max_fragments:
                    continue
                first_sn = first_key[3]
                pieces = []
                for index in range(first_frag + 1):
                    part = self._parts.get((*conn, (first_sn + index) & 0xffffffff))
                    if not part or part[1] != first_frag - index:
                        break
                    pieces.append(part[2])
                else:
                    combined = b''.join(pieces)
                    if len(combined) < 12:
                        continue
                    inner_conv, length, opcode = struct.unpack_from('<III', combined)
                    if inner_conv != conv or length != len(combined) - 12:
                        continue
                    if first_key not in self._emitted:
                        output.append(RpcFrame(socket, direction, conv, opcode, combined[12:]))
                        self._emitted[first_key] = now
                    for index in range(first_frag + 1):
                        self._parts.pop((*conn, (first_sn + index) & 0xffffffff), None)
        return output
