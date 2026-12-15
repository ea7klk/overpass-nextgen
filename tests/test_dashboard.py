"""Usage pages: Overpass (current) and OSM API (old) are separate records."""
import datetime as dt

import pytest
from tests.conftest import requires_db, shim_client
from overpass_nextgen.db import set_state
from overpass_nextgen import overpass_usage
from overpass_nextgen.usage import record as record_old

pytestmark = requires_db


@pytest.fixture()
def client(conn):
    set_state(conn, 7400591, "2026-12-04T11:52:06Z")
    conn.commit()
    with shim_client() as c:
        yield c


def orecord(conn, **kw):
    """Record one Overpass request with sensible defaults."""
    values = dict(endpoint="overpass.openstreetmap.fr", target="way:10", attempt=1,
                  status=200, nbytes=50, duration_ms=100, outcome="ok")
    values.update(kw)
    overpass_usage.record(conn, **values)


# --- current Overpass usage page ------------------------------------------

def test_dashboard_renders(client):
    r = client.get("/dashboard")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "Overpass API usage" in r.text


def test_dashboard_shows_zero_state_clearly(client):
    r = client.get("/dashboard")
    assert "No requests recorded yet" in r.text


def test_dashboard_shows_counts_after_requests(client, conn):
    for _ in range(3):
        orecord(conn)
    conn.commit()
    body = client.get("/dashboard").text
    assert "big>3</span> requests" in body
    assert "overpass.openstreetmap.fr" in body


def test_dashboard_escapes_nothing_dangerous(client, conn):
    orecord(conn, target="<script>alert(1)</script>")
    conn.commit()
    body = client.get("/dashboard").text
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;" in body


def test_usage_json_shape(client, conn):
    orecord(conn, nbytes=50, duration_ms=110)
    conn.commit()
    body = client.get("/api/usage").json()
    summary = body["summary"]
    assert summary["total"]["requests"] == 1
    assert summary["total"]["bytes"] == 50
    assert "last_24h" in summary and "by_outcome" in summary
    assert isinstance(body["daily"], list)


def test_usage_csv_export(client, conn):
    orecord(conn, nbytes=50, duration_ms=110)
    conn.commit()
    r = client.get("/api/usage.csv")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    lines = r.text.strip().splitlines()
    assert lines[0] == "timestamp,endpoint,target,attempt,status,bytes,duration_ms,outcome"
    assert "overpass.openstreetmap.fr,way:10,1,200,50,110,ok" in lines[1]


def test_usage_json_is_public_and_read_only(client):
    assert client.get("/api/usage").status_code == 200


def test_retries_are_counted_and_shown(client, conn):
    orecord(conn, attempt=1, outcome="http_429", status=429, nbytes=0, duration_ms=5)
    orecord(conn, attempt=2, outcome="ok", status=200, nbytes=80, duration_ms=90)
    conn.commit()
    body = client.get("/dashboard").text
    assert "1 retries" in body
    assert "http_429" in body
    summary = client.get("/api/usage.json").json()["summary"]
    assert summary["retries"] == 1


def test_dashboard_answers_whether_the_success_gap_holds_now(conn):
    """Successful-request gaps are measured on outcome='ok' rows only; retries
    can be closer together and must not count as a success-gap breach."""
    now = dt.datetime.now(dt.timezone.utc)
    with conn.cursor() as cur:
        # a genuine success-gap breach five hours ago: two successes one second apart
        for seconds in (0, 1):
            cur.execute(
                """INSERT INTO overpass_request_log
                     (requested_at, endpoint, target, attempt, status, bytes, duration_ms, outcome)
                   VALUES (%s,'overpass.openstreetmap.fr','way:1',1,200,1,1,'ok')""",
                (now - dt.timedelta(hours=5) + dt.timedelta(seconds=seconds),))
        # compliant successes in the last hour
        for minutes in (50, 40, 30, 20):
            cur.execute(
                """INSERT INTO overpass_request_log
                     (requested_at, endpoint, target, attempt, status, bytes, duration_ms, outcome)
                   VALUES (%s,'overpass.openstreetmap.fr','way:2',1,200,1,1,'ok')""",
                (now - dt.timedelta(minutes=minutes),))
        # a failed retry one second after a success is not a successful-request
        # gap breach: the success-gap metric only looks at outcome='ok'
        cur.execute(
            """INSERT INTO overpass_request_log
                 (requested_at, endpoint, target, attempt, status, bytes, duration_ms, outcome)
               VALUES (%s,'overpass.openstreetmap.fr','way:2',2,429,0,5,'http_429')""",
            (now - dt.timedelta(minutes=50) + dt.timedelta(seconds=1),))
    conn.commit()
    set_state(conn, 7400591, "2026-12-04T11:52:06Z")
    conn.commit()

    with shim_client() as c:
        r = c.get("/dashboard")
    assert r.status_code == 200
    assert "Since the last gap below the minimum" in r.text
    assert "in line with the 60-second minimum gap" in r.text
    assert "1 below the 60-second minimum gap" in r.text


# --- historical OSM API page ---------------------------------------------

def test_old_usage_page_is_kept_and_labelled(client, conn):
    record_old(conn, endpoint="nodes", status=200, nbytes=100, duration_ms=110, outcome="ok")
    conn.commit()
    r = client.get("/usage-old")
    assert r.status_code == 200
    assert "OSM API usage (old)" in r.text
    assert "api.openstreetmap.org" in r.text
    assert "big>1</span> requests" in r.text


def test_old_usage_json_and_csv(client, conn):
    record_old(conn, endpoint="nodes", status=200, nbytes=42, duration_ms=110, outcome="ok")
    conn.commit()
    body = client.get("/api/usage-old.json").json()
    assert body["summary"]["total"]["requests"] == 1
    r = client.get("/api/usage-old.csv")
    assert r.status_code == 200
    assert "nodes,200,42,110,ok" in r.text


def test_old_dashboard_floor_is_ten_seconds(conn):
    now = dt.datetime.now(dt.timezone.utc)
    with conn.cursor() as cur:
        for seconds in (0, 1):
            cur.execute("""INSERT INTO request_log (requested_at, endpoint, status, bytes, duration_ms, outcome)
                           VALUES (%s,'nodes',200,1,1,'ok')""",
                        (now - dt.timedelta(hours=5) + dt.timedelta(seconds=seconds),))
        for minutes in (50, 40, 30, 20):
            cur.execute("""INSERT INTO request_log (requested_at, endpoint, status, bytes, duration_ms, outcome)
                           VALUES (%s,'nodes',200,1,1,'ok')""",
                        (now - dt.timedelta(minutes=minutes),))
    conn.commit()
    set_state(conn, 7400591, "2026-12-04T11:52:06Z")
    conn.commit()
    with shim_client() as c:
        r = c.get("/usage-old")
    assert r.status_code == 200
    assert "in line with the 10-second floor" in r.text
