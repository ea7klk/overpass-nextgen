import threading
import time
import pytest
from overpass_nextgen.limiter import SpacedLimiter

def test_first_acquire_does_not_wait():
    lim = SpacedLimiter(10.0, clock=lambda: 0.0, sleep=lambda s: None)
    assert lim.acquire() == 0.0

def test_reserves_interval_before_returning():
    now = [0.0]
    slept = []
    lim = SpacedLimiter(10.0, clock=lambda: now[0], sleep=lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)))
    lim.acquire()
    lim.acquire()          # must wait ~10s
    assert slept and slept[0] == pytest.approx(10.0, abs=1e-6)

def test_no_credit_banking_after_idle():
    """Idle time must not accumulate a burst."""
    now = [0.0]
    slept = []
    def sleep(s):
        slept.append(s)
        now[0] += s
    lim = SpacedLimiter(10.0, clock=lambda: now[0], sleep=sleep)
    lim.acquire()          # t=0
    now[0] += 3600         # long idle
    lim.acquire()          # immediate, no wait
    assert slept == []
    lim.acquire()          # must still wait the full interval
    assert slept == [pytest.approx(10.0)]

def test_no_two_starts_closer_than_interval_under_contention():
    interval = 0.05
    starts = []
    lock = threading.Lock()
    lim = SpacedLimiter(interval)
    def worker():
        lim.acquire()
        with lock:
            starts.append(time.monotonic())
    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads: t.start()
    for t in threads: t.join()
    starts.sort()
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert min(gaps) >= interval * 0.95, gaps

def test_interval_is_configurable_and_kept():
    lim = SpacedLimiter(10.0, clock=lambda: 0.0, sleep=lambda s: None)
    lim.acquire()
    assert lim.interval == 10.0


# --- the floor is global, not per-process --------------------------------
#
# A per-process limiter cannot enforce a policy the operator promised OSM:
# two processes each keep their own clock, interleave, and halve the gap. That
# is not hypothetical -- it happened, and the dashboard recorded 0.3 s gaps
# while each process believed it was honouring ten seconds.
#
# The slot lives in the database that every caller already shares, so a
# reservation is atomic across processes.

from tests.conftest import requires_db


@pytest.fixture()
def slot_db(conn):
    return conn


def _make(conn, interval=10.0, sleep=lambda s: None):
    from overpass_nextgen.limiter import DatabaseLimiter
    return DatabaseLimiter(lambda: conn, interval, sleep=sleep)


def test_first_reservation_is_immediate(slot_db):
    lim = _make(slot_db)
    assert lim.acquire() == pytest.approx(0.0, abs=1e-6)


def test_two_processes_cannot_undercut_the_interval(slot_db):
    """Two limiters are two processes; the database slot is the shared clock."""
    slept = []
    a = _make(slot_db, interval=10.0, sleep=slept.append)
    b = _make(slot_db, interval=10.0, sleep=slept.append)

    assert a.acquire() == pytest.approx(0.0, abs=1e-6)
    # b must be given the next slot, not its own idea of "now"
    assert b.acquire() == pytest.approx(10.0, abs=0.5)
    # and a must not be handed b's slot back
    assert a.acquire() == pytest.approx(20.0, abs=1.0), "slots are claimed, not shared"


def test_reservations_are_ordered_and_distinct(slot_db):
    limiters = [_make(slot_db) for _ in range(4)]
    waits = [lim.acquire() for lim in limiters]
    assert waits == sorted(waits), waits
    gaps = [b - a for a, b in zip(waits, waits[1:])]
    assert all(g == pytest.approx(10.0, abs=0.1) for g in gaps), gaps


def test_global_limiter_banks_no_credit(slot_db):
    """Idle time expires; it must not be spent as a burst later."""
    slept = []
    lim = _make(slot_db, interval=1.0, sleep=slept.append)
    lim.acquire()
    with slot_db.cursor() as cur:
        cur.execute("UPDATE api_slot SET next_at = now() - interval '1 hour'")
    slot_db.commit()
    assert lim.acquire() == pytest.approx(0.0, abs=1e-6), "idle yields one immediate slot"
    assert lim.acquire() == pytest.approx(1.0, abs=0.2), "and then the floor applies again"


def test_reservation_does_not_commit_the_callers_work(slot_db):
    """The limiter commits its own reservation on its own connection.

    It is handed a factory for that reason. Given the caller's connection it
    would commit whatever that connection had in flight -- an enrichment write,
    half-applied, as a side effect of waiting for a slot.
    """
    import psycopg
    from overpass_nextgen.limiter import DatabaseLimiter
    from tests.conftest import DATABASE_URL

    # a caller mid-transaction: autocommit off, work not yet committed
    with psycopg.connect(DATABASE_URL, autocommit=False) as caller:
        with caller.cursor() as cur:
            cur.execute("INSERT INTO held_root (key, since) VALUES ('relation:1', 1)")

        lim = DatabaseLimiter(lambda: psycopg.connect(DATABASE_URL), 1.0,
                              sleep=lambda s: None)
        lim.acquire()          # commits its own reservation, on its own connection
        lim.close()

        with psycopg.connect(DATABASE_URL, autocommit=True) as witness:
            with witness.cursor() as cur:
                cur.execute("SELECT count(*) FROM held_root WHERE key = 'relation:1'")
                assert cur.fetchone()[0] == 0, "the caller's work must still be pending"
        caller.rollback()


# --- randomised spacing between a minimum and a maximum ------------------
#
# The owner asked for at least one minute and at most four between request
# starts, drawn randomly so the spacing does not form a detectable cadence.
# These tests pin the bounds and the variation.

class _FixedRng:
    """Yields a scripted sequence of uniform draws and records the bounds."""

    def __init__(self, values):
        self._values = list(values)
        self.calls = []

    def uniform(self, low, high):
        self.calls.append((low, high))
        return self._values.pop(0)


def test_spaced_limiter_draws_within_the_random_range():
    rng = _FixedRng([60.0, 105.0, 195.0, 240.0])
    now = [0.0]
    slept = []

    def sleep(s):
        slept.append(s)
        now[0] += s

    lim = SpacedLimiter(60.0, clock=lambda: now[0], sleep=sleep,
                        max_interval=240.0, rng=rng)
    lim.acquire()                       # t=0, no wait
    for _ in range(3):
        lim.acquire()
    assert rng.calls == [(60.0, 240.0)] * 4
    assert slept == [
        pytest.approx(60.0, abs=1e-6),
        pytest.approx(105.0, abs=1e-6),
        pytest.approx(195.0, abs=1e-6),
    ]


def test_random_draws_are_not_a_fixed_cadence():
    import random
    lim = SpacedLimiter(60.0, clock=lambda: 0.0, sleep=lambda s: None,
                        max_interval=240.0, rng=random.Random(7))
    draws = [lim._draw() for _ in range(20)]
    assert all(60.0 <= d <= 240.0 for d in draws), draws
    assert len(set(round(d, 3) for d in draws)) > 10, draws


def test_randomised_minimum_is_never_undercut_under_contention():
    interval, upper = 0.05, 0.2
    starts = []
    lock = threading.Lock()
    lim = SpacedLimiter(interval, max_interval=upper)
    def worker():
        lim.acquire()
        with lock:
            starts.append(time.monotonic())
    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads: t.start()
    for t in threads: t.join()
    starts.sort()
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert min(gaps) >= interval * 0.95, gaps
    assert max(gaps) <= upper * 1.5, gaps


def test_database_limiter_spacing_is_randomised_within_bounds(slot_db):
    import random
    with slot_db.cursor() as cur:
        cur.execute("UPDATE api_slot SET next_at = now() - interval '1 hour'")
    slot_db.commit()

    lim = _make(slot_db, interval=60.0, sleep=lambda s: None)
    lim._rng = random.Random(11)
    lim.max_interval = 240.0
    waits = [lim.acquire()]              # idle slot collapses to now
    for _ in range(6):
        waits.append(lim.acquire())
    gaps = [b - a for a, b in zip(waits, waits[1:])]
    assert all(60.0 - 0.5 <= g <= 240.0 + 0.5 for g in gaps), gaps
    assert len(set(round(g, 1) for g in gaps)) > 1, "gaps must not repeat in lockstep"


def test_database_limiter_bounds_include_the_scheduling_margin(slot_db):
    lim = _make(slot_db, interval=60.0, sleep=lambda s: None)
    lim.max_interval = 240.0
    rng = _FixedRng([60.0, 239.95, 150.0])
    lim._rng = rng
    steps = [lim._draw_step() for _ in range(3)]
    assert steps[0] == pytest.approx(60.05, abs=1e-6)
    assert steps[1] == pytest.approx(240.0, abs=1e-6)
    assert steps[2] == pytest.approx(150.05, abs=1e-6)
    assert rng.calls == [(60.0, 239.95)] * 3
