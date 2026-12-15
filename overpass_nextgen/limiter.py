"""Spacing between successful requests, and the single-flight gate.

Two mechanisms, both held in the database because they are promises to a third
party (the public Overpass instance) that must survive a second worker, a repair
job, or a pod restart:

* ``DatabaseLimiter`` — the next *successful* Overpass request may start only
  after a random gap of 60–240 seconds (the owner's "same gap between successful
  requests"). A failed request does not advance the slot, so its retry can come
  at the exponential schedule (as early as 5 s) instead of waiting a full gap.
* ``SingleFlight`` — an advisory lock guarantees that no two requests are ever
  in flight at once, even if two processes find work at the same moment.
"""

from __future__ import annotations

import random
from typing import Callable


class DatabaseLimiter:
    """Random gap after each successful request, shared across processes.

    The ``api_slot`` row stores the earliest time the next request may start.
    ``ready()`` answers whether that time has arrived; ``note_success()`` sets
    the slot to at least ``now + random(min, max)``. It is monotonic: a success
    never moves the slot earlier, so the gap from the previous success is never
    shortened.

    Takes a connection *factory*, not a connection: the bookkeeping must not
    commit a caller's in-flight transaction. The dedicated connection is kept
    in autocommit mode.
    """

    def __init__(
        self,
        connect: Callable[[], object],
        min_interval: float,
        max_interval: float | None = None,
        *,
        rng: random.Random | None = None,
    ) -> None:
        if min_interval <= 0:
            raise ValueError("min_interval must be positive")
        if max_interval is None:
            max_interval = min_interval
        if max_interval < min_interval:
            raise ValueError("max_interval must be >= min_interval")
        self.min_interval = float(min_interval)
        self.max_interval = float(max_interval)
        self._connect = connect
        self._rng = rng if rng is not None else random.Random()
        self._conn = None

    def _draw(self) -> float:
        if self.max_interval <= self.min_interval:
            return self.min_interval
        return self._rng.uniform(self.min_interval, self.max_interval)

    def _connection(self):
        if self._conn is None or getattr(self._conn, "closed", True):
            self._conn = self._connect()
            self._conn.autocommit = True
        return self._conn

    def ready(self) -> bool:
        """May a request start now? True when the slot has arrived."""
        conn = self._connection()
        with conn.cursor() as cur:
            cur.execute("SELECT next_at <= now() FROM api_slot WHERE id = 1")
            row = cur.fetchone()
        return bool(row[0]) if row is not None else True

    def note_success(self) -> float:
        """Reserve at least a random gap from now after a successful request."""
        gap = self._draw()
        conn = self._connection()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO api_slot (id, next_at) VALUES (1, now())"
                " ON CONFLICT (id) DO NOTHING"
            )
            cur.execute(
                """UPDATE api_slot
                      SET next_at = GREATEST(next_at, now() + make_interval(secs => %s))
                    WHERE id = 1""",
                (gap,),
            )
        return gap

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


# An arbitrary but stable 64-bit key for pg_try_advisory_lock. Advisory locks
# are scoped to the database; nothing else in this schema uses one.
_REQUEST_LOCK_KEY = 728451902


class SingleFlight:
    """At most one outbound Overpass request at a time, across all processes."""

    def __init__(self, connect: Callable[[], object]) -> None:
        self._connect = connect
        self._conn = None
        self._held = False

    def _connection(self):
        if self._conn is None or getattr(self._conn, "closed", True):
            self._conn = self._connect()
            self._conn.autocommit = True
        return self._conn

    def try_acquire(self) -> bool:
        if self._held:
            return False
        conn = self._connection()
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (_REQUEST_LOCK_KEY,))
            got = bool(cur.fetchone()[0])
        self._held = got
        return got

    def release(self) -> None:
        if not self._held:
            return
        conn = self._connection()
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (_REQUEST_LOCK_KEY,))
        self._held = False

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        self._held = False
