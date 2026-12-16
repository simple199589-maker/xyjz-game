"""交易行装备采购并在宝和附近分解的规则与持久化状态。"""
from __future__ import annotations

import json
import math
import threading
import uuid
from pathlib import Path
from typing import Any

from tools.trading_bank import trading_categories, trading_category_names
from tools.trading_sweep import equipment_grade


DEFAULT_MAX_PRICE = 1000
DEFAULT_TARGET_COUNT = 10
MIN_GRADE = 5
MIN_QUALITY = 5  # 交易行品质枚举：5 为紫色，6 及以上为更高品质。
MAX_QUALITY = 10
DEFAULT_QUERY_QUALITY = 5
MONEY_TYPE_TONGBAO = 31
NPC_MAP_ID = 108
NPC_CONFIG_ID = 1160131
NPC_ACTION_ID = 4400
NPC_RADIUS_METERS = 5.0
QUERY_GAP_SECONDS = 1.0
QUERY_GRADE_KEYWORDS = {
    5: "【伍品】",
    6: "【陆品】",
    7: "【柒品】",
    8: "【捌品】",
    9: "【玖品】",
}

_lock = threading.RLock()
_run_lock_guard = threading.Lock()
_run_locks: dict[str, threading.Lock] = {}
_PENDING_STAGES = frozenset(("purchase_sent", "awaiting_bag", "item_ready",
                             "decompose_sent", "manual_review"))


def acquire_run_lock(path: Path) -> bool:
    """Prevent two game sessions in this process from sharing one active state file."""
    key = str(Path(path).resolve()).casefold()
    with _run_lock_guard:
        lock = _run_locks.setdefault(key, threading.Lock())
    return lock.acquire(blocking=False)


def release_run_lock(path: Path) -> None:
    key = str(Path(path).resolve()).casefold()
    with _run_lock_guard:
        lock = _run_locks.get(key)
    if lock is not None and lock.locked():
        lock.release()


def _positive_int(value: Any, label: str) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}必须是整数") from exc
    if not 1 <= number <= 0x7FFFFFFF:
        raise ValueError(f"{label}必须大于 0")
    return number


def normalize_rule(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("装备分解规则格式无效")
    max_price = _positive_int(raw.get("max_price", DEFAULT_MAX_PRICE), "最高单价")
    target = _positive_int(raw.get("target_count", DEFAULT_TARGET_COUNT), "目标件数")
    category = str(raw.get("category") or "全部").strip()
    subcategory = str(raw.get("subcategory") or "全部").strip()
    categories = trading_category_names(True)
    if category not in ("全部", *categories):
        raise ValueError("装备分类无效")
    if category == "全部" and subcategory != "全部":
        raise ValueError("选择具体部位前请先选择装备分类")
    known_subcategories = trading_categories().get(category, ()) if category != "全部" else ()
    if subcategory != "全部" and known_subcategories and subcategory not in known_subcategories:
        raise ValueError("装备部位与分类不匹配")
    try:
        query_grade = int(raw.get("query_grade", 0))
        legacy_qualities = raw.get("query_qualities")
        quality_value = raw.get("query_quality")
        if quality_value in (None, 0):
            quality_value = (legacy_qualities[0]
                if isinstance(legacy_qualities, (list, tuple)) and legacy_qualities
                else DEFAULT_QUERY_QUALITY)
        query_quality = int(quality_value)
    except (TypeError, ValueError) as exc:
        raise ValueError("查询品级或品质无效") from exc
    if query_grade != 0 and not MIN_GRADE <= query_grade <= 9:
        raise ValueError("查询品级只能选择伍品及以上或任一品级")
    if not MIN_QUALITY <= query_quality <= MAX_QUALITY:
        raise ValueError("查询品质只能选择紫色到彩色")
    try:
        remaining = int(raw.get("remaining_count", target))
    except (TypeError, ValueError) as exc:
        raise ValueError("剩余件数必须是整数") from exc
    if not 0 <= remaining <= target:
        raise ValueError("剩余件数必须在 0 到目标件数之间")
    pending = raw.get("pending")
    if pending is not None:
        if not isinstance(pending, dict) or str(pending.get("stage") or "") not in _PENDING_STAGES:
            raise ValueError("存在无法识别的待确认交易状态，禁止自动继续")
        pending = dict(pending)
        stage = str(pending["stage"])

        def require_positive_int(key: str) -> int:
            try:
                value = int(pending.get(key))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"待确认状态缺少有效的 {key}，禁止自动继续") from exc
            if value <= 0:
                raise ValueError(f"待确认状态中的 {key} 无效，禁止自动继续")
            return value

        def require_timestamp(key: str) -> float:
            try:
                value = float(pending.get(key))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"待确认状态缺少有效的 {key}，禁止自动继续") from exc
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"待确认状态中的 {key} 无效，禁止自动继续")
            return value

        if stage in ("purchase_sent", "awaiting_bag"):
            require_positive_int("config_id")
            require_positive_int("record_id")
            require_positive_int("version")
            require_timestamp("created_at")
            before_ids = pending.get("before_item_ids")
            if (not isinstance(before_ids, list)
                    or any(not isinstance(value, int) or value <= 0 for value in before_ids)
                    or len(before_ids) != len(set(before_ids))):
                raise ValueError("待确认状态中的购买前背包快照无效，禁止自动继续")
        if stage in ("item_ready", "decompose_sent"):
            require_positive_int("item_id")
        if stage == "decompose_sent":
            require_positive_int("npc_id")
            require_timestamp("decompose_sent_at")
    return {"rule_id": str(raw.get("rule_id") or uuid.uuid4().hex),
            "max_price": max_price, "target_count": target,
            "category": category, "subcategory": subcategory,
            "query_grade": query_grade, "query_quality": query_quality,
            "remaining_count": remaining, "pending": pending}


def new_rule(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    return normalize_rule(dict(raw or {}))


def normalize_settings(raw: Any = None) -> dict[str, Any]:
    """Return the multi-rule format and migrate the previous single rule on read."""
    if raw is None or raw == {}:
        rows: list[Any] = []
    elif isinstance(raw, list):
        rows = raw
    elif isinstance(raw, dict) and isinstance(raw.get("rules"), list):
        rows = raw["rules"]
    elif isinstance(raw, dict) and any(key in raw for key in (
            "max_price", "target_count", "category", "query_grade",
            "query_quality", "remaining_count", "pending")):
        legacy = dict(raw)
        # Stable identity lets pending/progress updates continue to find the
        # migrated rule before the file is rewritten in the new list format.
        legacy.setdefault("rule_id", "legacy")
        rows = [legacy]
    else:
        raise ValueError("装备分解状态格式无效")
    rules = [normalize_rule(row) for row in rows if isinstance(row, dict)]
    if len(rules) != len(rows):
        raise ValueError("装备分解规则格式无效")
    ids = [row["rule_id"] for row in rules]
    if len(set(ids)) != len(ids):
        raise ValueError("装备分解规则编号重复")
    return {"rules": rules}


def load_settings(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return normalize_settings()
    except OSError as exc:
        raise RuntimeError(f"读取装备分解配置失败：{exc}") from exc
    except json.JSONDecodeError as exc:
        # 状态文件损坏时不能丢掉可能的待确认购买或分解。
        raise RuntimeError("装备分解状态文件格式无效；请先备份并核对文件，禁止自动继续") from exc
    if not isinstance(raw, dict):
        raise RuntimeError("装备分解状态格式无效，禁止自动继续")
    try:
        return normalize_settings(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"装备分解状态格式无效：{exc}") from exc


def save_settings(path: Path, settings: dict[str, Any] | list[dict[str, Any]]) -> None:
    payload = normalize_settings(settings)
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)


def save_rule_pending(path: Path, rule_id: str, pending: dict[str, Any] | None) -> None:
    with _lock:
        settings = load_settings(path)
        matches = [row for row in settings["rules"] if row["rule_id"] == str(rule_id)]
        if len(matches) != 1:
            raise RuntimeError("无法保存分解待确认状态，规则不存在或重复")
        matches[0]["pending"] = pending
        save_settings(path, settings)


def save_rule_remaining(path: Path, rule_id: str, remaining: int) -> None:
    with _lock:
        settings = load_settings(path)
        matches = [row for row in settings["rules"] if row["rule_id"] == str(rule_id)]
        if len(matches) != 1:
            raise RuntimeError("无法保存分解进度，规则不存在或重复")
        remaining = int(remaining)
        if not 0 <= remaining <= matches[0]["target_count"]:
            raise ValueError("分解剩余件数超出目标范围")
        matches[0]["remaining_count"] = remaining
        save_settings(path, settings)


def clear_rule_pending(path: Path, rule_id: str) -> None:
    save_rule_pending(path, rule_id, None)


def grade_keyword(grade: int) -> str:
    try:
        return QUERY_GRADE_KEYWORDS[int(grade)]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("只支持伍品到玖品装备查询") from exc


def supports_decompose_signature(reflection: str | dict[str, Any]) -> bool:
    """Check the exact runtime method shape before any automatic purchase starts."""
    try:
        data = json.loads(reflection) if isinstance(reflection, str) else reflection
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict) or data.get("methods_truncated"):
        return False
    for method in data.get("methods") or ():
        if not isinstance(method, dict) or method.get("name") != "Decompose":
            continue
        params = method.get("params")
        if (isinstance(params, list) and len(params) == 5
                and params[:4] == ["Sining.Scene", "System.Collections.Generic.List<System.Int64>",
                                   "System.Int32", "System.Int64"]
                and isinstance(params[4], str) and params[4].startswith("System.Action<")):
            return True
    return False


def eligible_listing(listing: Any, *, max_price: int, exact_grade: int = 0,
                     exact_quality: int = DEFAULT_QUERY_QUALITY,
                     money_type: int = MONEY_TYPE_TONGBAO) -> bool:
    """只接受可唯一购买的通宝挂单；封印状态未知或已封一律跳过。"""
    try:
        return (
            int(listing.price) <= int(max_price)
            and int(listing.price) > 0
            and 0 < int(listing.config_id) <= 0x7FFFFFFF
            and int(listing.price_type) == int(money_type)
            and MIN_QUALITY <= int(listing.quality) <= MAX_QUALITY
            and (equipment_grade(str(listing.name)) or 0) >= MIN_GRADE
            and (not exact_grade or (equipment_grade(str(listing.name)) or 0) == int(exact_grade))
            and int(listing.quality) == int(exact_quality)
            and int(listing.record_id) > 0
            and int(listing.version) > 0
            and listing.sealed is False
            and bool(listing.name_resolved)
        )
    except (AttributeError, TypeError, ValueError):
        return False


def select_best(listings: list[Any], *, max_price: int) -> Any | None:
    candidates = [row for row in listings if eligible_listing(row, max_price=max_price)]
    return min(candidates, key=lambda row: (int(row.price), int(row.quality),
                                            int(getattr(row, "record_id", 0)))) if candidates else None


def new_inventory_items(before_ids: set[int], inventory: list[dict[str, Any]], *,
                        config_id: int) -> list[dict[str, Any]]:
    """Return newly appeared instances for the purchased gear config."""
    return [row for row in inventory
            if int(row.get("item_id") or 0) not in before_ids
            and int(row.get("config_id") or 0) == int(config_id)]


def item_meets_rules(item: dict[str, Any]) -> bool:
    return (MIN_QUALITY <= int(item.get("quality") or 0) <= MAX_QUALITY
            and (equipment_grade(str(item.get("name") or "")) or 0) >= MIN_GRADE
            and item.get("sealed") is False
            and not bool(item.get("locked")))
