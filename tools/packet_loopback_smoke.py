# -*- coding: utf-8 -*-
"""End-to-end smoke test for the passive capture bridge."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.paths import local_root

from memory.xyjz_bridge import ensure_bridge
from packet.recorder import PacketCaptureWriter


def main() -> int:
    target = subprocess.Popen(
        [sys.executable, "-u", str(ROOT / "tools" / "packet_loopback_target.py")],
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    bridge = None
    writer = None
    output = local_root(ROOT) / "runtime" / "captures" / "_loopback_smoke"
    shutil.rmtree(output, ignore_errors=True)
    result: dict[str, object] = {"target_pid": target.pid}
    try:
        assert target.stdout is not None
        port = int(target.stdout.readline().strip())
        bridge, info = ensure_bridge(target.pid, log=lambda message: print(f"[bridge] {message}"))
        status = bridge.packet_capture_start()
        result["bridge"] = {
            "build": info.build_id,
            "hook_status": status["hook_status"],
            "event_size": status["event_size"],
            "patch_count": status["patch_count"],
        }
        writer = PacketCaptureWriter(output, session_id="loopback-smoke")
        with socket.create_connection(("127.0.0.1", port), timeout=3) as client:
            reply = client.recv(128)
            client.sendall(b"loopback-request")
        result["reply"] = reply.decode("ascii")

        events = []
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            new_events, status = bridge.read_packet_events(limit=128)
            for event in new_events:
                writer.write(event)
                events.append(event)
            if len(events) >= 4:
                break
            time.sleep(0.02)
        result["events"] = [
            {
                "sequence": event.sequence,
                "direction": event.direction,
                "api": event.api,
                "payload_hex": event.payload.hex(),
                "payload_len": event.payload_len,
                "flags": event.flags,
            }
            for event in events
        ]
        result["capture_status"] = status
        return 0 if any(event.direction == "send" for event in events) and any(
            event.direction == "recv" for event in events
        ) else 2
    finally:
        if bridge is not None:
            try:
                bridge.packet_capture_stop()
            except Exception as exc:
                result["stop_error"] = str(exc)
            bridge.close()
        if writer is not None:
            writer.close()
        try:
            target.wait(timeout=3)
        except subprocess.TimeoutExpired:
            target.kill()
            target.wait()
        result["target_exit"] = target.returncode
        if target.stderr is not None:
            result["target_stderr"] = target.stderr.read()
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    raise SystemExit(main())
