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
        "request_interval_seconds": 10,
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
