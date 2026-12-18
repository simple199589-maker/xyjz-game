"""扫货规则校验与本地持久化。"""
from __future__ import annotations

import json
import math
import re
import statistics
import threading
import uuid
import time
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any



DEFAULT_SWEEP_LANE_GAP = 0.3
DEFAULT_SWEEP_PROFIT_RATIO = 80.0
DEFAULT_SWEEP_PRICE_SYNC_MINUTES = 1.0
_settings_lock = threading.RLock()


def equipment_grade(name: str) -> int | None:
    """从游戏配置名称的品级前缀读取品级；无法识别时不得当作符合条件。"""
    match = re.match(r"^【([壹贰叁肆伍陆柒捌玖一二三四五六七八九1-9])品】", str(name or "").strip())
    if not match:
        return None
    ch = match.group(1)
    for chars in ("壹贰叁肆伍陆柒捌玖", "一二三四五六七八九", "123456789"):
        if ch in chars:
            return chars.index(ch) + 1
    return None


def _multi_text(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        values = value.replace("，", ",").split(",")
    else:
        values = value or ()
    return tuple(dict.fromkeys(str(item).strip() for item in values if str(item).strip()))


def parse_sweep_interval(value: str) -> tuple[float, float]:
    text = str(value).strip()
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(?:-([0-9]+(?:\.[0-9]+)?))?", text)
    if not match:
        raise ValueError("扫货间隔请输入秒数，或范围如 0.5-1")
    low = float(match.group(1))
    high = float(match.group(2) or match.group(1))
    if not 0.1 <= low <= high <= 86400:
        raise ValueError("扫货间隔须为 0.1 到 86400 秒，范围起点不能大于终点")
    return low, high


def parse_sweep_lane_gap(value: str | float) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        gap = value
    else:
        text = str(value).strip()
        if not re.fullmatch(r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)", text):
            raise ValueError("组内串行间隔请输入一个秒数，例如 0.3")
        gap = float(text)
    if not 0 <= gap <= 86400:
        raise ValueError("组内串行间隔须为 0 到 86400 秒")
    return float(gap)


def _load_sweep_options(path: Path) -> dict:
    try:
        options = json.loads(path.read_text(encoding="utf-8"))
        return options if isinstance(options, dict) else {}
    except (OSError, ValueError):
        return {}


def load_sweep_interval(path: Path) -> str:
    value = str(_load_sweep_options(path).get("interval", "1-2"))
    try:
        parse_sweep_interval(value)
        return value
    except ValueError:
        return "1-2"


def load_sweep_lane_gap(path: Path) -> str:
    try:
        gap = parse_sweep_lane_gap(_load_sweep_options(path).get("lane_gap", DEFAULT_SWEEP_LANE_GAP))
    except ValueError:
        gap = DEFAULT_SWEEP_LANE_GAP
    return format(Decimal(str(gap)).normalize(), "f")


MAX_PURCHASE_WORKERS = 100
KEYWORD_ITEM_MODE = "关键词道具"


def parse_bid_lanes(value: object) -> int:
    """0、1 或非整数沿用排队模式；在途上限不超过购买线程池容量。"""
    if type(value) is int:
        return min(MAX_PURCHASE_WORKERS, max(0, value))
    text = str(value).strip()
    if not re.fullmatch(r'[0-9]+', text):
        return 0
    digits = text.lstrip('0') or '0'
    return MAX_PURCHASE_WORKERS if len(digits) > 3 else min(MAX_PURCHASE_WORKERS, int(digits))


def load_bid_lanes(path: Path) -> int:
    options = _load_sweep_options(path)
    legacy = 2 if options.get('parallel_bids') is True else 0
    return parse_bid_lanes(options.get('bid_lanes', legacy))


def load_sweep_profit_ratio(path: Path) -> str:
    try:
        ratio = parse_profit_ratio(_load_sweep_options(path).get('profit_ratio', DEFAULT_SWEEP_PROFIT_RATIO))
    except ValueError:
        ratio = DEFAULT_SWEEP_PROFIT_RATIO
    return format(ratio, '.15g')


def parse_sweep_price_sync_minutes(value: str | float) -> float:
    text = str(value).strip()
    if not re.fullmatch(r'(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)', text):
        raise ValueError('价格同步间隔请输入分钟数，例如 1 或 0.5')
    minutes = float(text)
    if not 0 < minutes <= 1440:
        raise ValueError('价格同步间隔须大于 0 且不超过 1440 分钟')
    return minutes


def load_sweep_price_sync_minutes(path: Path) -> str:
    try:
        minutes = parse_sweep_price_sync_minutes(
            _load_sweep_options(path).get('price_sync_minutes', DEFAULT_SWEEP_PRICE_SYNC_MINUTES))
    except ValueError:
        minutes = DEFAULT_SWEEP_PRICE_SYNC_MINUTES
    return format(minutes, '.15g')


def save_sweep_interval(path: Path, value: str, *, lane_gap: str | float | None = None,
                        profit_ratio: str | float | None = None,
                        price_sync_minutes: str | float | None = None, bid_lanes: str | int | None = None) -> None:
    low, high = parse_sweep_interval(value)
    value = format(low, '.15g') if low == high else f"{low:.15g}-{high:.15g}"
    gap = parse_sweep_lane_gap(lane_gap) if lane_gap is not None else None
    ratio = parse_profit_ratio(profit_ratio) if profit_ratio is not None else None
    sync_minutes = parse_sweep_price_sync_minutes(price_sync_minutes) if price_sync_minutes is not None else None
    with _settings_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        options = _load_sweep_options(path)
        options["interval"] = value
        if gap is not None:
            options["lane_gap"] = gap
        if ratio is not None:
            options['profit_ratio'] = ratio
        if sync_minutes is not None:
            options['price_sync_minutes'] = sync_minutes
        if bid_lanes is not None:
            options['bid_lanes'] = parse_bid_lanes(bid_lanes)
            options.pop('parallel_bids', None)
        options.pop("rate_threshold", None)
        temporary.write_text(json.dumps(options, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)


class SweepStatusLogger:
    """状态变化立即记录，未变化状态每分钟记录一次。"""

    def __init__(self, emit, *, interval=60.0, clock=time.monotonic):
        self._emit = emit
        self._interval = interval
        self._clock = clock
        self._last = {}

    def log(self, key, state, message):
        now = self._clock()
        previous = self._last.get(key)
        if previous is None or previous[0] != state or now - previous[1] >= self._interval:
            self._last[key] = (state, now)
            self._emit(message)


def remaining_after_item_purchase(remaining: int, requested: int, bought: int) -> int:
    """只按已确认的成交数量扣减目标；异常回执交由调用方暂停处理。"""
    remaining, requested, bought = int(remaining), int(requested), int(bought)
    if remaining != -1 and remaining <= 0:
        raise ValueError("剩余采购数量无效")
    if requested <= 0 or bought < 0 or bought > requested:
        raise ValueError("购买回执数量无效，请核对交易记录")
    if remaining != -1 and requested > remaining:
        raise ValueError("购买请求超过剩余目标，请核对交易记录")
    return -1 if remaining == -1 else remaining - bought


def find_item_aggregate(client: Any, rule: dict, *, should_stop=None, before_query=None):
    """按商品编号和货币核对汇总记录；必要时检查名称搜索的后续页。"""
    name = rule['keyword'].strip()
    keywords = [name]
    if '·' in name and name.split('·', 1)[0].strip():
        keywords.append(name.split('·', 1)[0].strip())
    for keyword in keywords:
        page_number = 1
        while page_number <= 100:
            if should_stop and should_stop():
                raise InterruptedError('扫货已停止')
            if before_query is not None:
                before_query()
            page = client.search(keyword=keyword, is_equip=False, page=page_number,
                                 sort_type=4, should_stop=should_stop)
            matches = [row for row in page.listings
                       if row.config_id == rule['config_id']
                       and row.price_type == rule['money_type']
                       and row.name.strip() == name and getattr(row, 'name_resolved', True)]
            if len(matches) > 1:
                raise ValueError('商品汇总记录不唯一')
            if matches:
                return matches[0]
            total = int(getattr(page, 'total_page', 1) or 1)
            if page_number >= total:
                break
            page_number += 1
        else:
            raise ValueError('商品汇总页数过多')
    return None


def plan_item_purchase(rows: Any, *, config_id: int, name: str,
                       price_limit: int, remaining: int, min_available: int = 1) -> tuple[int, int] | None:
    """按明细中的合格数量规划一次购买；调用方负责确认明细完整且新鲜。"""
    config_id, price_limit, remaining, min_available = map(int, (config_id, price_limit, remaining, min_available))
    name = str(name).strip()
    if config_id <= 0 or not name or price_limit <= 0 or min_available <= 0 or (remaining != -1 and remaining <= 0):
        raise ValueError("商品、价格上限或剩余采购数量无效")
    available = 0
    for row in rows:
        if int(row.config_id) != config_id or str(row.name or "").strip() != name:
            raise ValueError("商品明细与选定商品不一致，已停止购买")
        price, count = int(row.price), int(row.count)
        if price <= 0 or count <= 0:
            raise ValueError("商品明细的价格或数量无效，已停止购买")
        if price <= price_limit:
            available += count
    if available < min_available:
        return None
    quantity = min(available, remaining) if remaining != -1 else available
    return min(quantity, 0x7fffffff), price_limit


def parse_profit_ratio(value: Any) -> float:
    try:
        ratio = Decimal(str(value).strip().removesuffix('%').removesuffix('％'))
    except InvalidOperation as exc:
        raise ValueError('利润比请输入大于 0 且不超过 100 的百分数，例如 50') from exc
    if not ratio.is_finite() or not 0 < ratio <= 100:
        raise ValueError('利润比须大于 0 且不超过 100')
    return float(ratio)


def rule_profit_ratio(value: Any) -> float | None:
    """None is inheritance; numeric values, including 100, are explicit overrides."""
    if value is None or (isinstance(value, str) and value.strip() in ('', '跟随统一')):
        return None
    return parse_profit_ratio(value)


@lru_cache(maxsize=1)
def _item_price_floors() -> dict[int, int]:
    """ItemConfigData 第 35 字段是挂卖窗口使用的 PriceFloor（万分比）。"""
    from tools.guaji_items import _decode_records, _resolve_config_dir

    path = _resolve_config_dir() / 'ItemConfigData.bytes'
    result = {}
    for record in _decode_records(path):
        fields = record['ints']
        if fields.get(1) and 0 < fields.get(35, 0) <= 10000:
            result[fields[1]] = fields[35]
    return result


def minimum_listing_price(config_id: int, average: int) -> int:
    """按挂卖窗口的动态指导价取整，不是交易行查询的最低挂单价。"""
    if not 0 < average <= 0x7fffffff:
        raise ValueError('未找到匹配商品或有效均价，无法计算挂卖指导价')
    # 旧版本配置目录可能没有该商品的字段，保持兼容并以均价作为保守底价。
    factor = _item_price_floors().get(config_id, 10000)
    return max(1, average * factor // 10000)


def item_sync_price(
    rule: dict[str, Any], listing: Any, *, default_profit_ratio: Any = DEFAULT_SWEEP_PROFIT_RATIO,
) -> tuple[int, str]:
    """按当前最低挂单价计算利润比，用游戏挂卖指导价托底。"""
    if rule.get('price_mode') == 'fixed':
        price = int(rule['price_limit'])
        return price, f'固定价格（手填），保持单价上限 {price}，不参与价格同步'
    average = int(getattr(listing, 'average_price', 0) or 0)
    market_lowest = int(getattr(listing, 'price', 0) or 0)
    override = rule_profit_ratio(rule.get('profit_ratio'))
    ratio = parse_profit_ratio(default_profit_ratio) if override is None else override
    guide = minimum_listing_price(int(rule['config_id']), average)
    valid_market_lowest = 0 < market_lowest <= 0x7fffffff
    if ratio == 100:
        target = guide
        pricing = '直接按游戏挂卖指导价'
    else:
        if not valid_market_lowest:
            raise ValueError('未找到有效的当前最低挂单价，无法按利润比同步')
        purchase_ratio = Decimal(100) - Decimal(str(ratio))
        candidate = int(Decimal(market_lowest) * purchase_ratio / 100)
        target = max(guide, candidate)
        pricing = f'采购比例 {purchase_ratio.normalize():f}%，按最低挂单价算得 {candidate}'
        if candidate < guide:
            pricing += '，使用挂卖指导价托底'
    old = int(rule['price_limit'])
    if target > old:
        change = f'上调至 {target}（+{target - old}）'
    elif target < old:
        change = f'下调至 {target}（{target - old}）'
    else:
        change = f'保持 {old}'
    source = '统一设置' if override is None else '单品设置'
    market_text = str(market_lowest) if valid_market_lowest else '无'
    return target, (f'原价 {old}，交易行均价 {average}，当前最低挂单价 {market_text}，'
                    f'挂卖指导价 {guide}，利润比 {ratio:g}%，{pricing}，{change}（{source}）')


def detect_price_ladder_warning(
    rows: Any, *, price_limit: int, page_size: int = 10, min_levels: int = 5,
) -> dict[str, Any] | None:
    """识别第一页价格过密且接近采购上限的情况。

    绝对价差会随价格规模增长，因此紧凑度使用一个随价格平方根增长的
    容差。这样低价的 ``50、54、56、60、70`` 会被拦截，而
    ``5000、5100、5200、5400`` 不会因为绝对差值较大被误报。存在明显
    大台阶时直接放行，例如 ``50、54、56、120、500``。
    """
    try:
        limit = int(price_limit)
        page_size = int(page_size)
        min_levels = int(min_levels)
    except (TypeError, ValueError):
        return None
    if limit <= 0 or page_size <= 0 or min_levels < 2:
        return None
    prices: list[int] = []
    for row in rows or ():
        try:
            raw_price = row.get('price', 0) if isinstance(row, dict) else getattr(row, 'price', 0)
            price = int(raw_price)
        except (TypeError, ValueError):
            continue
        if price > 0:
            prices.append(price)
    prices = sorted(prices)[:page_size]
    if len(prices) < min_levels:
        return None
    median = float(statistics.median(prices))
    # 小额商品至少允许 20 金币的自然波动，价格越高允许的跨度按平方根增长。
    allowed_spread = max(20.0, math.sqrt(max(1.0, median)) * 3.0)
    spread = float(prices[-1] - prices[0])
    gaps = [(current - previous) / max(previous, 1)
            for previous, current in zip(prices, prices[1:])]
    # 采购价附近才有利润被压平的风险。小额商品给出最低绝对缓冲，
    # 避免 32 对 50 这类价格因整数档位被误判为完全脱离采购价。
    proximity_limit = limit + max(20.0, limit * 0.75)
    if median > proximity_limit or spread > allowed_spread:
        return None
    if any(gap >= 0.50 for gap in gaps):
        return None
    return {
        'prices': tuple(prices),
        'median': int(round(median)),
        'spread': int(round(spread)),
        'allowed_spread': int(math.floor(allowed_spread)),
        'price_limit': limit,
        'proximity_limit': int(math.floor(proximity_limit)),
    }


def normalize_rule(raw: dict[str, Any]) -> dict[str, Any]:
    kind = str(raw.get("kind") or "道具").strip()
    if kind not in ("道具", "装备"):
        raise ValueError("扫货类型必须是道具或装备")
    mode = str(raw.get("mode") or "扫货")
    if mode not in ("扫货", "出价", KEYWORD_ITEM_MODE) or (mode != "扫货" and kind != "道具"):
        raise ValueError("出价和关键词道具模式仅支持道具")
    search_keyword = str(raw.get("search_keyword") or "").strip() if mode == KEYWORD_ITEM_MODE else ""
    if mode == KEYWORD_ITEM_MODE and not 1 <= len(search_keyword.encode("utf-8")) <= 191:
        raise ValueError("请填写有效的汇总页搜索关键词（最多 191 字节）")
    keyword = str(raw.get("keyword") or "").strip()
    attribute = str(raw.get("attribute") or "").strip() if kind == "装备" else ""
    if not keyword and not attribute:
        raise ValueError("名称和装备词条至少填写一项")
    if len((keyword + ("\n" + attribute if attribute else "")).encode("utf-8")) > 191:
        raise ValueError("名称和词条合计不能超过 191 字节")
    labels = raw.get("labels") or ("全部", "全部", "全部")
    if not isinstance(labels, (list, tuple)) or len(labels) != 3:
        raise ValueError("交易行分类条件无效")
    labels = tuple(str(value or "全部").strip() or "全部" for value in labels)
    grades_raw = raw.get("grades") or ()
    if isinstance(grades_raw, str):
        grades_raw = grades_raw.replace("，", ",").split(",")
    grades = tuple(dict.fromkeys(str(value).strip() for value in grades_raw if str(value).strip()))
    if kind != "装备":
        grades = ()
    price_mode = str(raw.get('price_mode') or 'profit') if kind == '道具' and mode != KEYWORD_ITEM_MODE else 'fixed'
    if price_mode not in ('profit', 'fixed'):
        raise ValueError('价格模式必须是利润比同步或固定价格')
    profit_ratio = rule_profit_ratio(raw.get('profit_ratio')) if price_mode == 'profit' else None
    try:
        bid_count = int(raw.get("bid_count", 1))
        quality = int(raw.get("quality", 0))
        price_limit = int(raw.get("price_limit"))
        target_count = int(raw.get("target_count"))
        config_id = int(raw.get("config_id") or 0) if kind == "道具" else 0
        money_type = int(raw["money_type"]) if kind == "道具" and raw.get("money_type") is not None else None
        min_available = int(raw.get("min_available", 1)) if kind == "道具" else 1
        min_grade = int(raw.get("min_grade", 0)) if kind == "装备" else 0
        min_quality = int(raw.get("min_quality", 0)) if kind == "装备" else 0
        buy_professions = _multi_text(raw.get("buy_professions")) if kind == "装备" else ()
        exclude_professions = _multi_text(raw.get("exclude_professions")) if kind == "装备" else ()
        remaining_count = int(raw.get("remaining_count", target_count))
    except (TypeError, ValueError) as exc:
        raise ValueError("商品编号、品质、价格上限和采购数量必须是整数") from exc
    if config_id < 0 or config_id > 0x7fffffff:
        raise ValueError("商品编号无效")
    if money_type is not None and not 0 <= money_type <= 0x7fffffff:
        raise ValueError("商品货币类型无效")
    if mode == KEYWORD_ITEM_MODE and (config_id == 0 or money_type is None):
        raise ValueError("请在道具查询结果中选定商品和货币")
    if not 0 <= quality <= 10:
        raise ValueError("品质必须在全部或 1 到 10 之间")
    if not 0 <= min_grade <= 9 or not 0 <= min_quality <= 10:
        raise ValueError("最低品级或最低品质无效")
    if quality and min_quality:
        raise ValueError("精确品质与最低品质只能选择一项")
    if set(buy_professions) & set(exclude_professions):
        raise ValueError("只买职业与排除职业不能有重复项")
    if not 1 <= price_limit <= 0x7FFFFFFF:
        raise ValueError("单价上限必须是正整数")
    if target_count != -1 and not 1 <= target_count <= 0x7FFFFFFF:
        raise ValueError("采购数量必须是正整数，或 -1 表示不限")
    if (target_count == -1 and remaining_count != -1) or (target_count != -1 and not 0 <= remaining_count <= target_count):
        raise ValueError("剩余采购数量必须在 0 到目标数量之间；不限数量时为 -1")
    if not 1 <= bid_count <= 0x7FFFFFFF:
        raise ValueError("每次出价数量必须是正整数")
    if not 1 <= min_available <= 0x7FFFFFFF:
        raise ValueError("最少起购数量必须是正整数")
    return {
        "rule_id": str(raw.get("rule_id") or uuid.uuid4().hex),
        "remaining_count": remaining_count,
        "kind": kind,
        "mode": mode,
        **({"search_keyword": search_keyword} if mode == KEYWORD_ITEM_MODE else {}),
        "bid_count": bid_count,
        "keyword": keyword,
        "attribute": attribute,
        "labels": labels,
        "grades": grades,
        "quality": quality,
        "min_grade": min_grade,
        "min_quality": min_quality,
        "buy_professions": buy_professions,
        "exclude_professions": exclude_professions,
        "price_limit": price_limit,
        "price_mode": price_mode,
        "profit_ratio": profit_ratio,
        "target_count": target_count,
        "config_id": config_id,
        "money_type": money_type,
        "min_available": min_available,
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


def save_rules(path: Path, rules: list[dict[str, Any]], *, preserve_progress: bool = False) -> None:
    with _settings_lock:
        payload = [normalize_rule(rule) for rule in rules]
        if len({rule["rule_id"] for rule in payload}) != len(payload):
            raise ValueError("扫货规则编号重复")
        if preserve_progress:
            previous = {rule["rule_id"]: rule for rule in load_rules(path)}
            for rule in payload:
                old = previous.get(rule["rule_id"])
                if old and old["target_count"] == rule["target_count"]:
                    rule["remaining_count"] = old["remaining_count"]
                if old:
                    rule["price_limit"] = old["price_limit"]
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)


def save_rule_progress(path: Path, rule_id: str, remaining: int) -> None:
    with _settings_lock:
        rules = load_rules(path)
        matches = [rule for rule in rules if rule["rule_id"] == rule_id]
        if len(matches) != 1:
            raise RuntimeError("无法保存扫货进度：规则不存在或重复，扫货已停止")
        matches[0]["remaining_count"] = remaining
        save_rules(path, rules)


def save_rule_price(path: Path, rule_id: str, price: int) -> None:
    with _settings_lock:
        rules = load_rules(path)
        matches = [rule for rule in rules if rule["rule_id"] == rule_id]
        if len(matches) != 1:
            raise RuntimeError("无法保存同步价格：规则不存在或重复")
        matches[0]["price_limit"] = price
        save_rules(path, rules)
