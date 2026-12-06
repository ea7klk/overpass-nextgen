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


def _stub_header(monkeypatch, sequence=7399363, timestamp="2026-12-03T14:58:39Z"):
    import subprocess
    def fake_run(*a, **k):
        class R:
            stdout = json.dumps({"header": {"option": {
                "osmosis_replication_sequence_number": str(sequence),
                "osmosis_replication_timestamp": timestamp}}})
        return R()
    monkeypatch.setattr(subprocess, "run", fake_run)


@requires_db
def test_second_run_without_force_reports_rather_than_failing(conn, monkeypatch):
    """A re-run must exit cleanly, or a Job re-applied by hand crashloops.

    The issue specifies exit 0 with "already bootstrapped"; the old code raised
    BootstrapError instead, and told the operator to use a --force flag that did
    not exist.
    """
    from overpass_nextgen import bootstrap as boot

    load_xml(conn, FIX / "radio-way.osc", "communication:amateur_radio")
    conn.commit()
    _stub_header(monkeypatch)
    monkeypatch.setattr(boot, "connect", lambda url: conn)

    def explode(*a, **k):
        raise AssertionError("extracted the PBF before checking for existing data")

    monkeypatch.setattr(boot, "extract", explode)
    result = boot.bootstrap("postgresql://unused", Path("x.pbf"),
                            "communication:amateur_radio")
    assert result["already_bootstrapped"] is True
    assert result["objects"] >= 1


@requires_db
def test_force_rebuilds_a_non_empty_database(conn, monkeypatch):
    """--force is the documented recovery path; it has to actually run.

    The whole recovery story is "re-download a PBF and re-bootstrap", so this
    flag not existing meant the only way back from a damaged dataset was to drop
    the schema by hand.
    """
    from overpass_nextgen import bootstrap as boot

    load_xml(conn, FIX / "radio-way.osc", "communication:amateur_radio")
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM osm_way")
        assert cur.fetchone()[0] >= 1

    import subprocess as real_subprocess

    def fake_run(args, *a, **k):
        # `osmium fileinfo` reads the header; `osmium cat` just writes a file.
        class R:
            stdout = json.dumps({"header": {"option": {
                "osmosis_replication_sequence_number": "7399363",
                "osmosis_replication_timestamp": "2026-12-03T14:58:39Z"}}})
        return R()

    # bootstrap() closes the connection it is given; these assertions need the
    # fixture's connection afterwards, so give it one whose close() is a no-op.
    class KeepOpen:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def close(self):
            self._inner.rollback()

    monkeypatch.setattr(boot, "connect", lambda url: KeepOpen(conn))
    monkeypatch.setattr(boot, "extract", lambda *a, **k: None)
    monkeypatch.setattr(boot.subprocess, "run", fake_run)
    monkeypatch.setattr(boot, "load_xml",
                        lambda c, path, prefix: {"node": 0, "way": 0, "relation": 0})

    result = boot.bootstrap("postgresql://unused", Path("x.pbf"),
                            "communication:amateur_radio", force=True)
    assert result["sequence"] == 7399363
    assert "already_bootstrapped" not in result
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM osm_way")
        assert cur.fetchone()[0] == 0, "force did not clear the previous dataset"
        cur.execute("SELECT sequence FROM replication_state")
        assert cur.fetchone()[0] == 7399363
    conn.rollback()
