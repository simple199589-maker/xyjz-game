# -*- coding: utf-8 -*-
"""当前会话内的每日兑换发送次数。"""
from datetime import datetime, timedelta, timezone


def period(now=None):
    tz = timezone(timedelta(hours=8))
    now = now or datetime.now(tz)
    return (now.astimezone(tz) - timedelta(hours=14)).date().isoformat()


class ExchangeHistory:
    def __init__(self, clock=period):
        self.clock, self.day, self.rows = clock, None, {}

    def _refresh(self):
        current = self.clock()
        if self.day != current:
            self.rows.clear()
            self.day = current

    def get(self, role, shop, item):
        self._refresh()
        return self.rows.get((shop, str(item)), (0, False))

    def set(self, role, shop, item, *, sent, pending):
        self._refresh()
        self.rows[(shop, str(item))] = (sent, pending)
