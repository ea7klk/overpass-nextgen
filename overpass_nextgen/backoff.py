"""Retry schedule for failed Overpass requests.

The owner's rule: start at 15 seconds, double every time, and randomise within
a span of +/-10 seconds. The first retry can therefore be as early as 5 seconds.
The nominal base is capped at ``maximum`` (15 minutes by default) so a permanent
failure does not grow to days; the jitter is still applied around that cap.

A server's ``Retry-After`` longer than the computed delay wins.
"""

from __future__ import annotations

import random

from typing import Callable


def retry_delay(
    attempt: int,
    *,
    initial: float = 15.0,
    maximum: float = 900.0,
    jitter: float = 10.0,
    rng: random.Random | None = None,
    retry_after: float | None = None,
) -> float:
    """Seconds to wait before the next try after ``attempt`` consecutive failures.

    ``attempt`` is 1 for the first retry (after the first failed attempt), 2
    for the second, and so on. A random source can be injected for tests.
    """
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    source = rng if rng is not None else random
    base = min(float(initial) * (2 ** (attempt - 1)), float(maximum))
    span = source.uniform(-float(jitter), float(jitter)) if jitter else 0.0
    delay = max(0.0, base + span)
    if retry_after is not None and retry_after > delay:
        delay = float(retry_after)
    return delay
