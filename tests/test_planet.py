"""Resolving queued references from a planet PBF.

The stand-in planet is tests/fixtures/planet.osm.pbf: way 2556770 with its four
nodes, the same real closure a 50 MB extract gave, small enough to commit. Each
test run works on a private copy so the .ready/.state markers it writes do not
touch the repository.
"""
import shutil
import tempfile
from pathlib import Path

import pytest

from tests.conftest import requires_db

from overpass_nextgen import planet as planet_mod
from overpass_nextgen.parse import DiffObject

_FIXTURE = Path(__file__).parent / "fixtures" / "planet.osm.pbf"
WAY = "way:2556770"
HAS_PLANET = _FIXTURE.exists() and shutil.which("osmium") is not None
if HAS_PLANET:
    # A portable copy: the resolver refuses a planet that is not marked
    # complete, and resolves only queue rows at or below its recorded sequence.
    _dir = Path(tempfile.mkdtemp(prefix="planet-test-"))
    PLANET = _dir / "planet.osm.pbf"
    shutil.copy(_FIXTURE, PLANET)
    planet_mod.mark_ready(PLANET)
    planet_mod.write_state(PLANET, 7401202, "2026-12-14T00:00:00Z")
else:
    PLANET = _FIXTURE

needs_planet = pytest.mark.skipif(
    not HAS_PLANET, reason="no planet PBF fixture or osmium on this host")
pytestmark = requires_db


def obj(kind, oid, refs=()):
    return DiffObject(kind=kind, object_id=oid, version=1, action="modify",
                      tags={}, refs=list(refs), element=b"")


# --- id files and closure arithmetic (no planet needed) -------------------

def test_id_line_speaks_osmium():
    assert planet_mod.id_line("way:12345") == "w12345"
    assert planet_mod.id_line("node:7") == "n7"
    assert planet_mod.id_line("relation:99") == "r99"


def test_id_line_rejects_a_bad_key():
    with pytest.raises(ValueError):
        planet_mod.id_line("banana:1")


def test_closure_walks_the_whole_reference_graph():
    by_key = {
        "way:1": obj("way", 1, ["node:10", "node:11"]),
        "node:10": obj("node", 10),
        "node:11": obj("node", 11),
        "node:99": obj("node", 99),          # not referenced
    }
    got = {o.key for o in planet_mod.closure(by_key, "way:1")}
    assert got == {"way:1", "node:10", "node:11"}
    assert "node:99" not in got


def test_closure_survives_a_missing_reference():
    by_key = {"way:1": obj("way", 1, ["node:10"]), "node:10": obj("node", 10)}
    got = {o.key for o in planet_mod.closure(by_key, "way:1")}
    assert got == {"way:1", "node:10"}


# --- lookup against the real PBF -----------------------------------------

@needs_planet
def test_lookup_returns_the_object_and_its_closure(tmp_path):
    out = tmp_path / "out.osm"
    objects = planet_mod.lookup(PLANET, [WAY], out)
    keys = {o.key for o in objects}
    assert WAY in keys
    assert len(objects) == 5, keys
    assert all(o.kind == "node" for o in objects if o.key != WAY)


@needs_planet
def test_lookup_of_a_missing_object_returns_nothing_for_it(tmp_path):
    out = tmp_path / "out.osm"
    objects = planet_mod.lookup(PLANET, ["way:999999999999"], out)
    assert "way:999999999999" not in {o.key for o in objects}


# --- resolve_pending -----------------------------------------------------

@needs_planet
def test_resolve_pending_writes_the_closure_and_clears_the_queue(conn):
    from overpass_nextgen.db import set_state
    set_state(conn, 7401202, "2026-12-14T00:00:00Z")
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO enrichment_queue (key, version, first_seen)
                       VALUES (%s, 35, 1)""", (WAY,))
    conn.commit()

    stats = planet_mod.resolve_pending(conn, "communication:amateur_radio", PLANET)
    assert stats["queued"] == 1 and stats["resolved"] == 1
    assert stats["missing"] == 0

    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM enrichment_queue")
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT count(*) FROM osm_way WHERE id = 2556770")
        assert cur.fetchone()[0] == 1
        cur.execute("""SELECT count(*) FROM osm_node n JOIN way_node w ON w.node_id = n.id
                        WHERE w.way_id = 2556770""")
        assert cur.fetchone()[0] == 4


@needs_planet
def test_resolve_pending_backs_off_when_the_planet_lacks_the_object(conn):
    from overpass_nextgen.db import set_state
    set_state(conn, 7401202, "2026-12-14T00:00:00Z")
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO enrichment_queue (key, version, first_seen)
                       VALUES ('way:999999999999', 1, 1)""")
    conn.commit()

    stats = planet_mod.resolve_pending(conn, "communication:amateur_radio", PLANET)
    assert stats["missing"] == 1 and stats["resolved"] == 0

    with conn.cursor() as cur:
        cur.execute("SELECT attempts, last_error FROM enrichment_queue WHERE key='way:999999999999'")
        attempts, error = cur.fetchone()
        assert attempts == 1 and "not found" in error


@needs_planet
def test_resolve_pending_with_an_empty_queue_does_no_work(conn):
    stats = planet_mod.resolve_pending(conn, "communication:amateur_radio", PLANET)
    assert stats == {"queued": 0, "resolved": 0, "missing": 0, "stale": 0,
                     "incomplete": 0}


def test_resolve_pending_needs_a_recorded_planet_sequence(conn, tmp_path):
    planet = tmp_path / "planet.osm.pbf"
    planet.write_bytes(b"x")
    planet_mod.mark_ready(planet)
    with pytest.raises(planet_mod.PlanetError, match="no recorded sequence"):
        planet_mod.resolve_pending(conn, "communication:amateur_radio", planet)


@needs_planet
def test_resolve_pending_ignores_rows_queued_after_the_planet_sequence(conn, tmp_path):
    from overpass_nextgen.db import set_state
    set_state(conn, 7401202, "2026-12-14T00:00:00Z")
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO enrichment_queue (key, version, first_seen)
                       VALUES (%s, 35, 7401203)""", (WAY,))
    conn.commit()
    stats = planet_mod.resolve_pending(conn, "communication:amateur_radio", PLANET)
    assert stats["queued"] == 0 and stats["resolved"] == 0
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM enrichment_queue")
        assert cur.fetchone()[0] == 1


@needs_planet
def test_resolve_pending_backs_off_when_the_planet_version_is_older(conn):
    from overpass_nextgen.db import set_state
    set_state(conn, 7401202, "2026-12-14T00:00:00Z")
    with conn.cursor() as cur:
        # way 2556770 is v35 in the fixture planet
        cur.execute("""INSERT INTO enrichment_queue (key, version, first_seen)
                       VALUES (%s, 36, 1)""", (WAY,))
    conn.commit()
    stats = planet_mod.resolve_pending(conn, "communication:amateur_radio", PLANET)
    assert stats["stale"] == 1 and stats["resolved"] == 0
    with conn.cursor() as cur:
        cur.execute("SELECT last_error FROM enrichment_queue WHERE key = %s", (WAY,))
        assert "older version 35" in cur.fetchone()[0]


def test_drop_stale_keeps_a_newer_row_from_being_overwritten(conn):
    from overpass_nextgen.writer import upsert
    newer = DiffObject(kind="node", object_id=11, version=5, action="modify",
                       tags={"communication:amateur_radio": "x"}, refs=[], element=b"",
                       lat=3.0, lon=4.0)
    upsert(conn, newer, "communication:amateur_radio")
    conn.commit()

    from_planet_new = DiffObject(kind="node", object_id=11, version=5, action="modify",
                                 tags={}, refs=[], element=b"", lat=3.0, lon=4.0)
    from_planet_old = DiffObject(kind="node", object_id=11, version=2, action="modify",
                                 tags={}, refs=[], element=b"", lat=1.0, lon=2.0)
    kept = planet_mod._drop_stale(conn, [from_planet_new, from_planet_old])
    assert [o.version for o in kept] == [5]


# --- refresh logic (feed mocked) -----------------------------------------

def test_sequence_for_bisects_the_feed(monkeypatch):
    """timestamps rise with the sequence; the search must land on the exact one."""
    from datetime import datetime, timedelta, timezone
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    states = {i: type("S", (), {"timestamp": (base + timedelta(minutes=i)).strftime(
                  "%Y-%m-%dT%H:%M:%SZ")})() for i in range(1, 4001)}
    monkeypatch.setattr(planet_mod, "latest_sequence", lambda base: 4000)
    monkeypatch.setattr(planet_mod, "fetch_state", lambda base, seq: states[seq])
    target = states[2500].timestamp
    assert planet_mod.sequence_for("https://example/minute/", target) == 2500


def test_refresh_applies_only_the_missing_diffs(monkeypatch, tmp_path):
    planet = tmp_path / "planet.osm.pbf"
    planet.write_bytes(b"PLANET")
    planet_mod.mark_ready(planet)
    planet_mod.write_state(planet, 100, "2026-12-01T00:00:00Z")

    fetched = []
    monkeypatch.setattr(planet_mod, "latest_sequence", lambda base: 103)
    monkeypatch.setattr(planet_mod, "fetch_diff",
                        lambda base, seq, dest: (fetched.append(seq), Path(dest).write_text("x"))[1])
    monkeypatch.setattr(planet_mod, "fetch_state",
                        lambda base, seq: type("S", (), {"timestamp": "2026-12-01T00:04:00Z"})())

    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        # apply-changes must write the replacement file it was given.
        out = Path(cmd[cmd.index("-o") + 1])
        out.write_bytes(b"NEWPLANET")
        return type("R", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    monkeypatch.setattr(planet_mod.subprocess, "run", fake_run)
    summary = planet_mod.refresh(planet, "https://example/minute/", workdir=tmp_path / "work")

    assert sorted(fetched) == [101, 102, 103]
    assert summary == {"from": 100, "to": 103, "diffs": 3}
    assert calls and calls[0][0] == "osmium" and calls[0][1] == "apply-changes"
    # osmium cannot infer the output format from a `.pbf.new` suffix, so it
    # has to be named explicitly; and the rewritten file must carry the head
    # timestamp or a lost .state file could not be recovered from its header.
    assert calls[0][calls[0].index("-f") + 1] == "pbf"
    # change files are handed to osmium in sequence order
    planet_at = calls[0].index(str(planet)) if str(planet) in calls[0] else None
    assert planet_at is not None
    changes = calls[0][planet_at + 1:calls[0].index("-o")]
    assert [Path(c).name for c in changes] == [
        "000000101.osc", "000000102.osc", "000000103.osc"]
    assert ("--output-header",
            "osmosis_replication_timestamp=2026-12-01T00:04:00Z") in zip(calls[0], calls[0][1:])
    assert planet.read_bytes() == b"NEWPLANET"
    assert planet_mod.read_state(planet)["sequence"] == 103
    # the scratch diff directory is removed once the planet is written
    assert not list((tmp_path / "work").glob("planet-diffs-*"))


@needs_planet
def test_refresh_runs_osmium_for_real(monkeypatch, tmp_path):
    """Drive refresh() through the actual osmium binary, not a stub.

    A stubbed subprocess missed a bug that only osmium itself reports:
    apply-changes could not infer PBF from the `.pbf.new` suffix and refused to
    write the replacement at all.
    """
    import shutil as _shutil
    planet = tmp_path / "planet.osm.pbf"
    _shutil.copy(PLANET, planet)
    planet_mod.mark_ready(planet)
    planet_mod.write_state(planet, 100, "2026-12-01T00:00:00Z")

    change = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<osmChange version="0.6" generator="test">\n<modify>\n'
        '<node id="6588388841" version="4" timestamp="2026-12-01T00:01:00Z"'
        ' lat="54.0803107" lon="12.1138707"/>\n'
        '</modify>\n</osmChange>\n')

    def fake_fetch_diff(base, seq, dest, timeout=30):
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_text(change)
        return Path(dest)

    monkeypatch.setattr(planet_mod, "latest_sequence", lambda base: 101)
    monkeypatch.setattr(planet_mod, "fetch_diff", fake_fetch_diff)
    monkeypatch.setattr(planet_mod, "fetch_state",
                        lambda base, seq: type("S", (), {"timestamp": "2026-12-01T00:01:00Z"})())

    summary = planet_mod.refresh(planet, "https://example/minute/", workdir=tmp_path / "work")
    assert summary == {"from": 100, "to": 101, "diffs": 1}
    assert planet_mod.read_state(planet)["sequence"] == 101
    assert planet_mod.header_timestamp(planet) == "2026-12-01T00:01:00Z"

    objects = planet_mod.lookup(planet, ["node:6588388841"], tmp_path / "out.osm")
    assert {o.key: o.version for o in objects}["node:6588388841"] == 4


def test_refresh_retries_a_transient_fetch_failure(monkeypatch, tmp_path):
    """One TLS timeout must not throw away a catch-up of thousands of diffs."""
    planet = tmp_path / "planet.osm.pbf"
    planet.write_bytes(b"PLANET")
    planet_mod.mark_ready(planet)
    planet_mod.write_state(planet, 100, "2026-12-01T00:00:00Z")

    attempts = []
    monkeypatch.setattr(planet_mod, "latest_sequence", lambda base: 102)
    monkeypatch.setattr(planet_mod, "fetch_state",
                        lambda base, seq: type("S", (), {"timestamp": "2026-12-01T00:03:00Z"})())
    monkeypatch.setattr(planet_mod, "time", type("T", (), {"sleep": staticmethod(lambda s: None)})())

    def flaky_fetch_diff(base, seq, dest, timeout=30):
        attempts.append(seq)
        if seq == 102 and attempts.count(102) == 1:
            raise OSError("handshake operation timed out")
        Path(dest).write_text("x")
        return Path(dest)

    monkeypatch.setattr(planet_mod, "fetch_diff", flaky_fetch_diff)
    monkeypatch.setattr(planet_mod.subprocess, "run", lambda cmd, **kw: (
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"NEWPLANET"),
        type("R", (), {"returncode": 0, "stderr": "", "stdout": ""})())[1])

    summary = planet_mod.refresh(planet, "https://example/minute/", workdir=tmp_path / "work")
    assert summary == {"from": 100, "to": 102, "diffs": 2}
    assert attempts.count(102) == 2 and attempts.count(101) == 1


def test_refresh_gives_up_after_the_configured_attempts(monkeypatch, tmp_path):
    planet = tmp_path / "planet.osm.pbf"
    planet.write_bytes(b"PLANET")
    planet_mod.mark_ready(planet)
    planet_mod.write_state(planet, 100, "2026-12-01T00:00:00Z")
    monkeypatch.setattr(planet_mod, "latest_sequence", lambda base: 101)
    monkeypatch.setattr(planet_mod, "fetch_state",
                        lambda base, seq: type("S", (), {"timestamp": "2026-12-01T00:01:00Z"})())
    monkeypatch.setattr(planet_mod, "time", type("T", (), {"sleep": staticmethod(lambda s: None)})())

    calls = []

    def always_fails(base, seq, dest, timeout=30):
        calls.append(seq)
        raise OSError("connection reset")

    monkeypatch.setattr(planet_mod, "fetch_diff", always_fails)
    with pytest.raises(planet_mod.PlanetError, match="could not be fetched"):
        planet_mod.refresh(planet, "https://example/minute/", workdir=tmp_path / "work")
    assert len(calls) == planet_mod._FETCH_ATTEMPTS
    # the planet and its recorded sequence are untouched
    assert planet.read_bytes() == b"PLANET"
    assert planet_mod.read_state(planet)["sequence"] == 100


def test_refresh_resumes_from_the_leftover_diff_directory(monkeypatch, tmp_path):
    """A previous attempt's fetched files are reused, not downloaded again."""
    planet = tmp_path / "planet.osm.pbf"
    planet.write_bytes(b"PLANET")
    planet_mod.mark_ready(planet)
    planet_mod.write_state(planet, 100, "2026-12-01T00:00:00Z")

    work = tmp_path / "work"
    leftover = work / "planet-diffs-100"
    leftover.mkdir(parents=True)
    (leftover / "000000102.osc").write_text("already fetched")
    stale = work / "planet-diffs-50"
    stale.mkdir()
    (stale / "000000051.osc").write_text("old range")

    fetched = []
    monkeypatch.setattr(planet_mod, "latest_sequence", lambda base: 103)
    monkeypatch.setattr(planet_mod, "fetch_state",
                        lambda base, seq: type("S", (), {"timestamp": "2026-12-01T00:04:00Z"})())

    def caching_fetch_diff(base, seq, dest, timeout=30):
        # what the real fetch_diff does: a present, non-empty file is kept
        if Path(dest).exists() and Path(dest).stat().st_size > 0:
            return Path(dest)
        fetched.append(seq)
        Path(dest).write_text("x")
        return Path(dest)

    monkeypatch.setattr(planet_mod, "fetch_diff", caching_fetch_diff)
    monkeypatch.setattr(planet_mod.subprocess, "run", lambda cmd, **kw: (
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"NEWPLANET"),
        type("R", (), {"returncode": 0, "stderr": "", "stdout": ""})())[1])

    summary = planet_mod.refresh(planet, "https://example/minute/", workdir=work)
    assert summary == {"from": 100, "to": 103, "diffs": 3}
    assert sorted(fetched) == [101, 103], "the already-fetched 102 was re-downloaded"
    assert not stale.exists(), "scratch from an older range was left behind"


def test_refresh_is_a_no_op_when_the_planet_is_current(monkeypatch, tmp_path):
    planet = tmp_path / "planet.osm.pbf"
    planet.write_bytes(b"PLANET")
    planet_mod.mark_ready(planet)
    planet_mod.write_state(planet, 500, "2026-12-14T00:00:00Z")
    monkeypatch.setattr(planet_mod, "latest_sequence", lambda base: 500)
    monkeypatch.setattr(planet_mod.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran osmium")))

    assert planet_mod.refresh(planet, "https://example/minute/") == {
        "from": 500, "to": 500, "diffs": 0}


def test_refresh_reads_the_sequence_from_the_header_when_there_is_no_state(monkeypatch, tmp_path):
    """A fresh planet carries a timestamp but no sequence; recover it."""
    planet = tmp_path / "planet.osm.pbf"
    planet.write_bytes(b"PLANET")
    planet_mod.mark_ready(planet)
    monkeypatch.setattr(planet_mod, "header_timestamp", lambda p: "2026-12-07T01:00:02Z")
    monkeypatch.setattr(planet_mod, "sequence_for", lambda base, ts: 7404196)
    monkeypatch.setattr(planet_mod, "latest_sequence", lambda base: 7404196)

    summary = planet_mod.refresh(planet, "https://example/minute/")
    assert summary == {"from": 7404196, "to": 7404196, "diffs": 0}
    assert planet_mod.read_state(planet)["sequence"] == 7404196


# --- the completeness marker ---------------------------------------------

def test_a_planet_without_the_ready_marker_is_refused(tmp_path):
    planet = tmp_path / "planet.osm.pbf"
    planet.write_bytes(b"PARTIAL")
    assert not planet_mod.is_ready(planet)
    with pytest.raises(planet_mod.PlanetError, match="not marked ready"):
        planet_mod.refresh(planet, "https://example/minute/")
    with pytest.raises(planet_mod.PlanetError, match="not marked ready"):
        planet_mod.lookup(planet, ["node:1"], tmp_path / "out.osm")


def test_mark_ready_unlocks_the_planet(tmp_path):
    planet = tmp_path / "planet.osm.pbf"
    planet.write_bytes(b"WHOLE")
    planet_mod.mark_ready(planet)
    assert planet_mod.is_ready(planet)


# --- the scheduled job ----------------------------------------------------

def _job_config(tmp_path, planet):
    import json
    from tests.conftest import DATABASE_URL
    path = tmp_path / "nextgen.json"
    path.write_text(json.dumps({
        "tag_key_prefix": "communication:amateur_radio",
        "database_url": DATABASE_URL,
        "state_dir": str(tmp_path / "state"),
        "minute_base_url": "https://example.invalid/minute/",
        "planet_path": str(planet),
        "overpass_base_url": "https://example.invalid/api/interpreter",
        "overpass_user_agent": "test",
        "overpass_referer": "https://example.org",
        "overpass_contact": "a@example.org",
        "request_interval_min_seconds": 60,
        "request_interval_max_seconds": 240,
    }))
    return path


def test_planetter_exits_without_touching_the_planet_when_nothing_is_queued(
        conn, tmp_path, monkeypatch):
    import overpass_nextgen.planetter as pm
    planet = tmp_path / "planet.osm.pbf"
    planet.write_bytes(b"x")
    monkeypatch.setattr(pm, "refresh", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("refreshed an idle planet")))
    assert pm.main(["--config", str(_job_config(tmp_path, planet))]) == 0


@needs_planet
def test_planetter_refreshes_then_drains_the_queue(conn, tmp_path, monkeypatch, capsys):
    import json
    import overpass_nextgen.planetter as pm
    from overpass_nextgen.db import set_state
    set_state(conn, 7401202, "2026-12-14T00:00:00Z")
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("INSERT INTO enrichment_queue (key, version, first_seen) VALUES (%s, 35, 1)",
                    (WAY,))
    conn.commit()

    calls = []
    monkeypatch.setattr(pm, "refresh",
                        lambda planet, base, workdir=None:
                        calls.append((planet, base)) or {"from": 1, "to": 1, "diffs": 0})

    rc = pm.main(["--config", str(_job_config(tmp_path, PLANET))])
    assert rc == 0
    assert len(calls) == 1 and calls[0][0] == PLANET

    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert summary["resolved"] == 1 and summary["queued"] == 1
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM enrichment_queue")
        assert cur.fetchone()[0] == 0


def test_planetter_refuses_an_unready_planet(conn, tmp_path, capsys):
    import overpass_nextgen.planetter as pm
    from overpass_nextgen.db import set_state
    set_state(conn, 7401202, "2026-12-14T00:00:00Z")
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("INSERT INTO enrichment_queue (key, version, first_seen) VALUES ('way:1', 1, 1)")
    conn.commit()

    planet = tmp_path / "planet.osm.pbf"
    planet.write_bytes(b"PARTIAL")
    rc = pm.main(["--config", str(_job_config(tmp_path, planet)), "--no-refresh"])
    assert rc == 1
    assert "not marked ready" in capsys.readouterr().out


def test_planetter_refresh_only_leaves_the_queue_alone(conn, tmp_path, monkeypatch, capsys):
    import json
    import overpass_nextgen.planetter as pm
    calls = []
    monkeypatch.setattr(pm, "refresh",
                        lambda planet, base, workdir=None:
                        calls.append(planet) or {"from": 1, "to": 2, "diffs": 1})
    rc = pm.main(["--config", str(_job_config(tmp_path, tmp_path / "p.osm.pbf")),
                  "--refresh-only"])
    assert rc == 0
    assert len(calls) == 1
    assert json.loads(capsys.readouterr().out.strip()) == {
        "refresh": {"from": 1, "to": 2, "diffs": 1}}
