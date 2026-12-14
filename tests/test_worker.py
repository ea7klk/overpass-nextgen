"""Worker: ingest advances the cursor, feed gaps do not raise."""
import pytest
from overpass_nextgen.config import load_config
from overpass_nextgen.worker import ingest_once, claim
from tests.conftest import requires_db, DATABASE_URL

pytestmark = requires_db
PREFIX = "communication:amateur_radio"


@pytest.fixture()
def config(tmp_path):
    import json
    p = tmp_path / "c.json"
    p.write_text(json.dumps({
        "tag_key_prefix": PREFIX,
        "database_url": DATABASE_URL,
        "state_dir": str(tmp_path / "state"),
        "minute_base_url": "https://example.invalid/minute",
        "osm_api_base": "https://example.invalid/api/0.6",
        "osm_api_user_agent": "test",
        "osm_api_referer": "https://example.org",
        "request_interval_min_seconds": 60,
        "request_interval_max_seconds": 240,
    }))
    return load_config(p), tmp_path / "state"


def test_feed_gap_returns_none_without_raising(conn, config, monkeypatch):
    from overpass_nextgen.db import set_state
    from overpass_nextgen import fetch
    set_state(conn, 100, "2026-01-01T00:00:00Z"); conn.commit()
    cfg, state_dir = config
    def boom(*a, **k):
        raise fetch.FeedError("not yet")
    monkeypatch.setattr("overpass_nextgen.worker.fetch_state", boom)
    assert ingest_once(conn, cfg, state_dir) is None

def test_ingest_applies_and_advances(conn, config, monkeypatch):
    from overpass_nextgen.db import set_state, get_state
    import shutil
    from pathlib import Path
    from overpass_nextgen.fetch import RemoteState
    set_state(conn, 100, "2026-01-01T00:00:00Z"); conn.commit()
    cfg, state_dir = config
    fixture = Path("tests/fixtures/radio-way.osc")
    monkeypatch.setattr("overpass_nextgen.worker.fetch_state",
                        lambda *a, **k: RemoteState(101, "2026-01-01T00:01:00Z"))
    def fake_diff(base, seq, dest, timeout=30):
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(fixture, dest)
        return dest
    monkeypatch.setattr("overpass_nextgen.worker.fetch_diff", fake_diff)
    out = ingest_once(conn, cfg, state_dir)
    assert out.sequence == 101
    assert get_state(conn)[0] == 101
    assert "way:100" in out.queued or "way:100" in out.applied

def test_queue_claim_returns_due_items(conn, config):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO enrichment_queue (key, version, first_seen) VALUES ('way:1', 3, 5)")
    conn.commit()
    assert claim(conn) == ("way:1", 3)


def test_ingest_alone_never_calls_the_osm_api(conn, config, monkeypatch):
    """Ingestion depends only on planet.osm, which is the sanctioned bulk path.

    This is what allows the pipeline to be enabled before the OWG has answered:
    diffs are applied, and any root needing enrichment is queued rather than
    fetched. If this test ever fails, enabling ingest would start making
    unsanctioned API calls.
    """
    import shutil
    from pathlib import Path
    from overpass_nextgen.db import set_state, get_state
    from overpass_nextgen.fetch import RemoteState

    set_state(conn, 100, "2026-01-01T00:00:00Z"); conn.commit()
    cfg, state_dir = config
    fixture = Path("tests/fixtures/radio-way.osc")

    monkeypatch.setattr("overpass_nextgen.worker.fetch_state",
                        lambda *a, **k: RemoteState(101, "2026-01-01T00:01:00Z"))

    def fake_diff(base, seq, dest, timeout=30):
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(fixture, dest)
        return dest
    monkeypatch.setattr("overpass_nextgen.worker.fetch_diff", fake_diff)

    def explode(*a, **k):
        raise AssertionError("ingest made an OSM API call")
    monkeypatch.setattr("overpass_nextgen.resolve.ApiClient._transport", explode)
    monkeypatch.setattr("urllib.request.urlopen", explode)

    out = ingest_once(conn, cfg, state_dir)          # no resolver, as in mode=ingest
    assert out is not None
    assert get_state(conn)[0] == 101, "cursor advanced without the API"
    # node 9 is a tagged node with no references, so it needs nothing and is
    # applied immediately. way 100 references three absent nodes, so it is
    # queued rather than fetched.
    assert out.applied == ["node:9"]
    assert out.queued == ["way:100"]
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM enrichment_queue")
        assert cur.fetchone()[0] == 1


def test_mode_comes_from_environment(monkeypatch, tmp_path):
    import overpass_nextgen.worker as w
    from types import SimpleNamespace
    monkeypatch.setenv("WORKER_MODE", "ingest")
    monkeypatch.setenv("WORKER_ENABLED", "1")
    cfg = SimpleNamespace(state_dir=tmp_path,
                          request_interval_min_seconds=60,
                          request_interval_max_seconds=240,
                          database_url="x", osm_api_base="x", osm_api_user_agent="x",
                          osm_api_referer="x", osm_api_max_connections=2,
                          osm_api_batch_size=500, http_timeout_seconds=30,
                          tag_key_prefix="p", minute_base_url="x")
    monkeypatch.setattr(w, "load_config", lambda p: cfg)
    seen = {}
    monkeypatch.setattr(w, "apply_schema", lambda conn: None)
    def fake_connect(url):
        seen["connected"] = True
        raise RuntimeError("stop")
    monkeypatch.setattr(w, "connect", fake_connect)
    with pytest.raises(RuntimeError, match="stop"):
        w.run(None, "x.json", once=True)
    assert seen.get("connected"), "run() proceeded past the gate"

def test_invalid_mode_is_rejected(monkeypatch):
    import overpass_nextgen.worker as w
    monkeypatch.setenv("WORKER_MODE", "everything")
    with pytest.raises(ValueError, match="WORKER_MODE"):
        w.run(None, "x.json", once=True)


# --- resolve_one must not throw work away --------------------------------

class StubClient:
    """Only what resolve_one touches."""

    def __init__(self, objects):
        self.objects = objects
        self.calls = []

    def full(self, kind, object_id):
        self.calls.append((kind, object_id))
        return list(self.objects)


def _state(conn):
    from overpass_nextgen.db import set_state
    set_state(conn, 1, "2026-01-01T00:00:00Z")
    conn.commit()


def _queue(conn, key, version=1):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO enrichment_queue (key, version, first_seen)"
                    " VALUES (%s, %s, 1) ON CONFLICT (key) DO NOTHING", (key, version))
    conn.commit()


def _queued(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT key FROM enrichment_queue ORDER BY key")
        return [r[0] for r in cur.fetchall()]


def test_unfinished_resolution_stays_queued(conn, config):
    """apply_diff re-queues what it could not write; dequeuing would erase that.

    The queue entry is deleted unconditionally after the apply, so an object
    that was resolved but still could not be written -- because its members are
    themselves missing -- was silently abandoned and never retried.
    """
    from overpass_nextgen.worker import resolve_one
    from tests.test_writer import relation

    _state(conn)
    _queue(conn, "relation:60", version=1)
    # the relation resolves, but its member way does not exist anywhere
    client = StubClient([relation(60, [("way", 999)])])

    resolve_one(conn, config[0], "relation:60", 1, client)

    assert _queued(conn) == ["relation:60"], "outstanding work must remain queued"
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM osm_relation WHERE id = 60")
        assert cur.fetchone()[0] == 0


def test_resolution_still_runs_when_a_newer_version_is_present(conn, config):
    """A newer row is not evidence that the object is complete.

    Diffs update relations without necessarily restoring a member that went
    missing, so skipping the fetch on version alone leaves the object short of
    its own member_count forever.
    """
    from overpass_nextgen.worker import resolve_one
    from tests.test_writer import relation

    with conn.cursor() as cur:
        cur.execute("INSERT INTO osm_relation (id, version, member_count, retained)"
                    " VALUES (60, 9, 1, true)")
        cur.execute("INSERT INTO relation_member (rel_id,pos,type,ref) VALUES (60,0,'w',999)")
    conn.commit()
    _state(conn)
    _queue(conn, "relation:60", version=1)

    client = StubClient([relation(60, [("way", 10)], {"communication:amateur_radio:pota": "X"})])
    resolve_one(conn, config[0], "relation:60", 1, client)

    assert client.calls == [("relation", 60)], "the fetch must still happen"


def test_finished_resolution_leaves_the_queue_empty(conn, config):
    from overpass_nextgen.worker import resolve_one
    from tests.test_writer import way, node

    _state(conn)
    _queue(conn, "way:10", version=1)
    client = StubClient([way(10, [1], {"communication:amateur_radio:pota": "X"}),
                         node(1, 50.0, 7.0)])
    resolve_one(conn, config[0], "way:10", 1, client)

    assert _queued(conn) == []


def test_worker_reserves_api_slots_globally(config, monkeypatch, tmp_path):
    """The worker must not use a per-process limiter.

    Two processes with private limiters interleave and halve the interval --
    which is how the request log came to contain 0.3 s gaps while every process
    believed it was honouring ten seconds.
    """
    from overpass_nextgen import worker
    from overpass_nextgen.limiter import DatabaseLimiter

    captured = {}

    class FakeClient:
        def __init__(self, **kw):
            captured.update(kw)

    monkeypatch.setattr(worker, "ApiClient", FakeClient)
    monkeypatch.setattr(worker, "claim", lambda conn: None)
    monkeypatch.setattr(worker, "ingest_once", lambda *a, **k: None)
    monkeypatch.setenv("WORKER_ENABLED", "1")

    assert worker.run("resolve", tmp_path / "c.json", once=True) == 0
    assert isinstance(captured["limiter"], DatabaseLimiter)


def test_unfinished_resolution_backs_off_instead_of_spinning(conn, config):
    """An object that cannot be completed must not be re-claimed immediately.

    claim() returns the oldest entry whose next_try_at has passed. Leaving
    next_try_at untouched after a resolution that could not write the object
    means the very next loop iteration picks the same key again -- the same
    fetch, every ten seconds, forever. That is a hot loop of API requests for an
    object that may never be satisfiable.
    """
    import datetime as dt
    from overpass_nextgen.worker import resolve_one
    from tests.test_writer import relation

    _state(conn)
    _queue(conn, "relation:60", version=1)
    client = StubClient([relation(60, [("way", 999)])])   # member way does not exist

    resolve_one(conn, config[0], "relation:60", 1, client)

    with conn.cursor() as cur:
        cur.execute("SELECT attempts, next_try_at, last_error FROM enrichment_queue"
                    " WHERE key = 'relation:60'")
        attempts, next_try_at, last_error = cur.fetchone()
    assert attempts == 1, "the attempt must be counted"
    assert next_try_at > dt.datetime.now(dt.timezone.utc), "it must wait before retrying"
    assert last_error and "incomplete" in last_error.lower()

    # and the worker must not pick it up on the next pass
    from overpass_nextgen.worker import claim
    assert claim(conn) is None, "the entry must not be immediately reclaimable"


def test_repeated_failures_widen_the_delay(conn, config):
    """Backoff has to grow, or a permanent failure still costs a request a minute."""
    from overpass_nextgen.worker import resolve_one
    from tests.test_writer import relation

    _state(conn)
    _queue(conn, "relation:60", version=1)
    client = StubClient([relation(60, [("way", 999)])])
    waits = []
    for _ in range(3):
        with conn.cursor() as cur:
            cur.execute("UPDATE enrichment_queue SET next_try_at = now() WHERE key='relation:60'")
        conn.commit()
        resolve_one(conn, config[0], "relation:60", 1, client)
        with conn.cursor() as cur:
            cur.execute("SELECT extract(epoch FROM next_try_at - now()) FROM enrichment_queue"
                        " WHERE key='relation:60'")
            waits.append(float(cur.fetchone()[0]))
    assert waits[0] < waits[1] < waits[2], waits
