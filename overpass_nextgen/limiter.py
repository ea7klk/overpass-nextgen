"""Minimum-interval request limiter.

Exists because the design imposes a hard floor of 10 seconds between OSM API
request *starts* (docs/policy-compliance.md). Two properties matter and both are
tested:

1. no two starts closer than the interval, including under contention;
2. no credit banking -- idle time must not accumulate a burst.

A token bucket satisfies (1) but fails (2): after a quiet period it releases
everything it accumulated at once, which is the worst behaviour for a shared
service. This limiter instead reserves the next slot *inside* the lock before
sleeping, so idle time simply expires and cannot be spent later.
"""

from __future__ import annotations

import threading
import time
from typing import Callable


class SpacedLimiter:
    """Allow at most one acquire() per ``interval`` seconds, process-wide."""

    def __init__(
        self,
        interval: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if interval <= 0:
            raise ValueError("interval must be positive")
        self.interval = float(interval)
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_at = 0.0

    def acquire(self) -> float:
        """Block until a slot is available. Returns the seconds waited."""
        with self._lock:
            now = self._clock()
            wait = max(0.0, self._next_at - now)
            # Reserve before releasing the lock. Sleeping outside the lock
            # without reserving lets every waiter wake at the same instant.
            self._next_at = max(now, self._next_at) + self.interval
        if wait > 0:
            self._sleep(wait)
        return wait
