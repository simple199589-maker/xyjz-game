# -*- coding: utf-8 -*-
"""从外部进程读取当前邮箱对象。

不调用目标进程的 GC 枚举 API。读取器先从已打开的邮件 UI 和 ``MailComponent``
找到 ``MailItems`` 容器，再解析其中的 ``MailItem``；仅在容器尚未可见时，才在
有限的私有可写区域中按运行时 class 指针查找邮件对象。
"""

from __future__ import annotations

import json
import re
import struct
import time
from dataclasses import dataclass
from typing import Any, Iterable

from tools.mail_claim_research import MailItem


PTR_SIZE = 8
MAX_MAILS = 200
# Mail discovery is a best-effort research probe. Never scan the whole Unity
# heap in one operation: a large target process can otherwise saturate memory
# bandwidth and make the desktop unresponsive.
# Mail discovery is the broadest live probe. Keep its total work below the
# normal string-scan budget so opening the mail tab cannot monopolize the PC.
MAX_SCAN_BYTES = 32 * 1024 * 1024
SCAN_TIMEOUT_SECONDS = 4.0
MAIL_ITEM_CLASS = "MailItem"
MAIL_COMPONENT_CLASS = "MailComponent"
MAIL_MAIN_SCENE_CLASS = "UIMailMainScene"
MEM_COMMIT = 0x1000
MEM_PRIVATE = 0x20000


@dataclass(frozen=True)
class MailLayout:
    mail_item_class: int
    mail_component_class: int
    mail_main_scene_class: int
    mail_id: int
    mail_state: int
    title: int
    content: int
    mail_items: int
    main_scene_component: int
    mail_items_type: str
    mail_item_info: int = 0
    mail_info_class: int = 0
    mail_info_money: int = 0
    mail_info_items: int = 0


@dataclass(frozen=True)
class MailReadResult:
    mails: list[MailItem]
    source: str
    scanned_bytes: int
    timed_out: bool


def _to_int(value: Any) -> int:
    return int(str(value), 0) if isinstance(value, str) else int(value)


def _class(data: dict[str, Any], name: str) -> dict[str, Any]:
    classes = data.get("assemblies")
    if not isinstance(classes, list):
        raise ValueError("邮件反射报告缺少 assemblies")
    item = next((entry for entry in classes if isinstance(entry, dict) and entry.get("class") == name), None)
    if not isinstance(item, dict):
        raise ValueError(f"邮件反射报告未找到 {name}")
    if not item.get("class_address"):
        raise ValueError("邮件反射缺少运行时 class_address；请重新连接并注入最新 bridge")
    return item


def _field(item: dict[str, Any], name: str) -> dict[str, Any]:
    value = next(
        (entry for entry in item.get("fields", []) if isinstance(entry, dict) and entry.get("name") == name),
        None,
    )
    if not isinstance(value, dict) or "offset" not in value:
        raise ValueError(f"{item.get('class')} 缺少字段 {name}")
    return value


def _optional_class(data: dict[str, Any], name: str) -> dict[str, Any] | None:
    classes = data.get("assemblies")
    if not isinstance(classes, list):
        return None
    item = next((entry for entry in classes if isinstance(entry, dict) and entry.get("class") == name), None)
    return item if isinstance(item, dict) and item.get("class_address") else None


def _optional_field(item: dict[str, Any], name: str) -> int:
    value = next(
        (entry for entry in item.get("fields", []) if isinstance(entry, dict) and entry.get("name") == name),
        None,
    )
    try:
        return int(_to_int(value["offset"])) if isinstance(value, dict) and "offset" in value else 0
    except (TypeError, ValueError):
        return 0


def layout_from_reflection(raw: str) -> MailLayout:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("邮件反射报告不是对象")
    item = _class(data, MAIL_ITEM_CLASS)
    component = _class(data, MAIL_COMPONENT_CLASS)
    main_scene = _class(data, MAIL_MAIN_SCENE_CLASS)
    items_field = _field(component, "<MailItems>k__BackingField")
    info = _optional_class(data, "MailItemInfo")
    return MailLayout(
        mail_item_class=_to_int(item["class_address"]),
        mail_component_class=_to_int(component["class_address"]),
        mail_main_scene_class=_to_int(main_scene["class_address"]),
        mail_id=_to_int(_field(item, "<MailId>k__BackingField")["offset"]),
        mail_state=_to_int(_field(item, "<MailState>k__BackingField")["offset"]),
        title=_to_int(_field(item, "<Title>k__BackingField")["offset"]),
        content=_to_int(_field(item, "<Content>k__BackingField")["offset"]),
        mail_items=_to_int(items_field["offset"]),
        main_scene_component=_to_int(_field(main_scene, "<MailComponent>k__BackingField")["offset"]),
        mail_items_type=str(items_field.get("type") or ""),
        mail_item_info=_optional_field(item, "<MailItemInfo>k__BackingField"),
        mail_info_class=_to_int(info["class_address"]) if info else 0,
        mail_info_money=_optional_field(info, "<Money>k__BackingField") if info else 0,
        mail_info_items=_optional_field(info, "<Items>k__BackingField") if info else 0,
    )


def _read(pm: Any, address: int, size: int) -> bytes | None:
    if address < 0x10000 or size <= 0:
        return None
    try:
        return bytes(pm.read_bytes(int(address), int(size)))
    except Exception:
        return None


def _read_ptr(pm: Any, address: int) -> int:
    raw = _read(pm, address, PTR_SIZE)
    return struct.unpack("<Q", raw)[0] if raw and len(raw) == PTR_SIZE else 0


def _read_i32(pm: Any, address: int) -> int | None:
    raw = _read(pm, address, 4)
    return struct.unpack("<i", raw)[0] if raw and len(raw) == 4 else None


def _read_i64(pm: Any, address: int) -> int | None:
    raw = _read(pm, address, 8)
    return struct.unpack("<q", raw)[0] if raw and len(raw) == 8 else None


def _read_managed_string(pm: Any, pointer: int) -> str:
    if pointer < 0x10000:
        return ""
    length = _read_i32(pm, pointer + 0x10)
    if length is None or not 0 <= length <= 256:
        return ""
    text = _read(pm, pointer + 0x14, length * 2)
    if text is None or len(text) != length * 2:
        return ""
    value = text.decode("utf-16le", errors="replace").strip()
    if any(ord(char) < 0x20 and char not in "\t\n\r" for char in value):
        return ""
    # The live client occasionally constructs managed strings by treating GBK
    # bytes as UTF-8.  Unity stores the resulting Unicode code points exactly,
    # so UTF-16 decoding above succeeds while the text is still unreadable
    # (for example ``\u02ae\u063c\u04bb`` instead of ``\u5341\u7ea7\u4e00``).
    # Repair only when decoding the UTF-8 byte sequence as GB18030 materially
    # increases the number of CJK characters; ordinary Chinese/ASCII strings
    # therefore remain unchanged.
    try:
        repaired = value.encode("utf-8").decode("gb18030")
    except UnicodeError:
        return value
    score = lambda item: sum("\u3400" <= char <= "\u9fff" for char in item)
    return repaired if score(repaired) > score(value) else value


def read_utf16_string(pm: Any, pointer: int) -> str:
    """直读 IL2CPP managed string（UTF-16LE），不做 gb18030 修复。

    游戏内的单位/NPC 名称本身就是正常 UTF-16LE；``_read_managed_string``
    的 GB18030“修复”会把正确中文二次解码成乱码（例如 仓吉 → 浠撳悏）。

    @author by zb
    """
    if pointer < 0x10000:
        return ""
    length = _read_i32(pm, pointer + 0x10)
    if length is None or not 0 <= length <= 256:
        return ""
    raw = _read(pm, pointer + 0x14, length * 2)
    if raw is None or len(raw) != length * 2:
        return ""
    value = raw.decode("utf-16le", errors="replace").strip()
    if any(ord(char) < 0x20 and char not in "\t\n\r" for char in value):
        return ""
    return value


def _mail_candidate(pm: Any, address: int, layout: MailLayout) -> MailItem | None:
    if _read_ptr(pm, address) != layout.mail_item_class:
        return None
    mail_id = _read_i64(pm, address + layout.mail_id)
    state = _read_i32(pm, address + layout.mail_state)
    # Server-generated mail ids use the full signed Int64 range; current
    # mailbox rows are around 1.94e18, so a decimal 1e18 heuristic rejects
    # valid live objects.
    # MailState is a small enum.  Keeping it bounded filters metadata and
    # unrelated objects that coincidentally contain the MailItem class pointer.
    if (
        mail_id is None
        or state is None
        or not 0 < mail_id <= 0x7FFF_FFFF_FFFF_FFFF
        or not 0 <= state <= 32
    ):
        return None
    title = _read_managed_string(pm, _read_ptr(pm, address + layout.title))
    content = _read_managed_string(pm, _read_ptr(pm, address + layout.content))
    if not title and not content:
        return None
    return MailItem(str(mail_id), title or content[:80] or "(无标题)", str(state), 0)


def _array_length(pm: Any, pointer: int) -> int:
    length = _read_i64(pm, pointer + 0x18)
    return int(length) if length is not None and 0 <= length <= 4096 else 0


def _container_mails(pm: Any, container: int, layout: MailLayout, limit: int) -> list[MailItem]:
    """Read the common IL2CPP List<T> and Dictionary<TKey, TValue> layouts."""
    if container < 0x10000:
        return []
    mails: dict[str, MailItem] = {}

    # Dictionary: _entries at +0x18, _count at +0x20.  For a 64-bit key the
    # value reference is at entry +0x10 and the normal entry stride is 24.
    entries = _read_ptr(pm, container + 0x18)
    count = _read_i32(pm, container + 0x20)
    length = _array_length(pm, entries)
    if entries and count is not None and 0 < count <= length <= 4096:
        for stride in (24, 32):
            for index in range(min(count, limit)):
                mail = _mail_candidate(pm, _read_ptr(pm, entries + 0x20 + index * stride + 0x10), layout)
                if mail is not None:
                    mails[mail.mail_id] = mail
            if mails:
                return list(mails.values())

    # List: _items at +0x10 and _size at +0x18; reference-array data starts
    # at +0x20.  Trying it after Dictionary is safe because every candidate is
    # independently class, id, and UTF-16 validated.
    items = _read_ptr(pm, container + 0x10)
    count = _read_i32(pm, container + 0x18)
    length = _array_length(pm, items)
    if items and count is not None and 0 < count <= length <= 4096:
        for index in range(min(count, limit)):
            mail = _mail_candidate(pm, _read_ptr(pm, items + 0x20 + index * PTR_SIZE), layout)
            if mail is not None:
                mails[mail.mail_id] = mail
    return list(mails.values())


def _private_writable_regions(
    pm: Any,
    *,
    deadline: float | None = None,
    start_address: int = 0,
) -> Iterable[tuple[int, int]]:
    try:
        import pymem.memory
    except ImportError as exc:
        raise RuntimeError("缺少 pymem，无法执行外部对象读取") from exc

    handle = pm.process_handle
    cursor = max(0, int(start_address))
    max_address = 0x0000800000000000
    writable = {0x04, 0x08, 0x40, 0x80}
    while cursor < max_address:
        if deadline is not None and time.monotonic() >= deadline:
            return
        try:
            mbi = pymem.memory.virtual_query(handle, cursor)
        except Exception:
            break
        base, size = int(mbi.BaseAddress), int(mbi.RegionSize)
        if size <= 0:
            break
        cursor = max(cursor + 0x1000, base + size)
        protection = int(mbi.Protect) & 0xFF
        if (
            int(mbi.State) == MEM_COMMIT
            and int(mbi.Type) == MEM_PRIVATE
            and protection in writable
            and size <= 256 * 1024 * 1024
        ):
            visible_base = max(base, int(start_address))
            visible_end = base + size
            if visible_end > visible_base:
                yield visible_base, visible_end - visible_base


def _find_objects(
    pm: Any,
    class_addresses: Iterable[int],
    *,
    max_bytes: int,
    deadline: float,
    start_address: int = 0,
    return_next: bool = False,
) -> tuple[dict[int, list[int]], int, bool] | tuple[dict[int, list[int]], int, bool, int]:
    needles = {address: struct.pack("<Q", address) for address in set(class_addresses) if address >= 0x10000}
    found = {address: [] for address in needles}
    scanned = 0
    next_address = max(0, int(start_address))
    for base, size in _private_writable_regions(
        pm,
        deadline=deadline,
        start_address=start_address,
    ):
        offset = 0
        overlap = b""
        while offset < size:
            if scanned >= max_bytes or time.monotonic() >= deadline:
                next_address = base + offset
                result = (found, scanned, True, next_address)
                return result if return_next else result[:3]
            chunk_size = min(1024 * 1024, size - offset, max_bytes - scanned)
            raw = _read(pm, base + offset, chunk_size)
            scanned += chunk_size
            if raw is None:
                offset += chunk_size
                overlap = b""
                continue
            data = overlap + raw
            data_base = base + offset - len(overlap)
            for address, needle in needles.items():
                start = 0
                while True:
                    index = data.find(needle, start)
                    if index < 0:
                        break
                    candidate = data_base + index
                    if candidate not in found[address]:
                        found[address].append(candidate)
                    start = index + PTR_SIZE
            overlap = data[-(PTR_SIZE - 1):]
            offset += chunk_size
    next_address = 0
    result = (found, scanned, time.monotonic() >= deadline, next_address)
    return result if return_next else result[:3]


def _readable_committed_regions(
    pm: Any,
    *,
    deadline: float | None = None,
    start_address: int = 0,
) -> Iterable[tuple[int, int]]:
    """枚举已提交且可读的内存区域（含 MEM_MAPPED/MEM_IMAGE，不限于私有可写）。

    ``_private_writable_regions`` 只覆盖 MEM_PRIVATE 可写区，会漏掉 il2cpp
    类描述符所在的 MEM_MAPPED 区；这里放开到所有可读区，供多 needle 单遍扫描使用。
    """
    try:
        import pymem.memory
    except ImportError as exc:
        raise RuntimeError("缺少 pymem，无法执行外部对象读取") from exc

    handle = pm.process_handle
    cursor = max(0, int(start_address))
    max_address = 0x0000800000000000
    # 与 pymem.pattern.scan_pattern_page 的允许集合完全一致，避免多扫
    # 模拟器客户机的 WRITECOPY 页面导致数十 GB 无效读取。
    readable = {0x02, 0x04, 0x10, 0x20, 0x40}
    while cursor < max_address:
        if deadline is not None and time.monotonic() >= deadline:
            return
        try:
            mbi = pymem.memory.virtual_query(handle, cursor)
        except Exception:
            break
        base, size = int(mbi.BaseAddress), int(mbi.RegionSize)
        if size <= 0:
            break
        cursor = max(cursor + 0x1000, base + size)
        protection = int(mbi.Protect) & 0xFF
        if (
            int(mbi.State) == MEM_COMMIT
            and protection in readable
            and not (protection & 0x100)  # PAGE_GUARD
        ):
            visible_base = max(base, int(start_address))
            visible_end = base + size
            if visible_end > visible_base:
                yield visible_base, visible_end - visible_base


def _scan_bytes_multi(
    pm: Any,
    needles: Iterable[bytes],
    *,
    deadline: float | None = None,
) -> dict[bytes, list[int]]:
    """单遍读取全部可读区，同时匹配多个二进制 needle，返回每个 needle 的命中地址。

    与逐 needle 调用 pattern_scan_all 相比，每个内存页只读取一次。多个 needle
    编译成单条零宽前视正则，在一次 regex 遍历中同时匹配（支持重叠命中）。
    """
    wanted = [bytes(n) for n in dict.fromkeys(needles) if n]
    results: dict[bytes, list[int]] = {n: [] for n in wanted}
    if not wanted:
        return results
    if len(wanted) == 1:
        single = wanted[0]
        overlap = len(single) - 1
        for base, size in _readable_committed_regions(pm, deadline=deadline):
            offset = 0
            previous = b""
            while offset < size:
                if deadline is not None and time.monotonic() >= deadline:
                    return results
                chunk_size = min(16 * 1024 * 1024, size - offset)
                raw = _read(pm, base + offset, chunk_size)
                if raw is None:
                    offset += chunk_size
                    previous = b""
                    continue
                data = previous + raw
                data_base = base + offset - len(previous)
                start = 0
                while True:
                    index = data.find(single, start)
                    if index < 0:
                        break
                    results[single].append(data_base + index)
                    start = index + max(1, len(single))
                previous = data[-overlap:] if overlap > 0 else b""
                offset += chunk_size
        return results

    alternatives = b"|".join(
        re.escape(n) for n in sorted(wanted, key=len, reverse=True)
    )
    pattern = re.compile(b"(?=(" + alternatives + b"))", re.DOTALL)
    overlap = max(len(n) for n in wanted) - 1
    for base, size in _readable_committed_regions(pm, deadline=deadline):
        offset = 0
        previous = b""
        while offset < size:
            if deadline is not None and time.monotonic() >= deadline:
                return results
            chunk_size = min(16 * 1024 * 1024, size - offset)
            raw = _read(pm, base + offset, chunk_size)
            if raw is None:
                offset += chunk_size
                previous = b""
                continue
            data = previous + raw
            data_base = base + offset - len(previous)
            for match in pattern.finditer(data):
                needle = match.group(1)
                results[needle].append(data_base + match.start())
            previous = data[-overlap:] if overlap > 0 else b""
            offset += chunk_size
    return results


# ── 类实例定位：热区优先 + 分片兜底 ──────────────────────────
# 已验证对象所在的内存区（按 PID 保存，最近使用优先）。IL2CPP 同类对象通常
# 聚在相同的堆段里，切图/重连后先扫这些热区（几十 MiB）即可完成定位。
HOT_REGION_LIMIT = 12
HOT_SCAN_MAX_BYTES = 64 * 1024 * 1024
HOT_SCAN_TIMEOUT_SECONDS = 2.0
# 热区落空才走分片兜底：单次最多 1 GiB，游标跨调用续扫，任何一次调用都
# 不会把目标进程内存一次性扫完；完整覆盖当前客户端约需 4 次。
FULL_SCAN_MAX_BYTES = 1024 * 1024 * 1024
FULL_SCAN_TIMEOUT_SECONDS = 5.0
# 整轮私有区都没命中时的最后兜底：按 1 GiB 分片扫全部可读区
# （含 MEM_MAPPED/IMAGE），同样用游标续扫，避免单次大扫描。
DEEP_SCAN_MAX_BYTES = 1024 * 1024 * 1024
DEEP_SCAN_TIMEOUT_SECONDS = 5.0

_HOT_REGIONS: dict[int, list[tuple[int, int]]] = {}
_FULL_SCAN_CURSOR: dict[tuple[int, int], int] = {}
_DEEP_SCAN_PENDING: set[tuple[int, int]] = set()
_DEEP_SCAN_CURSOR: dict[tuple[int, int], int] = {}


def remember_object(pm: Any, address: int) -> None:
    """记录已验证对象所在的内存区，供后续按需（热区）扫描优先命中。"""
    address = int(address)
    if address < 0x10000:
        return
    try:
        import pymem.memory
    except ImportError:
        return
    pid = int(getattr(pm, "process_id", 0) or 0)
    try:
        mbi = pymem.memory.virtual_query(pm.process_handle, address)
    except Exception:
        return
    base, size = int(mbi.BaseAddress), int(mbi.RegionSize)
    if size <= 0:
        return
    item = (base, size)
    regions = _HOT_REGIONS.setdefault(pid, [])
    if item in regions:
        regions.remove(item)
    regions.insert(0, item)
    del regions[HOT_REGION_LIMIT:]


def forget_hot_regions(pm: Any) -> None:
    """丢弃该进程的热区缓存，让下一次扫描从私有区重新开始。"""
    _HOT_REGIONS.pop(int(getattr(pm, "process_id", 0) or 0), None)


def _scan_regions(
    pm: Any,
    regions: Iterable[tuple[int, int]],
    needle: bytes,
    *,
    max_bytes: int,
    deadline: float,
) -> list[int]:
    """在指定内存区里按字节查找 needle，超出预算时返回已找到的候选。"""
    hits: list[int] = []
    seen: set[int] = set()
    scanned = 0
    for base, size in regions:
        if scanned >= max_bytes or time.monotonic() >= deadline:
            break
        window = min(int(size), max_bytes - scanned)
        offset = 0
        overlap = b""
        while offset < window:
            if time.monotonic() >= deadline:
                return hits
            chunk = min(1024 * 1024, window - offset)
            raw = _read(pm, base + offset, chunk)
            scanned += chunk
            if raw is None:
                offset += chunk
                overlap = b""
                continue
            data = overlap + raw
            data_base = base + offset - len(overlap)
            start = 0
            while True:
                index = data.find(needle, start)
                if index < 0:
                    break
                candidate = data_base + index
                if candidate not in seen:
                    seen.add(candidate)
                    hits.append(candidate)
                start = index + PTR_SIZE
            overlap = data[-(PTR_SIZE - 1):]
            offset += chunk
    return hits


def _scan_readable_slice(
    pm: Any,
    address: int,
    *,
    cursor: int,
    max_bytes: int,
    deadline: float,
) -> tuple[list[int], int]:
    """按可读区分片查找 8 字节指针值，返回 (命中, 下一次游标)。"""
    needle = struct.pack("<Q", int(address))
    hits: list[int] = []
    seen: set[int] = set()
    scanned = 0
    for base, size in _readable_committed_regions(pm, deadline=deadline, start_address=cursor):
        offset = 0
        overlap = b""
        while offset < size:
            if scanned >= max_bytes or time.monotonic() >= deadline:
                return hits, base + offset
            chunk = min(1024 * 1024, size - offset, max_bytes - scanned)
            raw = _read(pm, base + offset, chunk)
            scanned += chunk
            if raw is None:
                offset += chunk
                overlap = b""
                continue
            data = overlap + raw
            data_base = base + offset - len(overlap)
            start = 0
            while True:
                index = data.find(needle, start)
                if index < 0:
                    break
                candidate = data_base + index
                if candidate not in seen:
                    seen.add(candidate)
                    hits.append(candidate)
                start = index + PTR_SIZE
            overlap = data[-(PTR_SIZE - 1):]
            offset += chunk
    return hits, 0


def _class_instances(pm: Any, class_address: int, *, hot_only: bool = False, skip_hot: bool = False) -> list[int]:
    """Return candidate IL2CPP objects whose first word is ``class_address``.

    This is an external byte-pattern lookup, not a managed-heap enumeration.
    The caller must still validate every candidate before using it because class
    pointers may also occur in arbitrary native memory.

    按需扫描：先扫已验证对象所在的热区；``hot_only=True`` 时只扫热区。
    热区落空才用 1 GiB 分片兜底，游标跨调用续扫；分片走完一轮仍无结果时，
    下一次调用做一次全可读区兜底（含 MEM_MAPPED/IMAGE），防止结构性漏扫。
    """
    address = int(class_address)
    if address < 0x10000:
        return []
    pid = int(getattr(pm, "process_id", 0) or 0)
    needle = struct.pack("<Q", address)
    hits = [] if skip_hot else _scan_regions(
        pm,
        _HOT_REGIONS.get(pid, ()),
        needle,
        max_bytes=HOT_SCAN_MAX_BYTES,
        deadline=time.monotonic() + HOT_SCAN_TIMEOUT_SECONDS,
    )
    if hits or hot_only:
        return hits
    key = (pid, address)
    if key in _DEEP_SCAN_PENDING:
        hits, next_address = _scan_readable_slice(
            pm,
            address,
            cursor=_DEEP_SCAN_CURSOR.get(key, 0),
            max_bytes=DEEP_SCAN_MAX_BYTES,
            deadline=time.monotonic() + DEEP_SCAN_TIMEOUT_SECONDS,
        )
        if hits or not next_address:
            # 命中或整轮兜底扫完：都回到正常的私有区分片流程。
            _DEEP_SCAN_CURSOR.pop(key, None)
            _DEEP_SCAN_PENDING.discard(key)
        else:
            _DEEP_SCAN_CURSOR[key] = int(next_address)
        return hits
    found, _scanned, _timed_out, next_address = _find_objects(
        pm,
        (address,),
        max_bytes=FULL_SCAN_MAX_BYTES,
        deadline=time.monotonic() + FULL_SCAN_TIMEOUT_SECONDS,
        start_address=_FULL_SCAN_CURSOR.get(key, 0),
        return_next=True,
    )
    if next_address:
        _FULL_SCAN_CURSOR[key] = int(next_address)
    else:
        # 私有区分片走完一轮：下一次调用做全可读区兜底后再重新开始。
        _FULL_SCAN_CURSOR[key] = 0
        _DEEP_SCAN_PENDING.add(key)
    return [int(candidate) for candidate in found.get(address, [])]


def scan_in_progress(pm: Any, value: int) -> bool:
    """该指针值的私有区分片是否还有未扫完的部分。

    供调用方判断"分片还在推进"时先不要走更昂贵的类名发现兜底。
    """
    pid = int(getattr(pm, "process_id", 0) or 0)
    key = (pid, int(value))
    return key not in _DEEP_SCAN_PENDING and int(_FULL_SCAN_CURSOR.get(key, 0)) != 0


def read_live_mails(pm: Any, layout: MailLayout, *, max_mails: int = MAX_MAILS) -> MailReadResult:
    """Read mailbox content without target-process enumeration or invocation."""
    limit = max(1, min(int(max_mails), MAX_MAILS))

    # The active MailComponent has already materialized its List<MailItem>.
    # Locate those small, exact candidates first; bounded broad scans can miss
    # a valid component when its memory region happens to appear late in the
    # process address map.
    components: set[int] = set(_class_instances(pm, layout.mail_component_class))
    for scene in _class_instances(pm, layout.mail_main_scene_class):
        component = _read_ptr(pm, scene + layout.main_scene_component)
        if _read_ptr(pm, component) == layout.mail_component_class:
            components.add(component)
    mails: dict[str, MailItem] = {}
    for component in components:
        container = _read_ptr(pm, component + layout.mail_items)
        for mail in _container_mails(pm, container, layout, limit):
            mails[mail.mail_id] = mail
    if mails:
        return MailReadResult(
            sorted(mails.values(), key=lambda mail: int(mail.mail_id)),
            "MailComponent.MailItems (class-pointer)",
            0,
            False,
        )

    deadline = time.monotonic() + SCAN_TIMEOUT_SECONDS
    objects, scanned, timed_out = _find_objects(
        pm,
        (layout.mail_main_scene_class, layout.mail_component_class),
        max_bytes=MAX_SCAN_BYTES,
        deadline=deadline,
    )
    components: set[int] = set(objects.get(layout.mail_component_class, []))
    for scene in objects.get(layout.mail_main_scene_class, []):
        component = _read_ptr(pm, scene + layout.main_scene_component)
        if _read_ptr(pm, component) == layout.mail_component_class:
            components.add(component)
    mails: dict[str, MailItem] = {}
    for component in components:
        container = _read_ptr(pm, component + layout.mail_items)
        for mail in _container_mails(pm, container, layout, limit):
            mails[mail.mail_id] = mail
    if mails:
        return MailReadResult(sorted(mails.values(), key=lambda mail: int(mail.mail_id)), "MailComponent.MailItems", scanned, timed_out)

    # The mail screen might not be instantiated yet.  Use a bounded, external
    # fallback for loaded MailItem objects; never call GC APIs in the game.
    if not timed_out:
        fallback, extra_scanned, timed_out = _find_objects(
            pm,
            (layout.mail_item_class,),
            max_bytes=max(0, MAX_SCAN_BYTES - scanned),
            deadline=deadline,
        )
        scanned += extra_scanned
        for address in fallback.get(layout.mail_item_class, []):
            mail = _mail_candidate(pm, address, layout)
            if mail is not None:
                mails[mail.mail_id] = mail
                if len(mails) >= limit:
                    break
    return MailReadResult(
        sorted(mails.values(), key=lambda mail: int(mail.mail_id)),
        "MailItem fallback" if mails else "none",
        scanned,
        timed_out,
    )


def list_live_mails(pm: Any, layout: MailLayout, *, max_mails: int = MAX_MAILS) -> list[MailItem]:
    """Compatibility wrapper for callers only interested in mail rows."""
    return read_live_mails(pm, layout, max_mails=max_mails).mails


def find_mail_scene(pm: Any, layout: MailLayout) -> int:
    """Return the Scene owning the active MailComponent, or zero if absent."""
    for address in _class_instances(pm, layout.mail_component_class):
        if _container_mails(pm, _read_ptr(pm, address + layout.mail_items), layout, 1):
            scene = _read_ptr(pm, address + 0x38)  # Entity.scene, confirmed by live reflection.
            if scene >= 0x10000 and _read_ptr(pm, scene):
                return scene
    return 0
