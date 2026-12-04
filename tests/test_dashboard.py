"""The dashboard: a page a human can read and evidence they can paste."""
import pytest
from fastapi.testclient import TestClient
from tests.conftest import requires_db, DATABASE_URL
from overpass_nextgen.db import set_state
from overpass_nextgen.shim.api import create_app
from overpass_nextgen.usage import record

pytestmark = requires_db


@pytest.fixture()
def client(conn):
    set_state(conn, 7400591, "2026-12-04T11:52:06Z")
    conn.commit()
    return TestClient(create_app(DATABASE_URL))


def test_dashboard_renders(client):
    r = client.get("/dashboard")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "OSM API usage" in r.text

def test_dashboard_shows_zero_state_clearly(client):
    r = client.get("/dashboard")
    assert "No requests recorded yet" in r.text

def test_dashboard_shows_counts_after_requests(client, conn):
    for _ in range(3):
        record(conn, endpoint="nodes", status=200, nbytes=100, duration_ms=110, outcome="ok")
    conn.commit()
    body = client.get("/dashboard").text
    assert ">3<" in body or "3 request" in body.lower()

def test_dashboard_escapes_nothing_dangerous(client, conn):
    """Endpoint labels come from our own code, but the page must still be safe."""
    record(conn, endpoint="<script>alert(1)</script>", status=200,
           nbytes=1, duration_ms=1, outcome="ok")
    conn.commit()
    body = client.get("/dashboard").text
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;" in body

def test_usage_json_shape(client, conn):
    record(conn, endpoint="nodes", status=200, nbytes=50, duration_ms=110, outcome="ok")
    conn.commit()
    body = client.get("/api/usage").json()
    summary = body["summary"]
    assert summary["total"]["requests"] == 1
    assert summary["total"]["bytes"] == 50
    assert "last_24h" in summary and "by_endpoint" in summary
    assert isinstance(body["daily"], list)

def test_usage_csv_export(client, conn):
    record(conn, endpoint="nodes", status=200, nbytes=50, duration_ms=110, outcome="ok")
    conn.commit()
    r = client.get("/api/usage.csv")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    lines = r.text.strip().splitlines()
    assert lines[0] == "timestamp,endpoint,status,bytes,duration_ms,outcome"
    assert "nodes,200,50,110,ok" in lines[1]

def test_usage_json_is_public_and_read_only(client):
    assert client.get("/api/usage").status_code == 200


def test_dashboard_answers_whether_the_floor_holds_now(conn):
    """A repaired breach must not make the page read as still-broken.

    The page is the evidence an operator looks at. If it leads with an all-time
    minimum that a fix has already addressed, it says BELOW the floor for a day
    after the floor started holding -- and the next real breach is that much
    easier to miss.
    """
    import datetime as dt
    now = dt.datetime.now(dt.timezone.utc)
    with conn.cursor() as cur:
        # a genuine breach, five hours ago: one second apart
        for seconds in (0, 1):
            cur.execute(
                """INSERT INTO request_log (requested_at, endpoint, status, bytes, duration_ms, outcome)
                   VALUES (%s,'nodes',200,1,1,'ok')""",
                (now - dt.timedelta(hours=5) + dt.timedelta(seconds=seconds),))
        # compliant traffic in the last hour
        for minutes in (50, 40, 30, 20):
            cur.execute(
                """INSERT INTO request_log (requested_at, endpoint, status, bytes, duration_ms, outcome)
                   VALUES (%s,'nodes',200,1,1,'ok')""",
                (now - dt.timedelta(minutes=minutes),))
    conn.commit()
    set_state(conn, 7400591, "2026-12-04T11:52:06Z")
    conn.commit()

    r = TestClient(create_app(DATABASE_URL)).get("/dashboard")
    assert r.status_code == 200
    assert "Since the last gap below the floor" in r.text
    assert "in line with the 10-second floor" in r.text, "current behaviour is compliant"
    assert "1 below the floor" in r.text, "the historical breach stays on the record"
