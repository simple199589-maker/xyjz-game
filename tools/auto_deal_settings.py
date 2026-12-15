# -*- coding: utf-8 -*-
"""自动交易（收货模式）设置：开关、定价表、最近成交记录。

文件：``runtime/reports/auto_deal_settings.json``，使用临时文件 + replace 原子写入，
面板和会话共用，避免进程退出丢配置。
"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

from common.paths import local_root

SETTINGS_PATH = (local_root(Path(__file__).resolve().parents[1]) / "runtime" / "reports"
                 / "auto_deal_settings.json")
MAX_DEALS = 50


def _empty() -> dict[str, Any]:
    return {"enabled": False, "prices": {}, "last_deals": []}


def load_settings() -> dict[str, Any]:
    """读取设置；文件缺失/损坏返回默认值。"""
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty()
    if not isinstance(data, dict):
        return _empty()
    prices: dict[str, float] = {}
    raw_prices = data.get("prices")
    if isinstance(raw_prices, dict):
        for key, value in raw_prices.items():
            name = str(key or "").strip()
            if not name or len(name) > 40:
                continue
            try:
                price = float(value)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(price) or price < 0:
                continue
            prices[name] = round(price, 1)
    deals = [row for row in data.get("last_deals") or []
             if isinstance(row, dict)][:MAX_DEALS]
    return {"enabled": bool(data.get("enabled")), "prices": prices,
            "last_deals": deals}


def save_settings(*, enabled: bool | None = None,
                  prices: dict[str, float] | None = None,
                  last_deals: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """只覆盖传入的字段，其余从文件读回来保留。"""
    current = load_settings()
    payload = {
        "enabled": current["enabled"] if enabled is None else bool(enabled),
        "prices": current["prices"] if prices is None else {
            str(name).strip(): round(float(price), 1)
            for name, price in (prices or {}).items()
            if str(name).strip()
        },
        "last_deals": (current["last_deals"] if last_deals is None
                       else list(last_deals)[:MAX_DEALS]),
    }
    try:
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(SETTINGS_PATH)
    except OSError:
        pass
    return payload


def append_deal(record: dict[str, Any]) -> dict[str, Any]:
    """把一笔成交插到最前面，最多保留 ``MAX_DEALS`` 条。"""
    row = dict(record)
    row.setdefault("at", time.strftime("%m-%d %H:%M"))
    current = load_settings()
    deals = [row] + list(current["last_deals"])
    return save_settings(last_deals=deals)
