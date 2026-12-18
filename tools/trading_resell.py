"""独立的交易行转卖规则、定价预览和持久化。"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from pathlib import Path
from typing import Any


_lock = threading.RLock()
_PERMISSION_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4)
MARKET_TAX_PERCENT = Decimal("10")
DEFAULT_MIN_LIST_COUNT = 10
_LOW_PRICE_CLUSTER_MAX_ROWS = 3
_LOW_PRICE_GAP_PERCENT = 50


class PendingListingConflict(RuntimeError):
    """Do not overwrite a pending listing or submit another request."""


@dataclass(frozen=True)
class ResellMarketQuote:
    lowest_price: int
    detail_count: int
    low_price_gap: tuple[int, int] | None = None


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
    min_list_count = parse_positive_int(raw.get("min_list_count", DEFAULT_MIN_LIST_COUNT), "起挂数量")
    price_ratio = _percentage(raw.get("price_ratio", 100), "最低挂单价比例") if price_mode == "market" else Decimal(100)
    fixed_price = parse_positive_int(raw.get("fixed_price", 1), "手动上架价格") if price_mode == "fixed" else 0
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
            try:
                item_id = int(str(pending.get("item_id")).strip())
            except (TypeError, ValueError) as exc:
                raise ValueError("待确认物品编号无效") from exc
            if not 1 <= item_id <= 0x7FFF_FFFF_FFFF_FFFF:
                raise ValueError("待确认物品编号无效")
            pending = {"item_id": item_id,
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
        "min_list_count": min_list_count,
        "target_count": target_count,
        "remaining_count": remaining,
        "pending_listing": pending,
    }


def load_rules(path: Path, *, strict: bool = False) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        if strict:
            raise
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


def _retry_permission(operation):
    for delay in _PERMISSION_RETRY_DELAYS:
        try:
            return operation()
        except PermissionError:
            time.sleep(delay)
    return operation()


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # A separate name per write prevents another process from truncating our temp file.
    temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
        _retry_permission(lambda: temporary.replace(path))
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass  # A locked temp file must not obscure the original write error.


def save_rules(path: Path, rules: list[dict[str, Any]]) -> None:
    payload = [normalize_rule(rule) for rule in rules]
    ids = [row["rule_id"] for row in payload]
    if len(set(ids)) != len(ids):
        raise ValueError("转卖规则编号重复")
    with _lock:
        try:
            current = _retry_permission(lambda: load_rules(path, strict=True))
        except FileNotFoundError:
            current = []
        pending_by_id = {row["rule_id"]: row["pending_listing"] for row in payload}
        if any(row["pending_listing"] and pending_by_id.get(row["rule_id"]) != row["pending_listing"]
               for row in current):
            raise PendingListingConflict("存在待确认上架记录，请核对后单独清除，不可覆盖配置")
        _write_json_atomic(path, payload)


def _load_rule_for_update(path: Path, rule_id: str):
    rules = _retry_permission(lambda: load_rules(path, strict=True))
    matches = [row for row in rules if row["rule_id"] == str(rule_id)]
    if len(matches) != 1:
        raise RuntimeError("无法保存上架进度：规则不存在或重复")
    return rules, matches[0]


def _set_rule_remaining(rule: dict[str, Any], remaining: int) -> None:
    value, target = int(remaining), rule["target_count"]
    if (target == -1 and value != -1) or (target != -1 and not 0 <= value <= target):
        raise ValueError("上架剩余数量超出目标范围")
    rule["remaining_count"] = value


def save_rule_remaining(path: Path, rule_id: str, remaining: int) -> None:
    with _lock:
        rules, rule = _load_rule_for_update(path, rule_id)
        _set_rule_remaining(rule, remaining)
        _write_json_atomic(path, [normalize_rule(row) for row in rules])


def save_pending_listing(path: Path, rule_id: str, pending: dict[str, Any] | None) -> None:
    with _lock:
        rules, rule = _load_rule_for_update(path, rule_id)
        if pending is not None and rule["pending_listing"] is not None:
            raise PendingListingConflict("已有待确认上架记录，禁止覆盖或再次派发")
        rule["pending_listing"] = pending
        _write_json_atomic(path, [normalize_rule(row) for row in rules])


def save_listing_confirmation(path: Path, rule_id: str, pending: dict[str, Any], remaining: int) -> None:
    """Commit the remaining quantity and clear the matching intent in one replace."""
    with _lock:
        rules, rule = _load_rule_for_update(path, rule_id)
        if rule["pending_listing"] != pending:
            raise PendingListingConflict("待确认上架记录已变化，无法保存确认结果")
        _set_rule_remaining(rule, remaining)
        rule["pending_listing"] = None
        _write_json_atomic(path, [normalize_rule(row) for row in rules])


def analyze_resell_market(rows: Any) -> ResellMarketQuote:
    """取明细最低价，并检查最便宜的几笔挂单后是否有明显断层。"""
    prices: list[int] = []
    for row in rows or ():
        raw = row.get("price") if isinstance(row, dict) else getattr(row, "price", 0)
        try:
            price = int(raw or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if price > 0:
            prices.append(price)
    if not prices:
        raise ValueError("明细中没有有效挂单价格")
    prices.sort()
    for index in range(min(_LOW_PRICE_CLUSTER_MAX_ROWS, len(prices) - 1)):
        lower, upper = prices[index], prices[index + 1]
        if (upper - lower) * 100 >= lower * _LOW_PRICE_GAP_PERCENT:
            return ResellMarketQuote(prices[0], len(prices), (lower, upper))
    return ResellMarketQuote(prices[0], len(prices))


def listing_price(rule: dict[str, Any], market_reference: int | None = None) -> int:
    rule = normalize_rule(rule)
    if rule["price_mode"] == "fixed":
        return rule["fixed_price"]
    if market_reference is None or int(market_reference) <= 0:
        raise ValueError("没有有效的明细参考价")
    amount = Decimal(int(market_reference)) * Decimal(str(rule["price_ratio"])) / Decimal(100)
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


def available_to_list(*, item_count: int, remaining_count: int, min_list_count: int = 1) -> int:
    count, remaining, minimum = int(item_count), int(remaining_count), int(min_list_count)
    if count < 0 or remaining < -1 or minimum <= 0:
        raise ValueError("背包数量、剩余目标或起挂数量无效")
    if remaining == 0:
        return 0
    quantity = count if remaining == -1 else min(count, remaining)
    return quantity if quantity >= minimum else 0


_SALE_ITEM_RE = re.compile(r"(?<!未)成功出售\s*(.+?)\s*[xX×]\s*(\d+)")
_SALE_MARK_RE = re.compile(r"(?<!未)成功出售")
_SALE_ITEM_COUNT_RE = re.compile(r"(\d+)\s*个交易行物品")
_SALE_TOTAL_RES = (
    re.compile(r"总共获得\s*(\d+)\s*九州通宝"),
    re.compile(r"总共获得\s*九州通宝\s*[xX×]?\s*(\d+)"),
)
_SALE_TAX_RES = (
    re.compile(r"收取交易税\s*(\d+)\s*九州通宝"),
    re.compile(r"收取交易税\s*九州通宝\s*[xX×]?\s*(\d+)"),
)
_MAIL_COLOR_RE = re.compile(r"\[/?color(?:=[^\]]*)?\]", re.IGNORECASE)


def _strip_mail_markup(text: str) -> str:
    return _MAIL_COLOR_RE.sub("", str(text or ""))


def _clean_sold_name(name: str) -> str:
    value = _strip_mail_markup(name).strip()
    while len(value) >= 2 and value.startswith("[") and value.endswith("]"):
        value = value[1:-1].strip()
    while len(value) >= 2 and value.startswith("【") and value.endswith("】"):
        value = value[1:-1].strip()
    return value


def parse_sale_mail(*, title: str, content: str, money: int = 0) -> dict[str, Any] | None:
    """解析交易行售出邮件，返回售出商品、订单金额、交易税和实际入账通宝。"""
    title = _strip_mail_markup(title).strip()
    content = _strip_mail_markup(content)
    has_sale_phrase = "出售成功" in title or bool(_SALE_MARK_RE.search(content))
    has_settlement = ("交易税" in content or "总共获得" in content) and "九州通宝" in content
    if not has_sale_phrase and not has_settlement:
        return None
    items = []
    for match in _SALE_ITEM_RE.finditer(content):
        name = _clean_sold_name(match.group(1))
        count = int(match.group(2))
        if name and count > 0:
            items.append({"name": name, "count": count})
    if not items:
        count_match = _SALE_ITEM_COUNT_RE.search(content)
        if count_match and int(count_match.group(1)) > 0:
            items.append({"name": "交易行物品", "count": int(count_match.group(1))})
    reported_net = sum(
        int(value) for pattern in _SALE_TOTAL_RES for value in pattern.findall(content))
    tax = sum(int(value) for pattern in _SALE_TAX_RES for value in pattern.findall(content))
    # 邮件里的金额和附件通宝都是扣税后的实际入账；原本订单金额 = 税后入账 + 交易税。
    credited = int(money or 0)
    if credited <= 0:
        credited = reported_net
    if credited <= 0 and tax <= 0:
        return None
    order_total = credited + tax
    return {
        "title": title,
        "items": items,
        "order_total": order_total,
        "tax": tax,
        "income": credited,
    }


def sales_stats_path(settings_path: Path) -> Path:
    return Path(settings_path).with_name("trading_resell_sales.json")


def _empty_sales_stats() -> dict[str, Any]:
    return {
        "processed_mail_ids": [],
        "sold_items": {},
        "item_count": 0,
        "income_total": 0,
        "order_total": 0,
        "tax_total": 0,
    }


def load_sales_stats(path: Path) -> dict[str, Any]:
    stats = _empty_sales_stats()
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return stats
    if not isinstance(raw, dict):
        return stats
    ids = raw.get("processed_mail_ids")
    if isinstance(ids, list):
        stats["processed_mail_ids"] = [str(value) for value in ids if value]
    sold = raw.get("sold_items")
    if isinstance(sold, dict):
        stats["sold_items"] = {str(name): int(count) for name, count in sold.items()
                               if int(count) > 0}
    for key in ("item_count", "income_total", "order_total", "tax_total"):
        try:
            stats[key] = max(0, int(raw.get(key) or 0))
        except (TypeError, ValueError):
            stats[key] = 0
    if stats["item_count"] > 0 and stats["income_total"] <= 0:
        return _empty_sales_stats()
    return stats


def _save_sales_stats(path: Path, stats: dict[str, Any]) -> None:
    with _lock:
        _write_json_atomic(Path(path), stats)


def reset_sales_stats(path: Path | None) -> dict[str, Any]:
    """清空售出统计；低吸高抛每次启动都从 0 开始统计。"""
    stats = _empty_sales_stats()
    if path is not None:
        _save_sales_stats(path, stats)
    return stats


def record_sale_mails(path: Path | None, details: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """从已领取邮件中解析新的售出记录并累计统计；同一邮件只统计一次。"""
    stats = load_sales_stats(path) if path is not None else _empty_sales_stats()
    processed = set(stats["processed_mail_ids"])
    new_ids: list[str] = []
    new_sold: dict[str, int] = {}
    new_records: list[dict[str, Any]] = []
    new_count = new_income = new_order = new_tax = 0
    for row in details:
        if int(row.get("state") or 0) != 4:
            continue
        mail_id = str(row.get("mail_id") or "").strip()
        if not mail_id or mail_id in processed:
            continue
        parsed = parse_sale_mail(
            title=str(row.get("title") or ""),
            content=str(row.get("content") or ""),
            money=int(row.get("money") or 0),
        )
        if parsed is None:
            continue
        processed.add(mail_id)
        new_ids.append(mail_id)
        record_income = int(parsed.get("income") or 0)
        record_order = int(parsed.get("order_total") or 0)
        record_tax = int(parsed.get("tax") or 0)
        new_income += record_income
        new_order += record_order
        new_tax += record_tax
        parsed_items = parsed.get("items") or [{"name": parsed.get("title") or "交易行商品", "count": 1}]
        record_items = []
        for sold in parsed_items:
            name = str(sold.get("name") or "").strip() or "交易行商品"
            count = int(sold.get("count") or 0)
            if count <= 0:
                continue
            record_items.append({"name": name, "count": count})
            new_sold[name] = new_sold.get(name, 0) + count
            new_count += count
            stats["sold_items"][name] = int(stats["sold_items"].get(name, 0)) + count
        new_records.append({
            "mail_id": int(row.get("mail_id") or 0),
            "title": str(parsed.get("title") or ""),
            "items": record_items,
            "income": record_income,
            "order_total": record_order,
            "tax": record_tax,
        })
    if not new_ids:
        return stats, None
    stats["processed_mail_ids"].extend(new_ids)
    stats["processed_mail_ids"] = stats["processed_mail_ids"][-2000:]
    stats["item_count"] = int(stats.get("item_count") or 0) + new_count
    stats["income_total"] = int(stats.get("income_total") or 0) + new_income
    stats["order_total"] = int(stats.get("order_total") or 0) + new_order
    stats["tax_total"] = int(stats.get("tax_total") or 0) + new_tax
    if path is not None:
        _save_sales_stats(path, stats)
    summary = {
        "sold_items": new_sold,
        "item_count": new_count,
        "income": new_income,
        "order_total": new_order,
        "tax": new_tax,
        "records": new_records,
    }
    return stats, summary
