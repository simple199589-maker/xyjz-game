"""Batch, correlate and decode read-only item detail queries."""
from __future__ import annotations

from dataclasses import dataclass
import time

from tools.trading_receipt_capture import _varint
from tools.trading_rpc_reassembly import KcpRpcReassembler

DETAIL_REQUEST = 2_000_187
DETAIL_RESPONSE = 10_000_187


class TradingPageMismatch(ValueError):
    """返回页码与请求不一致，不能将该结果用于购买。"""


def _trading_error_message(error: int) -> str:
    if error == 100094162:
        return "该场景禁止交易行操作，请切换到允许交易的场景"
    if error == 100094116:
        return "查询类型异常（错误码 100094116），请检查交易行查询条件和游戏连接状态"
    return f"错误码 {error}"


def _decode(data: bytes) -> dict[int, list[tuple[int, int | bytes]]]:
    result = {}
    pos = 0
    while pos < len(data):
        tag, pos = _varint(data, pos)
        field, wire = tag >> 3, tag & 7
        if not field:
            raise ValueError('无效协议字段')
        if wire == 0:
            value, pos = _varint(data, pos)
        elif wire == 2:
            size, pos = _varint(data, pos)
            if size > len(data) - pos:
                raise ValueError('协议数据不完整')
            value, pos = data[pos:pos + size], pos + size
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
            if size > len(data) - pos:
                raise ValueError('协议数据不完整')
            value, pos = data[pos:pos + size], pos + size
        else:
            raise ValueError('不支持的协议字段')
        result.setdefault(field, []).append((wire, value))
    return result


def _scalar(fields, field, default=0):
    values = fields.get(field, [])
    if not values:
        return default
    if len(values) != 1 or values[0][0] != 0:
        raise ValueError('协议数字字段不唯一或类型不匹配')
    return values[0][1]


def _bytes(fields, field):
    values = fields.get(field, [])
    if len(values) != 1 or values[0][0] != 2:
        raise ValueError('协议对象字段不唯一或类型不匹配')
    return values[0][1]


@dataclass(frozen=True)
class DetailRow:
    config_id: int
    name: str
    price: int
    count: int
    price_type: int


def parse_detail_response(body: bytes, *, config_id: int, name: str, money_type: int):
    fields = _decode(body)
    if _scalar(fields, 92) != 0:
        raise RuntimeError(f"商品明细查询失败：{_trading_error_message(_scalar(fields, 92))}")
    page, total = _scalar(fields, 1), _scalar(fields, 2)
    if page not in (0, 1) or total > 9999:
        raise ValueError('商品明细页码无效')
    rows = []
    for wire, data in fields.get(3, []):
        if wire != 2:
            raise ValueError('商品明细字段无效')
        item = _decode(data)
        item_msg = _decode(_bytes(item, 1))
        identity = _scalar(_decode(_bytes(item_msg, 3)), 1)
        price, currency = _scalar(item, 2), _scalar(item, 3)
        # Item.Count 是该挂单当前数量；TotalCount 可能是原始数量。
        count = _scalar(_decode(_bytes(item_msg, 4)), 1) if 4 in item_msg else _scalar(item, 5)
        if identity != config_id or currency != money_type or price <= 0 or count <= 0:
            raise ValueError('商品明细与请求不一致或数量价格无效')
        rows.append(DetailRow(identity, name, price, count, currency))
    return tuple(rows)


def query_details_batch(bridge, scene: int, requests: dict[tuple[int, int], str], *, timeout=5.0, should_stop=None):
    """Send up to 16 queries and retain only their own complete RPC responses."""
    if not requests or len(requests) > 16:
        raise ValueError('商品明细批量查询数量无效')
    if bridge.packet_capture_status()['enabled']:
        raise RuntimeError('抓包缓冲区正在使用')
    active = False
    try:
        status = bridge.packet_capture_start()
        active = True
        if status['hook_status'] != 3 or not status['patch_count']:
            raise RuntimeError('查询响应监听未就绪')
        dropped, seq = status['dropped'], status['read_seq']
        decoder = KcpRpcReassembler()
        identities, responses = {}, {}
        for config_id, currency in requests:
            if should_stop and should_stop():
                raise InterruptedError('商品明细查询已停止')
            bridge.trading_item_detail(scene_address=scene, config_id=config_id,
                                       money_type=currency, sort_type=4, page=1)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if should_stop and should_stop():
                raise InterruptedError('商品明细查询已停止')
            events, status = bridge.read_packet_events(limit=256)
            if not status['enabled'] or status['dropped'] != dropped:
                raise RuntimeError('商品明细监听中断或丢包')
            for event in events:
                if event.sequence != seq + 1:
                    raise RuntimeError('商品明细监听序列不连续')
                seq = event.sequence
                if event.flags or event.return_value < 0:
                    continue
                frames = decoder.feed(event.socket, event.direction, event.payload,
                                      truncated=event.captured_len < event.payload_len)
                for frame in frames:
                    if (frame.direction, frame.opcode) not in (('send', DETAIL_REQUEST), ('recv', DETAIL_RESPONSE)):
                        continue
                    fields = _decode(frame.body)
                    rpc = _scalar(fields, 91)
                    if rpc <= 0:
                        continue
                    key = (frame.socket, frame.conv, rpc)
                    if frame.direction == 'send':
                        identity = (_scalar(fields, 1), _scalar(fields, 2))
                        if identity in requests and _scalar(fields, 3) == 4 and _scalar(fields, 4) == 1:
                            if identity in identities.values() and identities.get(key) != identity:
                                raise RuntimeError('出现重复商品明细请求，无法唯一关联')
                            identities[key] = identity
                    else:
                        responses[key] = frame.body
            if len(identities) == len(requests) and all(key in responses for key in identities):
                return {identity: parse_detail_response(responses[key], config_id=identity[0],
                            money_type=identity[1], name=requests[identity])
                        for key, identity in identities.items()}
            time.sleep(.02)
        raise TimeoutError('并发商品明细查询响应超时')
    finally:
        if active:
            bridge.packet_capture_stop()


def parse_search_response(body: bytes, *, page: int, names: dict[int, str], properties: dict[int, str]):
    """Decode the search response without reading the game's shared result list."""
    from tools.trading_bank import TradingListing, TradingPage, trading_config_categories
    fields = _decode(body)
    error = _scalar(fields, 92)
    if error:
        raise RuntimeError(f"交易行查询失败：{_trading_error_message(error)}")
    response_page, total = _scalar(fields, 1), _scalar(fields, 2)
    # 游戏对无匹配结果返回 int32 -1（protobuf 可能编码为 10 字节）。
    if response_page in (0xffffffff, 0xffffffffffffffff):
        if total == 0 and not fields.get(3):
            return TradingPage(page=0, total_page=0, listings=(), component_address=0)
        raise ValueError("交易行空结果页码与商品数据不一致")
    # 服务端响应页码从 0 开始，请求页码和面板显示从 1 开始。
    if response_page != page - 1 or total > 9999:
        raise TradingPageMismatch(f"交易行查询页码无效：请求 {page}，返回 {response_page}，总页数 {total}")
    listings = []
    for wire, raw in fields.get(3, []):
        if wire != 2:
            raise ValueError("交易行商品数据无效")
        row = _decode(raw)
        item = _decode(_bytes(row, 1))
        config = _scalar(_decode(_bytes(item, 3)), 1)
        name = names.get(config, "")
        if not config:
            raise ValueError("交易行商品编号无效")
        name_resolved = bool(name)
        if not name_resolved:
            name = f"未知商品（编号 {config}）"
        total_count = _scalar(row, 5)
        count = _scalar(_decode(_bytes(item, 4)), 1) if 4 in item else total_count
        quality = _scalar(_decode(_bytes(item, 5)), 1) if 5 in item else 0
        attributes, readable, sealed = (), False, None
        if 7 in item:
            equip = _decode(_bytes(item, 7))
            # EquipMsg.GuiShu (14) 是 OpInt32；客户端将其赋给
            # UnblockingState，图标对状态 1、2 显示“封”。
            # proto3 会省略默认值 0：装备记录存在而字段 14 缺失时就是未封。
            sealed = False
            if 14 in equip:
                try:
                    seal_state = _scalar(_decode(_bytes(equip, 14)), 1)
                    if seal_state in (0, 1, 2, 3):
                        sealed = seal_state in (1, 2)
                    else:
                        sealed = None
                except ValueError:
                    sealed = None
            keys = []
            for key_wire, value in equip.get(1, []):
                if key_wire == 0:
                    keys.append(value)
                elif key_wire == 2:
                    pos = 0
                    while pos < len(value):
                        key, pos = _varint(value, pos)
                        keys.append(key)
                else:
                    raise ValueError("装备词条字段无效")
            attributes = tuple(properties.get(key // 10, "") for key in keys)
            readable = all(attributes)
            if not readable:
                attributes = tuple(name for name in attributes if name)
        category, subcategory = trading_config_categories().get(config, ("", ""))
        listings.append(TradingListing(config_id=config, name=name, quality=quality,
            price=_scalar(row, 2), count=count, total_count=total_count,
            record_id=_scalar(row, 7), state=_scalar(row, 8), expire_time=_scalar(row, 4),
            average_price=_scalar(row, 10), address=0, max_price=_scalar(row, 12),
            max_remain_time=_scalar(row, 13), attributes=attributes, attributes_readable=readable,
            version=_scalar(row, 6), price_type=_scalar(row, 3), name_resolved=name_resolved,
            category=category, subcategory=subcategory, sealed=sealed))
    return TradingPage(page=page if listings or total else 0, total_page=total,
                       listings=tuple(listings), component_address=0)


def trading_catalog():
    """Load the names of item and equipment property IDs from game configuration."""
    return _load_catalog()


from functools import lru_cache

@lru_cache(maxsize=1)
def _load_catalog():
    from common.paths import TRADING_CATALOG_FILES
    from tools.collection_points import _decode_msg, _entries
    from tools.guaji_items import _resolve_config_dir
    root = _resolve_config_dir(required=TRADING_CATALOG_FILES)
    result = []
    for filename in TRADING_CATALOG_FILES:
        values = {}
        for entry in _entries((root / filename).read_bytes()):
            decoded = {number: value for number, wire, value in _decode_msg(entry, 0, len(entry))
                       if (number == 1 and wire == 0) or (number == 5 and wire == 2)}
            if decoded.get(1) and isinstance(decoded.get(5), bytes):
                values[decoded[1]] = decoded[5].decode('utf-8')
        result.append(values)
    return tuple(result)
