"""Old OSM API usage history: still recorded and reported on Usage (old).

The live resolver no longer writes request_log; these tests pin the historical
queries so the archived page keeps working.
"""
import datetime as dt
import pytest
from tests.conftest import requires_db
from overpass_nextgen.usage import record, summary, recent, as_csv, FLOOR_SECONDS


def test_historical_floor_is_ten_seconds():
    assert FLOOR_SECONDS == 10.0


@requires_db
def test_record_persists_to_database(conn):
    record(conn, endpoint="nodes", status=200, nbytes=1234, duration_ms=110, outcome="ok")
    conn.commit()
    s = summary(conn)
    assert s["total"]["requests"] == 1
    assert s["total"]["bytes"] == 1234


@requires_db
def test_summary_windows(conn):
    now = dt.datetime.now(dt.timezone.utc)
    for days_ago, endpoint in ((0, "nodes"), (3, "ways"), (40, "relations")):
        record(conn, endpoint=endpoint, status=200, nbytes=10, duration_ms=1,
               outcome="ok", when=now - dt.timedelta(days=days_ago))
    conn.commit()
    s = summary(conn)
    assert s["total"]["requests"] == 3
    assert s["last_24h"]["requests"] == 1
    assert s["last_7d"]["requests"] == 2
    assert s["last_30d"]["requests"] == 2


@requires_db
def test_summary_by_endpoint_and_outcome(conn):
    record(conn, endpoint="nodes", status=200, nbytes=5, duration_ms=1, outcome="ok")
    record(conn, endpoint="nodes", status=200, nbytes=5, duration_ms=1, outcome="ok")
    record(conn, endpoint="way", status=404, nbytes=0, duration_ms=1, outcome="not_found")
    conn.commit()
    s = summary(conn)
    assert s["by_endpoint"]["nodes"]["requests"] == 2
    assert s["by_endpoint"]["way"]["requests"] == 1
    assert s["by_outcome"]["ok"]["requests"] == 2
    assert s["by_outcome"]["not_found"]["requests"] == 1


@requires_db
def test_minimum_gap_is_reported(conn):
    now = dt.datetime.now(dt.timezone.utc)
    record(conn, endpoint="nodes", status=200, nbytes=1, duration_ms=1, outcome="ok",
           when=now - dt.timedelta(seconds=30))
    record(conn, endpoint="nodes", status=200, nbytes=1, duration_ms=1, outcome="ok",
           when=now - dt.timedelta(seconds=20))
    record(conn, endpoint="nodes", status=200, nbytes=1, duration_ms=1, outcome="ok",
           when=now - dt.timedelta(seconds=5))
    conn.commit()
    assert summary(conn)["min_gap_seconds"] == pytest.approx(10.0, abs=0.01)


@requires_db
def test_recent_returns_rows_newest_first(conn):
    now = dt.datetime.now(dt.timezone.utc)
    record(conn, endpoint="nodes", status=200, nbytes=1, duration_ms=1, outcome="ok",
           when=now - dt.timedelta(hours=2))
    record(conn, endpoint="ways", status=200, nbytes=1, duration_ms=1, outcome="ok",
           when=now - dt.timedelta(hours=1))
    conn.commit()
    rows = recent(conn, limit=10)
    assert [r["endpoint"] for r in rows] == ["ways", "nodes"]


@requires_db
def test_csv_export_is_quotable_evidence(conn):
    record(conn, endpoint="nodes", status=200, nbytes=42, duration_ms=110, outcome="ok")
    conn.commit()
    text = as_csv(recent(conn, limit=100))
    header, first = text.strip().splitlines()
    assert header == "timestamp,endpoint,status,bytes,duration_ms,outcome"
    assert ",nodes,200,42,110,ok" in first


@requires_db
def test_empty_database_reports_zero_not_error(conn):
    s = summary(conn)
    assert s["total"]["requests"] == 0
    assert s["min_gap_seconds"] is None


@requires_db
def test_summary_separates_current_behaviour_from_history(conn):
    now = dt.datetime.now(dt.timezone.utc)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO request_log (requested_at, endpoint, status, bytes, duration_ms, outcome)
                       VALUES (%s,'nodes',200,1,1,'ok')""", (now - dt.timedelta(days=3),))
        cur.execute("""INSERT INTO request_log (requested_at, endpoint, status, bytes, duration_ms, outcome)
                       VALUES (%s,'nodes',200,1,1,'ok')""", (now - dt.timedelta(days=3) + dt.timedelta(seconds=1),))
        cur.execute("""INSERT INTO request_log (requested_at, endpoint, status, bytes, duration_ms, outcome)
                       VALUES (%s,'nodes',200,1,1,'ok')""", (now - dt.timedelta(minutes=40),))
        cur.execute("""INSERT INTO request_log (requested_at, endpoint, status, bytes, duration_ms, outcome)
                       VALUES (%s,'nodes',200,1,1,'ok')""", (now - dt.timedelta(minutes=30),))
    conn.commit()
    s = summary(conn)
    assert s["min_gap_seconds"] == 1.0, "history keeps its breach"
    assert s["min_gap_recent_seconds"] == 600.0
    assert s["floor_violations"] == 1
    assert s["last_violation"] is not None


@requires_db
def test_summary_reports_the_window_since_the_last_breach(conn):
    now = dt.datetime.now(dt.timezone.utc)
    with conn.cursor() as cur:
        for seconds in (0, 1):
            cur.execute("""INSERT INTO request_log (requested_at, endpoint, status, bytes, duration_ms, outcome)
                           VALUES (%s,'nodes',200,1,1,'ok')""",
                        (now - dt.timedelta(hours=2) + dt.timedelta(seconds=seconds),))
        for minutes in (50, 40, 30):
            cur.execute("""INSERT INTO request_log (requested_at, endpoint, status, bytes, duration_ms, outcome)
                           VALUES (%s,'nodes',200,1,1,'ok')""",
                        (now - dt.timedelta(minutes=minutes),))
    conn.commit()
    g = summary(conn)["gaps"]["since_last_breach"]
    assert g["violations"] == 0
    assert g["min_gap"] == 600.0
    assert g["after"] is not None


@requires_db
def test_since_last_breach_is_absent_when_there_was_never_one(conn):
    now = dt.datetime.now(dt.timezone.utc)
    with conn.cursor() as cur:
        for minutes in (30, 20):
            cur.execute("""INSERT INTO request_log (requested_at, endpoint, status, bytes, duration_ms, outcome)
                           VALUES (%s,'nodes',200,1,1,'ok')""",
                        (now - dt.timedelta(minutes=minutes),))
    conn.commit()
    assert "since_last_breach" not in summary(conn)["gaps"]
