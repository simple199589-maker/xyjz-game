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
               name: str, count: int, price: int) -> bool:
        if count <= 0:
            return False
        with self._lock:
            self._entries.append(Purchase(datetime.now(), "扫货" if is_sweep else "手动购买",
                                          is_equip, config_id, name, count, price))
            if is_sweep and self._sweep_started is not None:
                key = (is_equip, config_id, name)
                units, orders = self._sweep_totals.get(key, (0, 0))
                self._sweep_totals[key] = (units + count, orders + 1)
        return True

    def snapshot(self, since: int = 0):
        with self._lock:
            return tuple(self._entries[since:]), self._sweep_started, dict(self._sweep_totals)
