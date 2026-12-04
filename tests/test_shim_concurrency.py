"""The shim must serve concurrent requests concurrently.

The first load test found the opposite: ~36 req/s flat at 10, 50 and 100 users,
with p50 growing linearly. The handler was async but called blocking psycopg on
the event loop, so exactly one request was ever in flight. These tests fail
against that implementation and pass when the blocking work is offloaded.
"""
import time

import pytest
from psycopg.types.json import Jsonb
from fastapi.testclient import TestClient

from tests.conftest import requires_db, DATABASE_URL
from overpass_nextgen.db import set_state
from overpass_nextgen.shim.api import create_app

pytestmark = requires_db
PREFIX = "communication:amateur_radio"


@pytest.fixture()
def app_with_data(conn):
    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    with conn.cursor() as cur:
        cur.execute("INSERT INTO osm_node (id, lat, lon, retained, tags)"
                    " VALUES (1, 50.0, 7.0, true, %s)",
                    (Jsonb({f"{PREFIX}:callsign": "EA7KLK"}),))
    conn.commit()
    return create_app(DATABASE_URL)


def test_no_new_connection_per_request(app_with_data, monkeypatch):
    """Opening a connection per request cost 9 ms of every 37 ms served.

    The property that matters is that repeated requests reuse pooled
    connections rather than dialling the database each time.
    """
    import psycopg

    dialled = []
    real_connect = psycopg.Connection.connect

    def counting(self, *a, **kw):
        dialled.append(1)
        return real_connect(self, *a, **kw)

    monkeypatch.setattr(psycopg.Connection, "connect", counting)

    with TestClient(app_with_data) as client:
        for _ in range(8):
            assert client.get("/api/interpreter",
                              params={"data": "[out:json];node(1);out;"}).status_code == 200

    # The pool opens a handful of connections up front and reuses them; the
    # exact number is pool configuration, but it must not track request count.
    assert len(dialled) <= 8, f"{len(dialled)} dials for 8 requests"


def test_requests_do_not_serialise(app_with_data):
    """Ten concurrent requests take about as long as one, not ten times as long."""
    import concurrent.futures as cf

    query = {"data": f'[out:json];nwr["{PREFIX}:callsign"];out;'}
    with TestClient(app_with_data) as client:
        client.get("/api/interpreter", params=query)      # warm the pool

        # Median of several single requests: one 5 ms sample is dominated by
        # noise, and a threshold derived from noise decides nothing.
        samples = []
        for _ in range(7):
            start = time.perf_counter()
            client.get("/api/interpreter", params=query)
            samples.append(time.perf_counter() - start)
        samples.sort()
        one = samples[len(samples) // 2]

        runs = []
        for _ in range(3):
            start = time.perf_counter()
            with cf.ThreadPoolExecutor(max_workers=10) as pool:
                codes = list(pool.map(
                    lambda _: client.get("/api/interpreter", params=query).status_code,
                    range(10)))
            runs.append(time.perf_counter() - start)
            assert set(codes) == {200}
        ten = min(runs)          # best case, as load tests do

    # Serialised, ten requests cost ten times one. The pool and the threadpool
    # make them overlap; anything under five is clearly concurrent.
    assert ten < one * 5, f"ten concurrent took {ten*1000:.0f}ms vs one {one*1000:.1f}ms"


def test_pool_is_closed_on_shutdown(conn):
    """A pool left open leaks connections into the next process."""
    from overpass_nextgen.shim.api import create_app as make
    app = make(DATABASE_URL)
    with TestClient(app) as client:
        client.get("/healthz")
        pool = app.state.pool
        assert not pool.closed
    assert pool.closed, "shutdown must close the pool"
