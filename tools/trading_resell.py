"""独立的交易行转卖规则、定价预览和持久化。"""
from __future__ import annotations

import json
import threading
import uuid
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from pathlib import Path
from typing import Any


_lock = threading.RLock()
MARKET_TAX_PERCENT = Decimal("10")


def parse_positive_int(value: Any, label: str, *, allow_unlimited: bool = False) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}必须是整数") from exc
    if allow_unlimited and number == -1:
        return number
    if not 1 <= number <= 0x7FFFFFFF:
        raise ValueError(f"{label}必须大于 0")
    return number


def _percentage(value: Any, label: str, *, maximum: int = 500) -> Decimal:
    try:
        result = Decimal(str(value).strip().removesuffix("%").removesuffix("％"))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{label}请输入 1 到 {maximum} 之间的百分数") from exc
    if not result.is_finite() or not Decimal(1) <= result <= Decimal(maximum):
        raise ValueError(f"{label}须为 1 到 {maximum}%")
    return result


def normalize_rule(raw: dict[str, Any]) -> dict[str, Any]:
    kind = str(raw.get("kind") or "道具").strip()
    if kind != "道具":
        raise ValueError("低吸高抛暂只支持道具，不支持装备")
    name = str(raw.get("name") or raw.get("keyword") or "").strip()
    if not name:
        raise ValueError("请选择一个具体商品")
    config_id = parse_positive_int(raw.get("config_id"), "商品编号")
    price_mode = str(raw.get("price_mode") or "market").strip()
    if price_mode not in ("market", "fixed"):
        raise ValueError("上架价格模式无效")
    target_count = parse_positive_int(raw.get("target_count", -1), "上架数量", allow_unlimited=True)
    price_ratio = _percentage(raw.get("price_ratio", 100), "最低价比例") if price_mode == "market" else Decimal(100)
    fixed_price = parse_positive_int(raw.get("fixed_price", 1), "手动上架价格") if price_mode == "fixed" else 0
    cost_price = int(raw.get("cost_price", 0) or 0)
    if cost_price < 0 or cost_price > 0x7FFFFFFF:
        raise ValueError("成本单价无效")
    money_type = int(raw.get("money_type", 0) or 0)
    if not 0 <= money_type <= 0x7FFFFFFF:
        raise ValueError("商品货币类型无效")
    attributes: tuple[str, ...] = ()
    remaining = int(raw.get("remaining_count", target_count))
    if target_count == -1:
        remaining = -1
    elif not 0 <= remaining <= target_count:
        raise ValueError("剩余上架数量必须介于 0 和目标数量之间")
    pending = raw.get("pending_listing")
    if pending is not None:
        if not isinstance(pending, dict):
            raise ValueError("待确认上架记录无效")
        try:
            pending = {"item_id": parse_positive_int(pending.get("item_id"), "待确认物品编号"),
                       "count": parse_positive_int(pending.get("count"), "待确认数量"),
                       "price": parse_positive_int(pending.get("price"), "待确认价格")}
        except ValueError as exc:
            raise ValueError("待确认上架记录无效") from exc
    return {
        "rule_id": str(raw.get("rule_id") or uuid.uuid4().hex),
        "kind": "道具",
        "name": name,
        "config_id": config_id,
        "money_type": money_type,
        "attributes": attributes,
        "price_mode": price_mode,
        "price_ratio": float(price_ratio),
        "fixed_price": fixed_price,
        "cost_price": cost_price,
        "target_count": target_count,
        "remaining_count": remaining,
        "pending_listing": pending,
    }


def load_rules(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    rules = []
    for row in data:
        if isinstance(row, dict):
            try:
                rules.append(normalize_rule(row))
            except (TypeError, ValueError):
                continue
    return rules


def save_rules(path: Path, rules: list[dict[str, Any]]) -> None:
    payload = [normalize_rule(rule) for rule in rules]
    ids = [row["rule_id"] for row in payload]
    if len(set(ids)) != len(ids):
        raise ValueError("转卖规则编号重复")
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)


def save_rule_remaining(path: Path, rule_id: str, remaining: int) -> None:
    with _lock:
        rules = load_rules(path)
        matches = [row for row in rules if row["rule_id"] == str(rule_id)]
        if len(matches) != 1:
            raise RuntimeError("无法保存上架进度：规则不存在或重复")
        value = int(remaining)
        target = int(matches[0]["target_count"])
        if (target == -1 and value != -1) or (target != -1 and not 0 <= value <= target):
            raise ValueError("上架剩余数量超出目标范围")
        matches[0]["remaining_count"] = value
        save_rules(path, rules)


def save_pending_listing(path: Path, rule_id: str, pending: dict[str, Any] | None) -> None:
    with _lock:
        rules = load_rules(path)
        matches = [row for row in rules if row["rule_id"] == str(rule_id)]
        if len(matches) != 1:
            raise RuntimeError("无法保存待确认上架：规则不存在或重复")
        matches[0]["pending_listing"] = pending
        save_rules(path, rules)


def listing_price(rule: dict[str, Any], market_lowest: int | None = None) -> int:
    rule = normalize_rule(rule)
    if rule["price_mode"] == "fixed":
        return rule["fixed_price"]
    if market_lowest is None or int(market_lowest) <= 0:
        raise ValueError("没有有效的当前最低挂单价")
    amount = Decimal(int(market_lowest)) * Decimal(str(rule["price_ratio"])) / Decimal(100)
    price = int(amount.to_integral_value(rounding=ROUND_FLOOR))
    if not 1 <= price <= 0x7FFFFFFF:
        raise ValueError("计算出的上架价格无效")
    return price


def profit_preview(*, ask_price: int, cost_price: int, tax_percent: Any = MARKET_TAX_PERCENT) -> dict[str, Any]:
    ask, cost = int(ask_price), int(cost_price)
    tax = _percentage(tax_percent, "交易税比例", maximum=100)
    if ask <= 0 or cost < 0:
        raise ValueError("售价或成本无效")
    net = int((Decimal(ask) * (Decimal(100) - tax) / Decimal(100)).to_integral_value(rounding=ROUND_FLOOR))
    profit = net - cost if cost else None
    margin = (Decimal(profit) * Decimal(100) / Decimal(cost)) if cost else None
    return {"ask_price": ask, "tax_percent": float(tax), "net_after_tax": net,
            "cost_price": cost, "profit_per_unit": profit,
            "profit_percent": float(margin) if margin is not None else None}


def available_to_list(*, item_count: int, remaining_count: int) -> int:
    count, remaining = int(item_count), int(remaining_count)
    if count < 0 or remaining < -1:
        raise ValueError("背包数量或剩余目标无效")
    if remaining == 0:
        return 0
    return count if remaining == -1 else min(count, remaining)
