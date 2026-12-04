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
