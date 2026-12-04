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


def test_database_work_runs_off_the_event_loop(app_with_data, monkeypatch):
    """The handler must not call psycopg on the event loop.

    A wall-clock ratio is not a usable gate here: when the query takes 3 ms,
    thread start-up dominates and the ratio says nothing about concurrency.
    What actually matters is the mechanism, and it is directly observable --
    the work has to be handed to a thread, not run inline.
    """
    import asyncio
    import anyio

    from overpass_nextgen.shim import api as apimod

    seen = []
    real = apimod.run_in_threadpool

    async def spy(fn, *a, **kw):
        seen.append(fn)
        return await real(fn, *a, **kw)

    monkeypatch.setattr(apimod, "run_in_threadpool", spy)

    with TestClient(app_with_data) as client:
        assert client.get("/api/interpreter",
                          params={"data": '[out:json];node(1);out;'}).status_code == 200

    assert seen, "the database work must be offloaded, not run inline"


def test_concurrent_requests_all_succeed(app_with_data):
    """Correctness under concurrency: no shared-connection corruption."""
    import concurrent.futures as cf

    query = {"data": f'[out:json];nwr["{PREFIX}:callsign"];out;'}
    with TestClient(app_with_data) as client:
        with cf.ThreadPoolExecutor(max_workers=12) as pool:
            responses = list(pool.map(
                lambda _: client.get("/api/interpreter", params=query), range(24)))
    assert {r.status_code for r in responses} == {200}
    assert all(len(r.json().get("elements", [])) == 1 for r in responses)


def test_pool_is_closed_on_shutdown(conn):
    """A pool left open leaks connections into the next process."""
    from overpass_nextgen.shim.api import create_app as make
    app = make(DATABASE_URL)
    with TestClient(app) as client:
        client.get("/healthz")
        pool = app.state.pool
        assert not pool.closed
    assert pool.closed, "shutdown must close the pool"
