"""Retry schedule: 15 s, doubling, +/-10 s jitter; first retry as low as 5 s."""
import random

import pytest

from overpass_nextgen.backoff import retry_delay


class FixedRng:
    def __init__(self, values):
        self._values = list(values)
        self.calls = []

    def uniform(self, low, high):
        self.calls.append((low, high))
        return self._values.pop(0)


def test_first_retry_is_fifteen_seconds_with_ten_second_jitter():
    rng = FixedRng([-10.0, 0.0, 10.0])
    assert retry_delay(1, rng=rng) == 5.0
    assert retry_delay(1, rng=rng) == 15.0
    assert retry_delay(1, rng=rng) == 25.0
    assert all(call == (-10.0, 10.0) for call in rng.calls)


def test_each_retry_doubles_the_nominal_delay():
    rng = FixedRng([0.0] * 6)
    assert [retry_delay(i, rng=rng) for i in range(1, 7)] == [15.0, 30.0, 60.0, 120.0, 240.0, 480.0]


def test_delay_is_capped_at_the_configured_maximum():
    rng = FixedRng([0.0, 10.0])
    # 15 * 2^9 = 7680, capped at 900; jitter is still applied around the cap.
    assert retry_delay(10, rng=rng) == 900.0
    assert retry_delay(10, rng=rng) == 910.0
    assert retry_delay(7, maximum=600, rng=FixedRng([0.0])) == 600.0


def test_delay_never_becomes_negative():
    assert retry_delay(1, initial=5, jitter=10, rng=FixedRng([-10.0])) == 0.0


def test_retry_after_wins_when_longer():
    rng = FixedRng([0.0])
    assert retry_delay(1, rng=rng, retry_after=120.0) == 120.0


def test_random_draws_span_the_jitter_window():
    rng = random.Random(7)
    draws = [retry_delay(1, rng=rng) for _ in range(200)]
    assert min(draws) >= 5.0 and max(draws) <= 25.0
    assert max(draws) - min(draws) > 15.0


def test_rejects_a_zero_attempt():
    with pytest.raises(ValueError):
        retry_delay(0)
