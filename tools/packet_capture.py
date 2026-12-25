# -*- coding: utf-8 -*-
"""Start a passive Winsock capture for one selected game process."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.paths import local_root

from tools._bridge_compat import ensure_bridge_compat as ensure_bridge  # noqa: E402
from memory.xyjz_bridge import (  # noqa: E402
    PACKET_CAPTURE_CONNECTIONS,
    PACKET_CAPTURE_ERRORS,
    PACKET_CAPTURE_PAYLOAD,
)
from packet.recorder import PacketCaptureWriter  # noqa: E402


def _find_pid(process_name: str) -> int:
    import psutil

    candidates = []
    for process in psutil.process_iter(["pid", "name", "exe"]):
        name = str(process.info.get("name") or "")
        exe = str(process.info.get("exe") or "")
        if process_name.casefold() in name.casefold() or process_name.casefold() in exe.casefold():
            candidates.append((int(process.info["pid"]), name, exe))
    if not candidates:
        raise RuntimeError(f"未找到目标进程: {process_name}")
    if len(candidates) > 1:
        print("找到多个候选进程:")
        for pid, name, exe in candidates:
            print(f"  pid={pid} name={name} exe={exe}")
        raise RuntimeError("请使用 --pid 明确选择目标进程")
    return candidates[0][0]


def _session_dir(output_root: Path) -> tuple[str, Path]:
    session_id = datetime.now().strftime("packet_%Y%m%d_%H%M%S")
    return session_id, output_root / session_id


def _event_gap(writer: PacketCaptureWriter, previous: int, current: int, capacity: int) -> None:
    expected = previous + 1
    if current > expected:
        writer.write_gap(from_sequence=expected, to_sequence=current - 1, dropped=current - expected)
    elif previous == 0 and current > capacity:
        writer.write_gap(from_sequence=1, to_sequence=current - capacity, dropped=current - capacity)


def capture(args: argparse.Namespace) -> int:
    pid = int(args.pid) if args.pid else _find_pid(args.process)
    output_root = Path(args.output).resolve()
    session_id, output_dir = _session_dir(output_root)
    flags = 0
    if not args.no_payload:
        flags |= PACKET_CAPTURE_PAYLOAD
    if not args.no_errors:
        flags |= PACKET_CAPTURE_ERRORS
    if not args.no_connections:
        flags |= PACKET_CAPTURE_CONNECTIONS

    def log(message: str) -> None:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)

    bridge = None
    writer = None
    try:
        log(f"连接目标 pid={pid}")
        bridge, info = ensure_bridge(pid, log=log)
        status = bridge.packet_capture_start(flags=flags, max_payload=args.max_payload)
        log("bridge 已连接: " + json.dumps({"build": info.build_id, "capture": status}, ensure_ascii=False))
        log(f"开始记录: {output_dir}")
        writer = PacketCaptureWriter(output_dir, session_id=session_id)
        deadline = time.monotonic() + args.duration if args.duration > 0 else None
        previous = int(status["read_seq"])
        while deadline is None or time.monotonic() < deadline:
            events, status = bridge.read_packet_events(limit=args.batch)
            if events:
                _event_gap(writer, previous, events[0].sequence, int(status["event_capacity"]))
                for event in events:
                    writer.write(event)
                    previous = event.sequence
                log(f"捕获 {len(events)} 条，seq={previous}，send={writer.counts.get('send', 0)} recv={writer.counts.get('recv', 0)}")
            if status["dropped"] > writer.dropped:
                writer.dropped = status["dropped"]
            time.sleep(args.interval)
        return 0
    except KeyboardInterrupt:
        log("收到 Ctrl+C，停止记录")
        return 0
    finally:
        if bridge is not None:
            try:
                bridge.packet_capture_stop()
            except Exception as exc:
                log(f"停止 bridge 采集失败: {exc}")
            bridge.close()
        if writer is not None:
            writer.close()
            log(f"记录结束: {writer.jsonl_path}，counts={writer.counts} dropped={writer.dropped}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="被动记录九州目标进程的 Winsock 出入方向")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--pid", type=int, help="目标 PID")
    group.add_argument("--process", default="侠义九州模拟器", help="按进程名匹配，默认九州模拟器")
    parser.add_argument("--duration", type=float, default=0, help="记录秒数；0 表示持续到 Ctrl+C")
    parser.add_argument("--output", default=str(local_root(ROOT) / "runtime" / "captures"), help="捕获根目录")
    parser.add_argument("--interval", type=float, default=0.02, help="轮询间隔，默认 20ms")
    parser.add_argument("--batch", type=int, default=128, help="单次最多取出的事件数")
    parser.add_argument("--max-payload", type=int, default=8192, help="每个事件最多保存的 payload 字节数")
    parser.add_argument("--no-payload", action="store_true", help="只记录连接/错误元数据")
    parser.add_argument("--no-errors", action="store_true", help="不记录失败调用")
    parser.add_argument("--no-connections", action="store_true", help="不记录 connect/accept/close")
    args = parser.parse_args(argv)
    if args.duration < 0 or args.interval <= 0 or args.batch <= 0:
        parser.error("duration 必须 >= 0，interval 和 batch 必须 > 0")
    return capture(args)


if __name__ == "__main__":
    raise SystemExit(main())
