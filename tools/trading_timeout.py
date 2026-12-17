"""Timeout backoff shared by sweep queries and asynchronous bids."""
from __future__ import annotations

import time
from contextlib import contextmanager
from dataclasses import dataclass


class BidDispatchExpired(TimeoutError):
    """出价在真正提交前已过期，确定没有发出。"""


def dispatch_remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BidDispatchExpired('出价排队超时，未派发')
    return remaining


@contextmanager
def dispatch_lock(lock, deadline: float | None):
    if deadline is None:
        with lock:
            yield
        return
    if not lock.acquire(timeout=dispatch_remaining(deadline)):
        raise BidDispatchExpired('出价排队超时，未派发')
    try:
        dispatch_remaining(deadline)
        yield
    finally:
        lock.release()


@dataclass
class _Channel:
    streak: int = 0
    since: float | None = None
    last_timeout: float = float('-inf')
    multiplier: int = 1
    successes: int = 0


class TradingTimeoutBackoff:
    """Track each response channel so healthy queries cannot hide missing receipts."""

    def __init__(self, *, stop_after: float = 300.0):
        self.stop_after = stop_after
        self._channels: dict[str, _Channel] = {}

    @property
    def multiplier(self) -> int:
        return max((state.multiplier for state in self._channels.values()), default=1)

    def timeout(self, channel: str, now: float) -> None:
        state = self._channels.setdefault(channel, _Channel())
        state.streak += 1
        if state.since is None:
            state.since = now
        state.last_timeout = now
        state.successes = 0
        if state.streak >= 3:
            elapsed = now - state.since
            multiplier = 8 if elapsed >= 120 else 4 if elapsed >= 30 else 2
            state.multiplier = max(state.multiplier, multiplier)

    def success(self, channel: str, submitted_at: float) -> None:
        state = self._channels.get(channel)
        # Results sent before the latest timeout cannot establish recovery.
        if state is None or submitted_at < state.last_timeout:
            return
        state.streak = 0
        state.since = None
        if state.multiplier > 1:
            state.successes += 1
            if state.successes >= 5:
                state.multiplier //= 2
                state.successes = 0

    def expired(self, now: float) -> str | None:
        return next((channel for channel, state in self._channels.items()
                     if state.streak >= 3 and state.since is not None
                     and now - state.since >= self.stop_after), None)

    def snapshot(self, now: float) -> dict:
        return {channel: {'streak': state.streak, 'multiplier': state.multiplier,
                          'unresponsive_s': round(now - state.since, 1) if state.since is not None else 0,
                          'recovery_successes': state.successes}
                for channel, state in self._channels.items()}
