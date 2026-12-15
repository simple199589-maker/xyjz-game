# -*- coding: utf-8 -*-
"""正式入口的本地密钥校验。

当前按用户要求固定为 ``888888``，只做本地占位，不连接授权服务器、
不落盘密钥、不写日志。后续接入正式授权时只替换本模块。
"""
from __future__ import annotations

FIXED_KEY = "888888"


def verify_key(raw: object) -> bool:
    """去除首尾空白后与固定密钥精确比较。"""
    if not isinstance(raw, str):
        return False
    return raw.strip() == FIXED_KEY


__all__ = ["FIXED_KEY", "verify_key"]
