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


# Slots are spaced slightly wider than the floor. A process wakes from sleep,
# then records its start a few milliseconds later, and that jitter is not the
# same for every caller: measured across two processes, slots intended 2.000 s
# apart were observed 1.997 s apart. Padding the sleep itself does nothing --
# it shifts every caller equally -- so the margin belongs in the spacing.
SLOT_MARGIN = 0.05


class DatabaseLimiter:
    """The minimum interval between request starts, enforced across processes.

    ``SpacedLimiter`` only orders callers inside one process. A policy floor is
    a promise to a third party, so it has to survive a second worker, a repair
    job, or anything else that happens to be running. The slot therefore lives
    in the database every caller already shares, and reserving it is a single
    atomic UPDATE.

    Takes a connection *factory*, not a connection: the reservation commits, and
    committing on a caller's connection would commit whatever else that
    connection had in flight.

    Semantics match SpacedLimiter: no credit banking. A slot scheduled in the
    past collapses to now, so idle time expires instead of being spent as a
    burst.
    """

    def __init__(
        self,
        connect: Callable[[], object],
        interval: float,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if interval <= 0:
            raise ValueError("interval must be positive")
        self.interval = float(interval)
        self._connect = connect
        self._sleep = sleep
        self._conn = None

    def _connection(self):
        if self._conn is None or getattr(self._conn, "closed", True):
            self._conn = self._connect()
            self._conn.autocommit = False
        return self._conn

    def acquire(self) -> float:
        """Reserve the next slot and sleep until it. Returns the seconds waited."""
        conn = self._connection()
        with conn.cursor() as cur:
            # greatest(now(), next_at) is what expires idle time rather than
            # banking it. The caller's slot is the value before the advance, so
            # the wait is computed from the same statement that claims it.
            cur.execute(
                "INSERT INTO api_slot (id, next_at) VALUES (1, now())"
                " ON CONFLICT (id) DO NOTHING"
            )
            step = self.interval + SLOT_MARGIN
            cur.execute(
                """UPDATE api_slot
                      SET next_at = greatest(now(), next_at)
                                    + make_interval(secs => %s)
                    WHERE id = 1
                RETURNING extract(epoch FROM next_at
                                  - make_interval(secs => %s) - now())""",
                (step, step),
            )
            wait = float(cur.fetchone()[0])
        conn.commit()
        if wait > 0:
            self._sleep(wait)
        return max(0.0, wait)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
