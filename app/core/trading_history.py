"""Keep confirmed purchases for one game session in memory."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from threading import Lock


@dataclass(frozen=True, slots=True)
class Purchase:
    at: datetime
    source: str
    is_equip: bool
    config_id: int
    name: str
    count: int
    price: int
    sealed: bool | None = None


class TradingPurchaseHistory:
    def __init__(self) -> None:
        self._lock = Lock()
        self._entries: list[Purchase] = []
        self._sweep_started: datetime | None = None
        self._sweep_totals: dict[tuple[bool, int, str], tuple[int, int]] = {}

    def start_sweep(self) -> None:
        with self._lock:
            self._sweep_started = datetime.now()
            self._sweep_totals.clear()

    def record(self, *, is_sweep: bool, is_equip: bool, config_id: int,
               name: str, count: int, price: int, sealed: bool | None = None) -> bool:
        if count <= 0:
            return False
        with self._lock:
            self._entries.append(Purchase(datetime.now(), "扫货" if is_sweep else "手动购买",
                                          is_equip, config_id, name, count, price,
                                          sealed if is_equip else None))
            if is_sweep and self._sweep_started is not None:
                key = (is_equip, config_id, name)
                units, orders = self._sweep_totals.get(key, (0, 0))
                self._sweep_totals[key] = (units + count, orders + 1)
        return True

    def snapshot(self, since: int = 0):
        with self._lock:
            return tuple(self._entries[since:]), self._sweep_started, dict(self._sweep_totals)


@dataclass(frozen=True, slots=True)
class ResellSale:
    at: datetime
    mail_id: int
    title: str
    items: tuple[tuple[str, int], ...]
    count: int
    income: int
    order_total: int
    tax: int


@dataclass(frozen=True, slots=True)
class ResellListing:
    at: datetime
    name: str
    count: int
    price: int
    total: int


class TradingResellHistory:
    def __init__(self) -> None:
        self._lock = Lock()
        self._entries: list[ResellSale] = []
        self._listings: list[ResellListing] = []
        self._run_started: datetime | None = None
        self._run_totals: dict[str, tuple[int, int]] = {}
        self._run_income = 0
        self._run_orders = 0
        self._run_count = 0
        self._run_order_total = 0
        self._run_tax = 0

    def start_run(self) -> None:
        with self._lock:
            self._run_started = datetime.now()
            self._run_totals.clear()
            self._run_income = 0
            self._run_orders = 0
            self._run_count = 0
            self._run_order_total = 0
            self._run_tax = 0

    def record(self, *, mail_id: int, title: str, items: list[dict] | tuple,
               income: int, order_total: int, tax: int) -> bool:
        normalized = tuple(
            (str(item.get("name") or "交易行商品"), int(item.get("count") or 0))
            for item in items if int(item.get("count") or 0) > 0
        )
        count = sum(quantity for _name, quantity in normalized)
        if count <= 0 or (income <= 0 and order_total <= 0):
            return False
        entry = ResellSale(datetime.now(), int(mail_id), str(title or ""), normalized,
                           count, int(income or 0), int(order_total or 0), int(tax or 0))
        with self._lock:
            self._entries.append(entry)
            if self._run_started is not None:
                for name, quantity in normalized:
                    current_count, current_orders = self._run_totals.get(name, (0, 0))
                    self._run_totals[name] = (current_count + quantity, current_orders + 1)
                self._run_income += entry.income
                self._run_orders += 1
                self._run_count += entry.count
                self._run_order_total += entry.order_total
                self._run_tax += entry.tax
        return True

    def record_listing(self, *, name: str, count: int, price: int) -> bool:
        if count <= 0 or price <= 0:
            return False
        entry = ResellListing(datetime.now(), str(name or ""), int(count), int(price),
                              int(count) * int(price))
        with self._lock:
            self._listings.append(entry)
        return True

    def listings_snapshot(self, since: int = 0):
        with self._lock:
            return tuple(self._listings[since:])

    def snapshot(self, since: int = 0):
        with self._lock:
            summary = {
                "income": self._run_income,
                "orders": self._run_orders,
                "count": self._run_count,
                "order_total": self._run_order_total,
                "tax": self._run_tax,
                "totals": dict(self._run_totals),
            }
            return tuple(self._entries[since:]), self._run_started, summary
