"""Worker: ingest diffs; drain the enrichment queue one Overpass key at a time."""
import datetime as dt
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from overpass_nextgen.config import load_config
from overpass_nextgen.backoff import retry_delay
from overpass_nextgen.resolve import OverpassError
from overpass_nextgen.worker import QueueItem, claim, ingest_once, resolve_one
from tests.conftest import requires_db, DATABASE_URL
from tests.test_writer import node as wnode, relation as wrelation, way as wway

pytestmark = requires_db
PREFIX = "communication:amateur_radio"


@pytest.fixture()
def config(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({
        "tag_key_prefix": PREFIX,
        "database_url": DATABASE_URL,
        "state_dir": str(tmp_path / "state"),
        "minute_base_url": "https://example.invalid/minute",
        "overpass_base_url": "https://overpass.openstreetmap.fr/api/interpreter",
        "overpass_user_agent": "overpass-nextgen/test (+https://example.org; a@example.org)",
        "overpass_referer": "https://example.org",
        "overpass_contact": "a@example.org",
        "request_interval_min_seconds": 60,
        "request_interval_max_seconds": 240,
    }))
    return load_config(p), tmp_path / "state", p


class StubClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def fetch_one(self, kind, object_id, *, target=None, attempt=0):
        self.calls.append((kind, object_id, target, attempt))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return list(item)


class StubLimiter:
    def __init__(self):
        self.successes = 0

    def note_success(self):
        self.successes += 1


def _state(conn, seq=1):
    from overpass_nextgen.db import set_state
    set_state(conn, seq, "2026-01-01T00:00:00Z")
    conn.commit()


def _queue(conn, key, version=1, first_seen=1, attempts=0, due_offset="-1 second"):
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO enrichment_queue
                 (key, version, first_seen, attempts, next_try_at)
               VALUES (%s, %s, %s, %s, now() + %s::interval)
               ON CONFLICT (key) DO UPDATE SET version = EXCLUDED.version""",
            (key, version, first_seen, attempts, due_offset))
    conn.commit()


def _queued(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT key FROM enrichment_queue ORDER BY key")
        return [r[0] for r in cur.fetchall()]


def _row(conn, key):
    with conn.cursor() as cur:
        cur.execute(
            """SELECT version, first_seen, attempts,
                      extract(epoch FROM next_try_at - now()), last_error
                 FROM enrichment_queue WHERE key = %s""", (key,))
        return cur.fetchone()


# --- ingest ---------------------------------------------------------------

def test_feed_gap_returns_none_without_raising(conn, config, monkeypatch):
    from overpass_nextgen import fetch
    _state(conn, 100)
    cfg, state_dir, _ = config

    def boom(*a, **k):
        raise fetch.FeedError("not yet")
    monkeypatch.setattr("overpass_nextgen.worker.fetch_state", boom)
    assert ingest_once(conn, cfg, state_dir) is None


def test_ingest_applies_and_advances(conn, config, monkeypatch):
    from overpass_nextgen.db import get_state
    from overpass_nextgen.fetch import RemoteState
    _state(conn, 100)
    cfg, state_dir, _ = config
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


def test_ingest_alone_never_contacts_overpass(conn, config, monkeypatch):
    from overpass_nextgen.fetch import RemoteState
    _state(conn, 100)
    cfg, state_dir, _ = config
    fixture = Path("tests/fixtures/radio-way.osc")
    monkeypatch.setattr("overpass_nextgen.worker.fetch_state",
                        lambda *a, **k: RemoteState(101, "2026-01-01T00:01:00Z"))

    def fake_diff(base, seq, dest, timeout=30):
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(fixture, dest)
        return dest
    monkeypatch.setattr("overpass_nextgen.worker.fetch_diff", fake_diff)

    def explode(*a, **k):
        raise AssertionError("ingest made an Overpass request")
    monkeypatch.setattr("overpass_nextgen.resolve.OverpassClient._transport", explode)
    monkeypatch.setattr("urllib.request.urlopen", explode)

    out = ingest_once(conn, cfg, state_dir)
    assert out is not None
    assert out.applied == ["node:9"]
    assert out.queued == ["way:100"]
    assert _queued(conn) == ["way:100"]


# --- claim ----------------------------------------------------------------

def test_queue_claim_returns_a_full_queue_item(conn, config):
    _state(conn)
    _queue(conn, "way:1", version=3, first_seen=5)
    assert claim(conn) == QueueItem(key="way:1", version=3, first_seen=5, attempts=0)


def test_claim_puts_due_retries_before_new_items(conn, config):
    _state(conn)
    _queue(conn, "way:1", version=1, due_offset="-5 minutes")
    _queue(conn, "way:2", version=1, attempts=1, due_offset="-2 minutes")
    assert claim(conn).key == "way:2"


def test_claim_returns_none_for_future_rows(conn, config):
    _state(conn)
    _queue(conn, "way:1", version=1, due_offset="1 hour")
    assert claim(conn) is None


# --- worker run wiring ----------------------------------------------------

def test_mode_comes_from_environment(monkeypatch, tmp_path):
    import overpass_nextgen.worker as w
    monkeypatch.setenv("WORKER_MODE", "ingest")
    monkeypatch.setenv("WORKER_ENABLED", "1")
    cfg = SimpleNamespace(
        state_dir=tmp_path, request_interval_min_seconds=60,
        request_interval_max_seconds=240,
        database_url="x", overpass_base_url="https://overpass.example/api/interpreter",
        overpass_user_agent="x", overpass_referer="x", overpass_contact="x",
        http_timeout_seconds=30, retry_initial_seconds=15,
        retry_max_seconds=900, retry_jitter_seconds=10,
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


def test_worker_wires_overpass_client_and_global_gates(config, monkeypatch):
    import overpass_nextgen.worker as worker
    cfg, state_dir, path = config
    captured = {}

    class FakeLimiter:
        def __init__(self, connect, min_interval, max_interval=None, rng=None):
            captured["limiter"] = (min_interval, max_interval)

        def ready(self):
            return False

        def close(self):
            pass

    class FakeGate:
        def __init__(self, connect):
            captured["gate"] = True

        def try_acquire(self):
            return False

        def release(self):
            pass

        def close(self):
            pass

    class FakeClient:
        def __init__(self, **kw):
            captured["client"] = kw

    monkeypatch.setattr(worker, "DatabaseLimiter", FakeLimiter)
    monkeypatch.setattr(worker, "SingleFlight", FakeGate)
    monkeypatch.setattr(worker, "OverpassClient", FakeClient)
    monkeypatch.setattr(worker, "claim", lambda conn: None)
    monkeypatch.setattr(worker, "ingest_once", lambda *a, **k: None)
    monkeypatch.setattr(worker, "record_sample", lambda *a, **k: False)
    monkeypatch.setenv("WORKER_ENABLED", "1")

    assert worker.run("resolve", path, once=True) == 0
    assert captured["limiter"] == (60.0, 240.0)
    assert captured["gate"] is True
    client = captured["client"]
    assert client["base_url"] == "https://overpass.openstreetmap.fr/api/interpreter"
    assert client["contact"] == "a@example.org"
    assert client["referer"] == "https://example.org"


# --- resolve_one: success, retries, versions, one-level cascade ----------

def test_unfinished_resolution_is_requeued_to_wait_for_children(conn, config):
    cfg, _, _ = config
    _state(conn)
    _queue(conn, "relation:60", version=1, first_seen=1)
    client = StubClient([[wrelation(60, [("way", 999)])]])
    limiter = StubLimiter()

    assert resolve_one(conn, cfg, claim(conn), None, client, limiter) is False

    assert _queued(conn) == ["relation:60"]
    version, first_seen, attempts, wait, error = _row(conn, "relation:60")
    assert attempts == 0, "a successful transport does not burn the retry schedule"
    assert wait > 0, "it must wait while children run"
    assert "incomplete" in error.lower()
    assert limiter.successes == 1
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM osm_relation WHERE id = 60")
        assert cur.fetchone()[0] == 0


def test_resolution_still_runs_with_a_newer_row_present(conn, config):
    cfg, _, _ = config
    with conn.cursor() as cur:
        cur.execute("INSERT INTO osm_relation (id, version, member_count, retained)"
                    " VALUES (60, 9, 1, true)")
        cur.execute("INSERT INTO relation_member (rel_id,pos,type,ref) VALUES (60,0,'w',999)")
    conn.commit()
    _state(conn)
    _queue(conn, "relation:60", version=1)
    client = StubClient([[wrelation(60, [("way", 10)], {"communication:amateur_radio:pota": "X"})]])
    resolve_one(conn, cfg, claim(conn), None, client, StubLimiter())
    assert client.calls == [("relation", 60, "relation:60", 1)]


def test_finished_resolution_leaves_the_queue_empty(conn, config):
    cfg, _, _ = config
    _state(conn)
    _queue(conn, "way:10", version=1)
    client = StubClient([[wway(10, [1], {"communication:amateur_radio:pota": "X"}),
                          wnode(1, 50.0, 7.0)]])
    limiter = StubLimiter()
    assert resolve_one(conn, cfg, claim(conn), None, client, limiter) is True
    assert _queued(conn) == []
    assert limiter.successes == 1


def test_one_level_cascade_queues_children_then_writes_each_target(conn, config):
    """relation -> way -> nodes, strictly one queued key per request."""
    cfg, _, _ = config
    _state(conn)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO update_log (sequence, observed_at)
                       VALUES (1, '2026-01-01T00:00:00Z')""")
    conn.commit()
    _queue(conn, "relation:60", version=1, first_seen=1)

    # First request: relation + its direct member way, but not the way's nodes.
    rel = wrelation(60, [("way", 999)])
    way = wway(999, [1])
    client = StubClient([[rel, way]])
    limiter = StubLimiter()
    resolve_one(conn, cfg, claim(conn), None, client, limiter)
    assert client.calls == [("relation", 60, "relation:60", 1)]
    assert _queued(conn) == ["relation:60", "way:999"]
    assert _row(conn, "relation:60")[2] == 0
    # the child inherits the parent's first_seen and is due immediately
    version, first_seen, attempts, wait, _ = _row(conn, "way:999")
    assert first_seen == 1 and attempts == 0 and wait <= 1

    # Second request: the way and its nodes; the way is written by itself.
    client2 = StubClient([[wway(999, [1]), wnode(1, 50.0, 7.0)]])
    item = claim(conn)
    assert item.key == "way:999"
    assert resolve_one(conn, cfg, item, None, client2, limiter) is True
    assert _queued(conn) == ["relation:60"]
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM osm_way")
        assert cur.fetchall() == [(999,)]
        cur.execute("SELECT dependencies_fetched FROM update_log WHERE sequence=1")
        assert cur.fetchone()[0] == 1, "way fetch credited to the original update"

    # Third request: the relation again, now that its member exists.
    with conn.cursor() as cur:
        cur.execute("UPDATE enrichment_queue SET next_try_at = now() WHERE key='relation:60'")
    conn.commit()
    client3 = StubClient([[wrelation(60, [("way", 999)]), wway(999, [1])]])
    assert resolve_one(conn, cfg, claim(conn), None, client3, limiter) is True
    assert _queued(conn) == []
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM osm_relation")
        assert cur.fetchall() == [(60,)]
        cur.execute("SELECT dependencies_fetched FROM update_log WHERE sequence=1")
        assert cur.fetchone()[0] == 2


def test_repeated_failures_follow_the_doubling_schedule(conn, config):
    cfg, _, _ = config
    _state(conn)
    _queue(conn, "way:10", version=1)
    rng_values = [0.0] * 10

    class ZeroRng:
        def uniform(self, low, high):
            return 0.0

    waits = []
    for attempt in range(3):
        with conn.cursor() as cur:
            cur.execute("UPDATE enrichment_queue SET next_try_at = now() WHERE key='way:10'")
        conn.commit()
        client = StubClient([OverpassError("HTTP 429: slow down", status=429,
                                           outcome="http_429")])
        assert resolve_one(conn, cfg, claim(conn), None, client, StubLimiter(),
                           rng=ZeroRng()) is False
        _, _, attempts, wait, error = _row(conn, "way:10")
        waits.append(wait)
        assert attempts == attempt + 1
        assert "429" in error
    assert waits[0] == pytest.approx(15, abs=1.0)
    assert waits[1] == pytest.approx(30, abs=1.0)
    assert waits[2] == pytest.approx(60, abs=1.0)


def test_retry_after_longer_than_the_schedule_is_honoured(conn, config):
    cfg, _, _ = config
    _state(conn)
    _queue(conn, "way:10", version=1)
    client = StubClient([OverpassError("429", status=429, outcome="http_429",
                                       retry_after=120.0)])

    class ZeroRng:
        def uniform(self, low, high):
            return 0.0

    resolve_one(conn, cfg, claim(conn), None, client, StubLimiter(), rng=ZeroRng())
    _, _, attempts, wait, _ = _row(conn, "way:10")
    assert attempts == 1
    assert wait == pytest.approx(120, abs=1.5)


def test_not_found_response_is_backed_off_not_written(conn, config):
    cfg, _, _ = config
    _state(conn)
    _queue(conn, "way:10", version=1)
    client = StubClient([[]])
    assert resolve_one(conn, cfg, claim(conn), None, client, StubLimiter()) is False
    assert _queued(conn) == ["way:10"]
    _, _, attempts, wait, error = _row(conn, "way:10")
    assert attempts == 1 and wait > 0 and "not found" in error.lower()
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM osm_way WHERE id=10")
        assert cur.fetchone()[0] == 0


def test_stale_overpass_version_is_not_written(conn, config):
    cfg, _, _ = config
    _state(conn)
    _queue(conn, "way:10", version=5)
    old = wway(10, [1], version=4)
    client = StubClient([[old, wnode(1, 50.0, 7.0)]])
    assert resolve_one(conn, cfg, claim(conn), None, client, StubLimiter()) is False
    _, _, attempts, wait, error = _row(conn, "way:10")
    assert attempts == 1 and wait > 0 and "stale" in error.lower()
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM osm_way WHERE id=10")
        assert cur.fetchone()[0] == 0
