"""Read the game's own Record-channel notifications for hits on this role."""
from __future__ import annotations

import re
from types import SimpleNamespace

from tools.bag_acquisition import CHAT_RECORD, read_chat_messages

_COLOR = re.compile(r"\[/?color(?:=#[0-9a-f]{6,8})?\]", re.IGNORECASE)
# OnAttackMeHandler emits this exact template in channel 256 via AddSystemContent.
_HIT = re.compile(r"(?P<name>[^\r\n]+?)攻击了我，造成(?P<damage>[0-9]{1,20})点伤害")


def read_counter_hit_rows(pm, bridge, layout, scene):
    reader = SimpleNamespace(pm=pm, bridge=bridge, layout=layout)
    return read_chat_messages(reader, scene, (CHAT_RECORD,), stable=False, tail=32)[CHAT_RECORD]


class CounterHitRecords:
    """Only newly appended records count; old channel history is a baseline."""

    def __init__(self):
        self.ids: set[int] | None = None

    def consume(self, rows) -> list[tuple[int, str, int]]:
        previous = self.ids
        if previous is None:
            self.ids = {ident for ident, _, _, _ in rows}
            return []
        # Retain IDs across brief list rebuilds; periodically drop all but the
        # current tail, which is small and always contiguous in the client.
        seen = previous.copy() if len(previous) < 512 else previous.intersection(
            ident for ident, _, _, _ in rows)
        hits = []
        for ident, _, _, text in rows:
            if ident in seen:
                continue
            seen.add(ident)
            match = _HIT.fullmatch(_COLOR.sub("", text).strip())
            if match:
                hits.append((ident, match["name"].strip(), int(match["damage"])))
        self.ids = seen
        return hits
