# -*- coding: utf-8 -*-
"""Decode complete trading-buy messages from passively captured KCP datagrams.

This is an observation aid, not an authoritative purchase API. Fragmented,
truncated or malformed data is ignored; it must never be treated as a receipt.
"""

from __future__ import annotations

from dataclasses import dataclass
import struct
import time


BUY_REQUEST = 2_000_185
BUY_RESPONSE = 10_000_185


@dataclass(frozen=True)
class BuyMessage:
    rpc_id: int
    is_response: bool
    record_id: int = 0
    config_id: int = 0
    count: int = 0
    price: int = 0
    version: int = 0
    money_type: int = 0
    error_code: int = 0
    buy_count: int = 0


def _varint(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            raise ValueError('truncated varint')
        byte = data[pos]
        pos += 1
        if shift == 63 and byte > 1:
            raise ValueError('invalid varint')
        value |= (byte & 127) << shift
        if not byte & 128:
            return value, pos
    raise ValueError('invalid varint')


def _fields(data: bytes, scalar_fields: set[int]) -> dict[int, list[int]]:
    fields: dict[int, list[int]] = {}
    pos = 0
    while pos < len(data):
        tag, pos = _varint(data, pos)
        field, wire = tag >> 3, tag & 7
        if not field:
            raise ValueError('invalid protobuf field')
        if field in scalar_fields and wire != 0:
            raise ValueError('invalid scalar wire type')
        if wire == 0:
            value, pos = _varint(data, pos)
            fields.setdefault(field, []).append(value)
        elif wire == 2:
            size, pos = _varint(data, pos)
            pos += size
        elif wire == 1:
            pos += 8
        elif wire == 5:
            pos += 4
        else:
            raise ValueError('unsupported protobuf wire type')
        if pos > len(data):
            raise ValueError('truncated protobuf field')
    return fields


def _one(fields: dict[int, list[int]], field: int, default: int = 0) -> int:
    values = fields.get(field, [])
    if len(values) > 1:
        raise ValueError('duplicate scalar field')
    return values[0] if values else default


def decode_buy_datagram(payload: bytes, direction: str, *, truncated: bool = False) -> list[BuyMessage]:
    """Decode only whole, unfragmented KCP messages with the observed framing."""
    if truncated or direction not in ('send', 'recv') or len(payload) < 29:
        return []
    result: list[BuyMessage] = []
    pos = 5  # observed transport prefix
    try:
        while pos < len(payload):
            if len(payload) - pos < 24:
                raise ValueError('truncated KCP header')
            conv, cmd, fragment, _wnd, _ts, _sn, _una, size = struct.unpack_from('<IBBHIIII', payload, pos)
            pos += 24
            if size > len(payload) - pos:
                raise ValueError('truncated KCP segment')
            segment = payload[pos:pos + size]
            pos += size
            if cmd != 81 or fragment != 0 or len(segment) < 12:
                continue
            inner_conv, length, opcode = struct.unpack_from('<III', segment)
            if inner_conv != conv or length != len(segment) - 12:
                continue
            if (direction, opcode) not in (('send', BUY_REQUEST), ('recv', BUY_RESPONSE)):
                continue
            fields = _fields(segment[12:], {1, 2, 3, 4, 5, 6, 91} if opcode == BUY_REQUEST
                             else {2, 91, 92})
            rpc_id = _one(fields, 91)
            if rpc_id <= 0:
                continue
            if opcode == BUY_REQUEST:
                message = BuyMessage(rpc_id, False, record_id=_one(fields, 1),
                                     config_id=_one(fields, 2), count=_one(fields, 3),
                                     version=_one(fields, 4), price=_one(fields, 5),
                                     money_type=_one(fields, 6))
                if min(message.record_id, message.config_id, message.count, message.price) <= 0:
                    continue
            else:
                message = BuyMessage(rpc_id, True, error_code=_one(fields, 92), buy_count=_one(fields, 2))
            result.append(message)
    except (ValueError, struct.error):
        return []
    return result


class PurchaseCapture:
    """Temporarily own the bridge's single-consumer packet ring for one buy."""

    def __init__(self, bridge):
        self.bridge = bridge
        self.active = False

    def start(self):
        if self.bridge.packet_capture_status()['enabled']:
            raise RuntimeError('抓包缓冲区正在使用，无法确认购买回执')
        status = self.bridge.packet_capture_start()
        self.active = True
        if status['hook_status'] != 3 or not status['patch_count']:
            self.close()
            raise RuntimeError('购买回执监听未就绪')
        self.sequence = status['read_seq']
        self.dropped = status['dropped']

    def close(self):
        if self.active:
            self.active = False
            self.bridge.packet_capture_stop()

    def wait(self, *, record_id, config_id, count, version, price, money_type, timeout=5):
        request = None
        responses = {}
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            events, status = self.bridge.read_packet_events(limit=256)
            if status['dropped'] != self.dropped or not status['enabled']:
                raise RuntimeError('购买回执监听中断或丢包')
            for event in events:
                if event.sequence != self.sequence + 1:
                    raise RuntimeError('购买回执监听序列不连续')
                self.sequence = event.sequence
                if event.flags or event.return_value < 0:
                    continue
                for message in decode_buy_datagram(event.payload, event.direction,
                                                   truncated=event.captured_len < event.payload_len):
                    if message.is_response:
                        responses[(event.socket, message.rpc_id)] = message
                    elif (message.record_id, message.config_id, message.count, message.version,
                          message.price, message.money_type) == (record_id, config_id, count, version,
                                                                  price, money_type):
                        identity = (event.socket, message.rpc_id)
                        if request is not None and request != identity:
                            raise RuntimeError('出现多个相同购买请求，回执无法唯一关联')
                        request = identity
            if request is not None and request in responses:
                return request[1], responses[request]
            time.sleep(.02)
        raise TimeoutError('等待匹配购买回执超时')
