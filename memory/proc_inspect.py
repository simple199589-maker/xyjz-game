# -*- coding: utf-8 -*-
"""侠义九州进程检查器和只读字符串扫描器。

Examples:
    python -m memory.proc_inspect --pid 23964 --scan-string Transform
    python -m memory.proc_inspect --name 侠义九州模拟器.exe --module-report
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable

import psutil

from common.paths import REPORT_DIR, ensure_runtime_dirs


PROCESS_NAMES = ("侠义九州模拟器.exe", "侠义九州.exe", "xyjz.exe")

# These are hard safety limits, not caller-tunable opt-outs.  A research
# probe must remain bounded even when a legacy caller passes ``None``.
DEFAULT_MAX_SCAN_BYTES = 96 * 1024 * 1024
DEFAULT_SCAN_TIMEOUT_SECONDS = 8.0
MAX_SCAN_CHUNK_SIZE = 4 * 1024 * 1024
MAX_SCAN_HITS = 2000


@dataclass(frozen=True)
class StringHit:
    address: int
    encoding: str
    needle: str
    context: str


def _parse_mapping_address(value: str) -> int:
    """Parse psutil's Windows mapping address in either 0x or bare hex form."""
    text = value.strip()
    return int(text, 16) if not text.lower().startswith("0x") else int(text, 0)


def find_processes(name: str | None = None) -> list[psutil.Process]:
    wanted = (name or "").lower()
    output: list[psutil.Process] = []
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        try:
            pname = str(proc.info.get("name") or "").lower()
            pexe = str(proc.info.get("exe") or "").lower()
            if wanted:
                if pname == wanted or pexe.endswith("\\" + wanted) or pexe.endswith("/" + wanted):
                    output.append(proc)
            elif pname in {x.lower() for x in PROCESS_NAMES} or "侠义九州" in pname:
                output.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return output


def process_snapshot(proc: psutil.Process) -> dict:
    info: dict = {"pid": proc.pid, "name": None, "exe": None, "memory": None, "threads": None, "modules": []}
    try:
        info["name"] = proc.name()
        info["exe"] = proc.exe()
        info["memory"] = {"rss": proc.memory_info().rss, "vms": proc.memory_info().vms}
        info["threads"] = proc.num_threads()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.Error):
        pass
    try:
        seen: set[str] = set()
        for item in proc.memory_maps(grouped=False):
            path = str(getattr(item, "path", "") or "")
            if path.lower().endswith((".dll", ".exe")) and path.lower() not in seen:
                seen.add(path.lower())
                info["modules"].append({"path": path, "addr": getattr(item, "addr", None), "size": getattr(item, "size", None)})
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.Error) as exc:
        info["modules_error"] = str(exc)
    return info


def _needles(needle: str) -> list[tuple[str, bytes]]:
    result: list[tuple[str, bytes]] = []
    for encoding in ("utf-8", "ascii", "utf-16le"):
        try:
            value = needle.encode(encoding)
        except UnicodeEncodeError:
            continue
        if value and all(value != existing[1] for existing in result):
            result.append((encoding, value))
    return result


def _is_displayable_utf16_unit(value: int) -> bool:
    """Return whether one UTF-16 code unit plausibly belongs to UI text."""
    if value in (0x09, 0x20):
        return True
    if 0xD800 <= value <= 0xDFFF:
        return True
    try:
        return chr(value).isprintable()
    except ValueError:
        return False


def _clean_context(text: str) -> str:
    """Keep log/treeview context readable when it borders serialized objects."""
    cleaned = "".join(char if char.isprintable() or char in "\t\n" else " " for char in text)
    return " ".join(cleaned.replace("\t", " ").replace("\n", " ").split())


def _decode_context(raw: bytes, *, encoding: str, match_offset: int, match_size: int) -> str:
    """Decode a bounded context using the encoding that produced the match.

    A process-string hit is often adjacent to pointers or serialized fields.
    For UTF-16 matches, decode only the contiguous text run containing the
    match, rather than interpreting its binary neighbours as UTF-8.
    """
    if encoding == "utf-16le":
        # The match offset is normally aligned, but a scan region can begin on
        # an odd address.  Align relative to the match, preserving the UTF-16
        # code unit immediately before it instead of rounding it away.
        start = match_offset
        if (start - match_size) % 2:
            start -= 1
        end = match_offset + match_size
        if (end - start) % 2:
            end -= 1
        end = min(len(raw) - ((len(raw) - start) % 2), end)
        while start >= 2:
            unit = int.from_bytes(raw[start - 2:start], "little")
            if not _is_displayable_utf16_unit(unit):
                break
            start -= 2
        while end + 2 <= len(raw):
            unit = int.from_bytes(raw[end:end + 2], "little")
            if not _is_displayable_utf16_unit(unit):
                break
            end += 2
        return _clean_context(raw[start:end].decode("utf-16le", errors="replace"))
    return _clean_context(raw.decode("utf-8", errors="replace"))


def _bounded_scan_limits(
    *,
    max_hits: int,
    max_hits_per_needle: int | None,
    chunk_size: int,
    max_scan_bytes: int | None,
    timeout_seconds: float | None,
) -> tuple[int, int | None, int, int, float]:
    """Normalize scan inputs so no caller can disable resource limits."""
    safe_hits = max(0, min(int(max_hits), MAX_SCAN_HITS))
    safe_per_needle = (
        None
        if max_hits_per_needle is None
        else max(0, min(int(max_hits_per_needle), MAX_SCAN_HITS))
    )
    safe_chunk = max(1, min(int(chunk_size), MAX_SCAN_CHUNK_SIZE))
    safe_bytes = DEFAULT_MAX_SCAN_BYTES if max_scan_bytes is None else max(0, min(int(max_scan_bytes), DEFAULT_MAX_SCAN_BYTES))
    # A non-positive timeout used to mean "unlimited".  Keep the call safe by
    # converting it to a short, observable probe instead.
    safe_timeout = DEFAULT_SCAN_TIMEOUT_SECONDS if timeout_seconds is None else max(0.05, min(float(timeout_seconds), DEFAULT_SCAN_TIMEOUT_SECONDS))
    return safe_hits, safe_per_needle, safe_chunk, safe_bytes, safe_timeout


def _read_context(
    pm,
    address: int,
    *,
    encoding: str,
    match_size: int,
    region_start: int = 0,
    region_end: int | None = None,
) -> str:
    """Read a fresh window around a hit so chunk boundaries cannot truncate it."""
    context_start = max(int(region_start), int(address) - 64)
    context_end = int(address) + match_size + 320
    if region_end is not None:
        context_end = min(int(region_end), context_end)
    read_size = max(match_size, context_end - context_start)
    try:
        raw = bytes(pm.read_bytes(context_start, read_size))
        return _decode_context(
            raw,
            encoding=encoding,
            match_offset=int(address) - context_start,
            match_size=match_size,
        )
    except Exception as exc:
        return f"<context unavailable: {exc}>"


def _scan_mapped_ranges(
    pm,
    wanted: list[tuple[str, str, bytes]],
    regions: Iterable[tuple[int, int]],
    *,
    max_hits: int,
    max_hits_per_needle: int | None,
    chunk_size: int,
    max_scan_bytes: int | None,
    timeout_seconds: float | None,
    diagnostics: dict | None = None,
) -> list[StringHit]:
    """Read each selected region once while matching every requested string."""
    hits: list[StringHit] = []
    seen: set[tuple[int, str]] = set()
    needle_counts: dict[str, int] = {}
    overlap = max((len(encoded) for _, _encoding, encoded in wanted), default=1) + 64
    started = time.monotonic()
    deadline = started + timeout_seconds if timeout_seconds is not None and timeout_seconds > 0 else None
    scanned_bytes = 0
    stop_reason: str | None = None

    for start, end in regions:
        if deadline is not None and time.monotonic() >= deadline:
            stop_reason = "timeout"
            break
        if max_scan_bytes is not None and scanned_bytes >= max_scan_bytes:
            stop_reason = "max_scan_bytes"
            break
        start, end = int(start), int(end)
        if end <= start or end - start > 512 * 1024 * 1024:
            continue
        if diagnostics is not None:
            diagnostics["regions"] = diagnostics.get("regions", 0) + 1
        previous = b""
        cursor = start
        while cursor < end and len(hits) < max_hits:
            if deadline is not None and time.monotonic() >= deadline:
                stop_reason = "timeout"
                break
            remaining = end - cursor
            if max_scan_bytes is not None:
                remaining = min(remaining, max_scan_bytes - scanned_bytes)
            if remaining <= 0:
                stop_reason = "max_scan_bytes"
                break
            size = min(chunk_size, remaining)
            scanned_bytes += size
            try:
                chunk = bytes(pm.read_bytes(cursor, size))
            except Exception:
                if diagnostics is not None:
                    diagnostics["read_errors"] = diagnostics.get("read_errors", 0) + 1
                cursor += size
                previous = b""
                continue
            data = previous + chunk
            data_base = cursor - len(previous)
            for needle, encoding, encoded in wanted:
                if max_hits_per_needle is not None and needle_counts.get(needle, 0) >= max_hits_per_needle:
                    continue
                offset = data.find(encoded)
                while offset >= 0:
                    absolute = data_base + offset
                    if absolute < cursor and offset + len(encoded) <= len(previous):
                        offset = data.find(encoded, offset + 1)
                        continue
                    key = (absolute, needle)
                    if key not in seen:
                        seen.add(key)
                        context_encoding = "utf-16le" if encoding == "utf-16le" else "bytes"
                        context = _read_context(
                            pm,
                            absolute,
                            encoding=context_encoding,
                            match_size=len(encoded),
                            region_start=start,
                            region_end=end,
                        )
                        hits.append(StringHit(absolute, context_encoding, needle, context))
                        needle_counts[needle] = needle_counts.get(needle, 0) + 1
                        if max_hits_per_needle is not None and needle_counts[needle] >= max_hits_per_needle:
                            break
                    offset = data.find(encoded, offset + 1)
                    if len(hits) >= max_hits:
                        break
                if len(hits) >= max_hits:
                    break
            previous = data[-overlap:] if overlap else b""
            cursor += size
        if stop_reason is not None:
            break
        if len(hits) >= max_hits:
            stop_reason = "max_hits"
            break
    if diagnostics is not None:
        diagnostics["scanned_bytes"] = scanned_bytes
        diagnostics["duration_ms"] = round((time.monotonic() - started) * 1000, 2)
        diagnostics["truncated"] = stop_reason in {"timeout", "max_scan_bytes"}
        diagnostics["stop_reason"] = stop_reason
    return hits


def scan_process_strings(
    pm,
    needles: Iterable[str],
    *,
    max_hits: int = 200,
    max_hits_per_needle: int | None = None,
    chunk_size: int = 1024 * 1024,
    module_name: str | None = None,
    max_scan_bytes: int | None = 96 * 1024 * 1024,
    timeout_seconds: float | None = 8.0,
    diagnostics: dict | None = None,
) -> list[StringHit]:
    """Scan readable process memory with bounded work.

    The scan is deliberately capped by bytes and wall-clock time. A report
    records when those limits stop the scan instead of allowing a broad
    keyword list to monopolize the machine.
    """
    (
        max_hits,
        max_hits_per_needle,
        chunk_size,
        max_scan_bytes,
        timeout_seconds,
    ) = _bounded_scan_limits(
        max_hits=max_hits,
        max_hits_per_needle=max_hits_per_needle,
        chunk_size=chunk_size,
        max_scan_bytes=max_scan_bytes,
        timeout_seconds=timeout_seconds,
    )
    wanted = [(needle, encoding, encoded) for needle in needles for encoding, encoded in _needles(needle)]
    hits: list[StringHit] = []
    seen: set[tuple[int, str]] = set()
    needle_counts: dict[str, int] = {}
    if diagnostics is not None:
        diagnostics.update({
            "backend": "unknown",
            "scope": f"module:{module_name}" if module_name else "process",
            "patterns": len(wanted),
            "pattern_errors": [],
            "regions": 0,
            "read_errors": 0,
            "scanned_bytes": 0,
            "truncated": False,
            "stop_reason": None,
            "limits": {
                "max_scan_bytes": max_scan_bytes,
                "timeout_seconds": timeout_seconds,
                "chunk_size": chunk_size,
                "max_hits": max_hits,
            },
        })

    # Use one bounded mapped read for the whole process or selected module.
    if getattr(pm, "process_handle", None) is not None:
        try:
            import pymem.memory
            import pymem.process
            from pymem.ressources import structure

            if not wanted:
                return hits
            if module_name:
                module = pymem.process.module_from_name(pm.process_handle, module_name)
                if module is None:
                    if diagnostics is not None:
                        diagnostics["backend"] = "pymem.module_mapped_read"
                        diagnostics["module_error"] = f"模块未加载: {module_name}"
                    return hits
                base = int(getattr(module, "lpBaseOfDll", 0) or 0)
                size = int(getattr(module, "SizeOfImage", 0) or 0)
                if diagnostics is not None:
                    diagnostics["backend"] = "pymem.module_mapped_read"
                    diagnostics["module"] = {
                        "name": str(getattr(module, "name", module_name)),
                        "base": base,
                        "size": size,
                    }
                if base <= 0 or size <= 0:
                    if diagnostics is not None:
                        diagnostics["module_error"] = f"模块范围无效: {module_name}"
                    return hits
                return _scan_mapped_ranges(
                    pm,
                    wanted,
                    [(base, base + size)],
                    max_hits=max_hits,
                    max_hits_per_needle=max_hits_per_needle,
                    chunk_size=chunk_size,
                    max_scan_bytes=max_scan_bytes,
                    timeout_seconds=timeout_seconds,
                    diagnostics=diagnostics,
                )

            allowed_protections = {
                int(structure.MEMORY_PROTECTION.PAGE_EXECUTE),
                int(structure.MEMORY_PROTECTION.PAGE_EXECUTE_READ),
                int(structure.MEMORY_PROTECTION.PAGE_EXECUTE_READWRITE),
                int(structure.MEMORY_PROTECTION.PAGE_READWRITE),
                int(structure.MEMORY_PROTECTION.PAGE_READONLY),
            }
            ranges: list[tuple[int, int]] = []
            cursor = 0
            query_started = time.monotonic()
            user_space_limit = 0x7FFFFFFF0000 if sys.maxsize > 2**32 else 0x7FFF0000
            while cursor < user_space_limit:
                if timeout_seconds is not None and timeout_seconds > 0 and time.monotonic() - query_started >= timeout_seconds:
                    if diagnostics is not None:
                        diagnostics.update({"backend": "pymem.query_mapped_read", "truncated": True, "stop_reason": "query_timeout"})
                    return hits
                info = pymem.memory.virtual_query(pm.process_handle, cursor)
                base = int(info.BaseAddress)
                size = int(info.RegionSize)
                next_address = base + size
                if size <= 0 or next_address <= cursor:
                    break
                if (
                    int(info.State) == int(structure.MEMORY_STATE.MEM_COMMIT)
                    and int(info.Protect) in allowed_protections
                ):
                    ranges.append((base, next_address))
                cursor = next_address
            if diagnostics is not None:
                diagnostics["backend"] = "pymem.query_mapped_read"
                diagnostics["query_regions"] = len(ranges)
            return _scan_mapped_ranges(
                pm,
                wanted,
                ranges,
                max_hits=max_hits,
                max_hits_per_needle=max_hits_per_needle,
                chunk_size=chunk_size,
                max_scan_bytes=max_scan_bytes,
                timeout_seconds=timeout_seconds,
                diagnostics=diagnostics,
            )
        except (ImportError, OSError, RuntimeError) as exc:
            if diagnostics is not None:
                diagnostics["bulk_error"] = f"{type(exc).__name__}: {exc}"
            # Fall through to the bounded psutil mapping path. There is no
            # unbounded per-pattern fallback.
        except Exception as exc:
            if diagnostics is not None:
                diagnostics["bulk_error"] = f"{type(exc).__name__}: {exc}"
            return hits

    if diagnostics is not None:
        diagnostics["backend"] = "chunked-mapped-read"
    process = getattr(pm, "process", None)
    if process is None:
        pid = getattr(pm, "process_id", None)
        if pid is None:
            raise AttributeError("pymem object does not expose process or process_id")
        process = psutil.Process(int(pid))
    ranges: list[tuple[int, int]] = []
    for region in process.memory_maps(grouped=False):
        if module_name:
            region_path = str(getattr(region, "path", "") or "")
            if not region_path or Path(region_path).name.lower() != module_name.lower():
                continue
        addr_text = str(getattr(region, "addr", "0-0"))
        try:
            if "-" in addr_text:
                start, end = (_parse_mapping_address(part) for part in addr_text.split("-", 1))
            else:
                start = _parse_mapping_address(addr_text)
                mapped_size = int(getattr(region, "size", 0) or 0)
                if mapped_size <= 0:
                    continue
                end = start + mapped_size
        except (TypeError, ValueError):
            continue
        ranges.append((start, end))
    if diagnostics is not None:
        diagnostics["mapping_candidates"] = len(ranges)
    return _scan_mapped_ranges(
        pm,
        wanted,
        ranges,
        max_hits=max_hits,
        max_hits_per_needle=max_hits_per_needle,
        chunk_size=chunk_size,
        max_scan_bytes=max_scan_bytes,
        timeout_seconds=timeout_seconds,
        diagnostics=diagnostics,
    )


def inspect_pid(pid: int, scan: list[str] | None = None) -> dict:
    proc = psutil.Process(pid)
    result = process_snapshot(proc)
    if scan:
        import pymem

        pm = pymem.Pymem(pid)
        try:
            diagnostics: dict = {}
            result["string_hits"] = [asdict(hit) for hit in scan_process_strings(pm, scan, diagnostics=diagnostics)]
            result["scan_diagnostics"] = diagnostics
        finally:
            try:
                pm.close_process()
            except Exception:
                pass
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="侠义九州进程检查器")
    parser.add_argument("--pid", type=int)
    parser.add_argument("--name")
    parser.add_argument("--scan-string", action="append", default=[])
    parser.add_argument("--module-report", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    processes = [psutil.Process(args.pid)] if args.pid else find_processes(args.name)
    if not processes:
        print("未找到侠义九州进程。")
        return 1
    report = {"timestamp": time.time(), "processes": []}
    for proc in processes:
        snapshot = inspect_pid(proc.pid, args.scan_string or None)
        if not args.module_report:
            snapshot.pop("modules", None)
        report["processes"].append(snapshot)
        print(f"PID={snapshot['pid']} name={snapshot['name']} exe={snapshot['exe']}")
        print(f"modules={len(snapshot.get('modules', []))} hits={len(snapshot.get('string_hits', []))}")
        for hit in snapshot.get("string_hits", []):
            line = f"0x{hit['address']:X} [{hit['needle']}] {hit['context']!r}"
            print(line.encode(sys.stdout.encoding or "utf-8", errors="backslashreplace").decode(sys.stdout.encoding or "utf-8", errors="replace"))
    ensure_runtime_dirs()
    output = args.out or (REPORT_DIR / f"proc_{time.strftime('%Y%m%d_%H%M%S')}.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告已写入: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
