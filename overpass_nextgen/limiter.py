"""Minimum-interval request limiter with randomised spacing.

Exists because request spacing is a promise to OSM: no two request *starts*
may be closer than the minimum, and the gap is drawn uniformly from
[min, max] so the service does not see a fixed cadence. Two properties matter
and both are tested:

1. no two starts closer than the minimum, including under contention;
2. no credit banking -- idle time must not accumulate a burst.

A token bucket satisfies (1) but fails (2): after a quiet period it releases
everything it accumulated at once, which is the worst behaviour for a shared
service. This limiter instead reserves the next slot *inside the lock before
sleeping, so idle time simply expires and cannot be spent later.
"""

from __future__ import annotations

import random
import threading
import time
from typing import Callable


class SpacedLimiter:
    """Allow at most one acquire() per random gap in [interval, max_interval].

    With ``max_interval`` omitted the gap is the fixed ``interval`` (kept for
    in-process callers and tests). ``rng`` is injectable so the draw can be
    made deterministic in tests.
    """

    def __init__(
        self,
        interval: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        *,
        max_interval: float | None = None,
        rng: random.Random | None = None,
    ) -> None:
        if interval <= 0:
            raise ValueError("interval must be positive")
        if max_interval is not None and max_interval < interval:
            raise ValueError("max_interval must be >= interval")
        self.interval = float(interval)
        self.max_interval = float(max_interval) if max_interval is not None else None
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._rng = rng if rng is not None else random.Random()
        self._next_at = 0.0

    def _draw(self) -> float:
        if self.max_interval is None or self.max_interval <= self.interval:
            return self.interval
        return self._rng.uniform(self.interval, self.max_interval)

    def acquire(self) -> float:
        """Block until a slot is available. Returns the seconds waited."""
        with self._lock:
            now = self._clock()
            wait = max(0.0, self._next_at - now)
            # Reserve before releasing the lock. Sleeping outside the lock
            # without reserving lets every waiter wake at the same instant.
            self._next_at = max(now, self._next_at) + self._draw()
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
        *,
        max_interval: float | None = None,
        rng: random.Random | None = None,
    ) -> None:
        if interval <= 0:
            raise ValueError("interval must be positive")
        if max_interval is not None and max_interval < interval:
            raise ValueError("max_interval must be >= interval")
        self.interval = float(interval)
        self.max_interval = float(max_interval) if max_interval is not None else None
        self._connect = connect
        self._sleep = sleep
        self._rng = rng if rng is not None else random.Random()
        self._conn = None

    def _draw_step(self) -> float:
        """A random gap in [min, max], with the scheduling margin included.

        The margin is inside the upper bound, so an observed gap never exceeds
        the configured maximum by more than it has to.
        """
        if self.max_interval is None or self.max_interval <= self.interval:
            return self.interval + SLOT_MARGIN
        hi = max(self.interval, self.max_interval - SLOT_MARGIN)
        return self._rng.uniform(self.interval, hi) + SLOT_MARGIN

    def _connection(self):
        if self._conn is None or getattr(self._conn, "closed", True):
            self._conn = self._connect()
            self._conn.autocommit = False
        return self._conn

    def acquire(self) -> float:
        """Reserve the next slot and sleep until it. Returns the seconds waited."""
        conn = self._connection()
        step = self._draw_step()
        with conn.cursor() as cur:
            # greatest(now(), next_at) is what expires idle time rather than
            # banking it. The caller's slot is the value before the advance, so
            # the wait is computed from the same statement that claims it.
            cur.execute(
                "INSERT INTO api_slot (id, next_at) VALUES (1, now())"
                " ON CONFLICT (id) DO NOTHING"
            )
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
