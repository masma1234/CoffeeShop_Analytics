"""Trailing median of a per-table count, so that one bad frame does not change the number."""
from __future__ import annotations

from collections import deque
import statistics


class RollingCount:
    def __init__(self, seconds: float):
        self.seconds = seconds
        self.values: deque = deque()

    def update(self, ts: float, value: int | None) -> int | None:
        """An unknown frame reports unknown; it neither counts nor erases what was seen."""
        while self.values and ts - self.values[0][0] > self.seconds:
            self.values.popleft()
        if value is None:
            return None
        self.values.append((ts, value))
        return statistics.median_low(v for _, v in self.values)
