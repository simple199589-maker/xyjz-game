from __future__ import annotations

from collections import deque


class DiagnosticWindow:
    """Retain recent samples in memory and persist them around a failure."""

    def __init__(self, seconds: float = 60.0):
        self.seconds = seconds
        self._recent = deque(maxlen=16)  # Five-second samples plus boundary records.
        self._incident = None
        self._after = []

    def record(self, now: float, snapshot: dict) -> list[dict]:
        reason = snapshot['reason']
        records = []
        while self._recent and self._recent[0][0] < now - self.seconds:
            self._recent.popleft()

        is_sample = reason in ('start', 'sample', 'heartbeat', 'stop')
        if is_sample:
            self._recent.append((now, snapshot))
        if self._incident is not None:
            started, failure = self._incident
            if is_sample and now <= started + self.seconds:
                self._after.append(snapshot)
            if now >= started + self.seconds or reason == 'stop':
                records.append({
                    'reason': 'error_followup', 'at': snapshot['at'],
                    'pid': failure['pid'], 'run_id': failure['run_id'],
                    'incident_at': failure['at'],
                    'incident_uptime_s': failure['uptime_s'],
                    'window_complete': now >= started + self.seconds,
                    'samples': self._after,
                })
                self._incident = None
                self._after = []

        if reason in ('query_error', 'purchase_error', 'sweep_error') and self._incident is None:
            self._incident = (now, snapshot)
            snapshot = {**snapshot, 'previous_samples': [sample for _, sample in self._recent]}
        if reason != 'sample':
            records.append(snapshot)
        return records
