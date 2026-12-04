import json
from pathlib import Path
import pytest
from overpass_nextgen.bootstrap import BootstrapError, pbf_header, load_xml
from tests.conftest import requires_db

FIX = Path(__file__).parent / "fixtures"

def test_pbf_without_sequence_is_refused(tmp_path, monkeypatch):
    import subprocess
    def fake_run(*a, **k):
        class R: stdout = json.dumps({"header": {"option": {
            "osmosis_replication_timestamp": "2026-12-03T14:58:39Z"}}})
        return R()
    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(BootstrapError, match="sequence"):
        pbf_header(tmp_path / "x.pbf")

def test_pbf_with_sequence_parsed(tmp_path, monkeypatch):
    import subprocess
    def fake_run(*a, **k):
        class R: stdout = json.dumps({"header": {"option": {
            "osmosis_replication_sequence_number": "7399363",
            "osmosis_replication_timestamp": "2026-12-03T14:58:39Z"}}})
        return R()
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert pbf_header(tmp_path / "x.pbf") == (7399363, "2026-12-03T14:58:39Z")

@requires_db
def test_load_xml_populates_schema(conn):
    counts = load_xml(conn, FIX / "radio-way.osc", "communication:amateur_radio")
    conn.commit()
    assert counts["way"] == 2 and counts["node"] == 1  # node 10 is a delete
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM osm_way WHERE retained")
        assert cur.fetchone()[0] == 1
