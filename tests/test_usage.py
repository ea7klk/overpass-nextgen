"""Usage logging: every OSM API request must be recorded and reported.

The OWG email promises "volume logging, so I can show you actual usage if you
ask". That is a commitment, so it is tested: if a request can be made without
leaving a row, the promise is not kept.
"""
import datetime as dt
import pytest
from tests.conftest import requires_db, DATABASE_URL
from overpass_nextgen.db import reset_schema
from overpass_nextgen.limiter import SpacedLimiter
from overpass_nextgen.resolve import ApiClient, resolve_refs
from overpass_nextgen.usage import record, summary, recent, as_csv

NODE_XML = b"""<?xml version="1.0"?><osm version="0.6">
<node id="1" version="2" lat="50.0" lon="7.0"/></osm>"""


def make_client(rows, **kw):
    class C(ApiClient):
        def _transport(self, url):
            rows.append(url)
            return NODE_XML
    kw.setdefault("base_url", "https://api.example.org/api/0.6")
    kw.setdefault("user_agent", "overpass-nextgen/test")
    kw.setdefault("referer", "https://example.org")
    kw.setdefault("limiter", SpacedLimiter(10.0, clock=lambda: 0.0, sleep=lambda s: None))
    return C(**kw)


@requires_db
def test_every_request_is_recorded(conn):
    recorded = []
    client = make_client([], on_request=lambda r: recorded.append(r))
    resolve_refs(client, ["node:1"])
    assert len(recorded) == 1
    assert recorded[0]["endpoint"] == "nodes"
    assert recorded[0]["status"] == 200
    assert recorded[0]["nbytes"] > 0

@requires_db
def test_failures_are_recorded_with_outcome(conn):
    from overpass_nextgen.resolve import RefNotFound
    recorded = []
    class C(ApiClient):
        def _transport(self, url):
            raise RefNotFound("gone")
    c = C(base_url="https://x/api/0.6", user_agent="t", referer="r",
          limiter=SpacedLimiter(10.0, clock=lambda: 0.0, sleep=lambda s: None),
          on_request=lambda r: recorded.append(r))
    with pytest.raises(RefNotFound):
        resolve_refs(c, ["node:9"])
    assert recorded[0]["outcome"] == "not_found"
    assert recorded[0]["status"] == 404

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
    """Proves the 10-second floor is being honoured, which is the point."""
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


def test_request_report_entry_feeds_record_directly(conn):
    """The reporter's entry must be accepted by record() without translation.

    It is not: the reporter emits "bytes" and record() takes "nbytes". The
    worker wraps the call in a bare except so the TypeError is swallowed and
    request_log stays empty -- the volume the OWG email promises to report would
    have been silently unavailable, and nothing failed loudly enough to notice.
    """
    from overpass_nextgen.resolve import ApiClient
    from overpass_nextgen.limiter import SpacedLimiter
    from tests.test_resolve import NODE_XML

    class Client(ApiClient):
        def _transport(self, url):
            return NODE_XML

    captured = []
    c = Client(base_url="https://api.example.org/api/0.6", user_agent="t",
               referer="https://example.org",
               limiter=SpacedLimiter(10.0, clock=lambda: 0.0, sleep=lambda s: None),
               on_request=captured.append)
    c.batch("node", [1, 2])

    assert captured, "the client must report its requests"
    entry = captured[0]
    # exact call shape the worker uses
    record(conn, **entry)
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT endpoint, status, bytes, outcome FROM request_log")
        row = cur.fetchone()
    assert row[0] == "nodes" and row[1] == 200 and row[2] > 0 and row[3] == "ok"
