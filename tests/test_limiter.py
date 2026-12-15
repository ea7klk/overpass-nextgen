"""Spacing after successful Overpass requests, and the single-flight gate."""
import random

import pytest

from tests.conftest import requires_db, DATABASE_URL
from overpass_nextgen.limiter import DatabaseLimiter, SingleFlight


class FixedRng:
    def __init__(self, values):
        self._values = list(values)
        self.calls = []

    def uniform(self, low, high):
        self.calls.append((low, high))
        return self._values.pop(0)


@requires_db
def test_slot_is_ready_initially(conn):
    lim = DatabaseLimiter(lambda: conn, 60, 240)
    try:
        assert lim.ready() is True
    finally:
        lim.close()


@requires_db
def test_note_success_sets_a_random_gap_within_the_window(conn):
    rng = FixedRng([60.0, 240.0, 150.0])
    lim = DatabaseLimiter(lambda: conn, 60, 240, rng=rng)
    try:
        lim.note_success()
        assert rng.calls == [(60.0, 240.0)]
        # The slot is now in the future, so another request must wait.
        assert lim.ready() is False
        with conn.cursor() as cur:
            cur.execute("SELECT extract(epoch FROM next_at - now()) FROM api_slot WHERE id=1")
            gap = float(cur.fetchone()[0])
        assert 59.0 <= gap <= 61.0, gap
        # expiry makes it ready again
        with conn.cursor() as cur:
            cur.execute("UPDATE api_slot SET next_at = now() - interval '1 second'")
        assert lim.ready() is True
    finally:
        lim.close()


@requires_db
def test_success_never_shortens_an_existing_slot(conn):
    """A retry success before the next normal slot must not pull it earlier."""
    rng = FixedRng([240.0, 60.0])
    lim = DatabaseLimiter(lambda: conn, 60, 240, rng=rng)
    try:
        lim.note_success()
        with conn.cursor() as cur:
            cur.execute("SELECT next_at FROM api_slot WHERE id=1")
            first = cur.fetchone()[0]
        lim.note_success()
        with conn.cursor() as cur:
            cur.execute("SELECT next_at FROM api_slot WHERE id=1")
            second = cur.fetchone()[0]
        assert second >= first
    finally:
        lim.close()


@requires_db
def test_both_bounds_are_enforced(conn):
    rng = FixedRng([60.0, 240.0])
    lim = DatabaseLimiter(lambda: conn, 60, 240, rng=rng)
    try:
        lim.note_success()
        with conn.cursor() as cur:
            cur.execute("SELECT extract(epoch FROM next_at - now()) FROM api_slot WHERE id=1")
            low = float(cur.fetchone()[0])
            cur.execute("UPDATE api_slot SET next_at = now() - interval '1 second'")
        lim.note_success()
        with conn.cursor() as cur:
            cur.execute("SELECT extract(epoch FROM next_at - now()) FROM api_slot WHERE id=1")
            high = float(cur.fetchone()[0])
        assert 59.0 <= low <= 61.0
        assert 238.0 <= high <= 240.5
        assert all(lowv == 60.0 and highv == 240.0 for lowv, highv in rng.calls)
    finally:
        lim.close()


@requires_db
def test_single_flight_holds_across_connections(conn):
    """Two processes asking together: only one gets the advisory lock."""
    import psycopg

    def connect():
        return psycopg.connect(DATABASE_URL, autocommit=True)

    a = SingleFlight(connect)
    b = SingleFlight(connect)
    try:
        assert a.try_acquire() is True
        assert b.try_acquire() is False
        a.release()
        assert b.try_acquire() is True
        b.release()
    finally:
        a.close()
        b.close()


def test_database_limiter_rejects_bad_bounds():
    with pytest.raises(ValueError):
        DatabaseLimiter(lambda: None, 0, 240)
    with pytest.raises(ValueError):
        DatabaseLimiter(lambda: None, 240, 60)
