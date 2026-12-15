"""Nightly compaction: runs VACUUM FULL, records the result and a size sample."""
import json

import pytest

from tests.conftest import requires_db, DATABASE_URL
from overpass_nextgen import compact


@requires_db
def test_compact_reclaims_and_records(conn):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO osm_node (id, lat, lon, retained) VALUES (1, 50.0, 7.0, true)")
        cur.execute("DELETE FROM osm_node WHERE id = 1")
        cur.execute("INSERT INTO osm_node (id, lat, lon, retained) VALUES (2, 50.0, 7.0, true)")
    conn.commit()

    result = compact.compact(DATABASE_URL)
    assert result["ok"] is True
    assert result["duration_ms"] >= 0
    assert result["size_after"] > 0

    with conn.cursor() as cur:
        cur.execute("""SELECT ok, size_before, size_after, duration_ms
                         FROM maintenance_log ORDER BY ran_at DESC LIMIT 1""")
        row = cur.fetchone()
        cur.execute("SELECT count(*) FROM database_sample WHERE source = 'compact'")
        samples = cur.fetchone()[0]
    assert row[0] is True
    assert row[1] and row[2] and row[3] >= 0
    assert samples >= 1


@requires_db
def test_compact_is_reported_by_database_report_and_page(conn):
    from overpass_nextgen.inventory import database_report
    from tests.conftest import shim_client
    from overpass_nextgen.db import set_state

    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    conn.commit()
    compact.compact(DATABASE_URL)
    report = database_report(conn)
    assert report["maintenance"] is not None
    assert report["maintenance"]["ok"] is True
    with shim_client() as c:
        body = c.get("/database").text
    assert "Nightly compaction" in body
    assert "VACUUM (FULL, ANALYZE)" in body


@requires_db
def test_compact_cli_uses_config(tmp_path):
    config = tmp_path / "c.json"
    config.write_text(json.dumps({
        "tag_key_prefix": "communication:amateur_radio",
        "database_url": DATABASE_URL,
        "state_dir": str(tmp_path / "state"),
        "minute_base_url": "https://example.invalid/minute",
        "overpass_base_url": "https://overpass.openstreetmap.fr/api/interpreter",
        "overpass_user_agent": "test",
        "overpass_referer": "https://example.org",
        "overpass_contact": "a@example.org",
    }))
    assert compact.main(["--config", str(config)]) == 0
