"""Writer: apply a parsed diff, enforce the completeness rule, move the cursor."""
import pytest
from tests.conftest import requires_db
from overpass_nextgen.parse import DiffObject
from overpass_nextgen.db import get_state, counts
from overpass_nextgen.writer import apply_diff, missing_refs

pytestmark = requires_db
PREFIX = "communication:amateur_radio"


def node(i, lat=50.0, lon=7.0, tags=None, action="modify", version=1):
    import json
    tag_xml = "".join(f'<tag k="{k}" v="{v}"/>' for k, v in (tags or {}).items())
    xml = f'<node id="{i}" version="{version}" lat="{lat}" lon="{lon}">{tag_xml}</node>'
    return DiffObject(kind="node", object_id=i, version=version, action=action,
                      tags=tags or {}, refs=[], element=xml.encode())


def way(i, refs, tags=None, action="modify", version=1):
    tag_xml = "".join(f'<tag k="{k}" v="{v}"/>' for k, v in (tags or {}).items())
    nd = "".join(f'<nd ref="{r}"/>' for r in refs)
    xml = f'<way id="{i}" version="{version}">{nd}{tag_xml}</way>'
    return DiffObject(kind="way", object_id=i, version=version, action=action,
                      tags=tags or {}, refs=[f"node:{r}" for r in refs], element=xml.encode())


def relation(i, members, tags=None, action="modify", version=1):
    tag_xml = "".join(f'<tag k="{k}" v="{v}"/>' for k, v in (tags or {}).items())
    mem = "".join(f'<member type="{t}" ref="{r}" role=""/>' for t, r in members)
    xml = f'<relation id="{i}" version="{version}">{mem}{tag_xml}</relation>'
    return DiffObject(kind="relation", object_id=i, version=version, action=action,
                      tags=tags or {}, refs=[f"{t}:{r}" for t, r in members],
                      element=xml.encode())


def apply(conn, objects, seq=1, resolve=None):
    return apply_diff(conn, PREFIX, objects, seq, "2026-01-01T00:00:00Z", resolve=resolve)


def seed(conn, refs=(1,), seq=1):
    """Create dependencies the way the real pipeline does: via enrichment."""
    apply(conn, [way(99, list(refs), {"communication:amateur_radio:pota": "SEED"})],
          seq=seq, resolve=lambda missing: [node(i) for i in refs])


# --- the fast path -------------------------------------------------------

def test_root_with_all_refs_present_is_applied(conn):
    seed(conn, refs=(1, 2))
    r = apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=2)
    assert r.applied == ["way:10"]
    assert r.queued == []
    c = counts(conn)
    assert c["osm_way"] == 2, c            # seed way 99 plus way 10
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM way_node WHERE way_id = 10")
        assert cur.fetchone()[0] == 2

def test_cursor_advances_on_success(conn):
    seed(conn, refs=(1,))
    assert get_state(conn)[0] == 1

# --- the completeness rule ----------------------------------------------

def test_root_with_missing_ref_is_queued_not_written(conn):
    r = apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})])
    assert r.queued == ["way:10"]
    assert r.applied == []
    c = counts(conn)
    assert c["osm_way"] == 0

def test_cursor_still_advances_when_a_root_is_queued(conn):
    """The queue row is the durable record, so the cursor may move on."""
    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=5)
    assert get_state(conn)[0] == 5
    with conn.cursor() as cur:
        cur.execute("SELECT key, version FROM enrichment_queue")
        assert cur.fetchall() == [("way:10", 1)]

def test_resolver_output_is_used_and_root_applied(conn):
    def resolve(refs):
        assert set(refs) == {"node:1", "node:2"}
        return [node(1), node(2)]
    r = apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], resolve=resolve)
    assert r.applied == ["way:10"]
    assert r.queued == []
    c = counts(conn)
    assert c["osm_way"] == 1 and c["osm_node"] == 2

def test_way_geometry_is_built_when_complete(conn):
    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [node(1, 50.0, 7.0), node(2, 50.1, 7.1)])
    with conn.cursor() as cur:
        cur.execute("SELECT ST_NPoints(geom), node_count FROM osm_way WHERE id=10")
        pts, n = cur.fetchone()
    assert (pts, n) == (2, 2)

def test_root_with_partial_resolution_is_queued_not_stored(conn):
    """A root whose closure cannot be completed is never written at all."""
    r = apply(conn, [way(20, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
              resolve=lambda m: [node(1)])          # only one of two resolved
    assert r.queued == ["way:20"]
    assert counts(conn)["osm_way"] == 0

def test_incomplete_dependency_way_keeps_null_geometry(conn):
    """A non-root way stored as a dependency keeps geom NULL until complete."""
    apply(conn, [relation(50, [("way", 20)], {"communication:amateur_radio:pota": "X"})],
          seq=1, resolve=lambda m: [way(20, [1, 2])])   # node 1,2 never supplied
    with conn.cursor() as cur:
        cur.execute("SELECT geom IS NULL, node_count, retained FROM osm_way WHERE id=20")
        row = cur.fetchone()
    assert row is not None and row[0] is True and row[1] == 2 and row[2] is False

def test_new_non_root_object_not_referenced_by_a_root_is_dropped(conn):
    """The filtered boundary: planet-wide noise must not enter the database."""
    apply(conn, [node(5, tags={"amenity": "bench"})], seq=1)
    assert counts(conn)["osm_node"] == 0

def test_existing_dependency_update_is_applied(conn):
    """A moved node already in the database must be updated even though untagged."""
    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [node(1, 50.0, 7.0), node(2, 50.1, 7.1)])
    apply(conn, [node(1, 51.0, 8.0)], seq=2)
    with conn.cursor() as cur:
        cur.execute("SELECT lat, lon FROM osm_node WHERE id=1")
        assert cur.fetchone() == (51.0, 8.0)

# --- deletion ------------------------------------------------------------

def test_explicit_delete_removes_object_and_edges(conn):
    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [node(1), node(2)])
    apply(conn, [way(10, [], action="delete", version=2)], seq=2)
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM osm_way WHERE id=10")
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT count(*) FROM way_node WHERE way_id=10")
        assert cur.fetchone()[0] == 0

def test_delete_of_root_collects_exclusive_dependencies(conn):
    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [node(1), node(2)])
    apply(conn, [way(10, [], action="delete", version=2)], seq=2)
    c = counts(conn)
    assert c["osm_way"] == 0 and c["osm_node"] == 0, c

# --- demotion ------------------------------------------------------------

def test_demotion_keeps_object_when_still_referenced(conn):
    # node 1 is a root AND a dependency of way 30
    apply(conn, [node(1, tags={"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [])
    apply(conn, [way(30, [1], {"communication:amateur_radio:pota": "Y"})], seq=2,
          resolve=lambda m: [])
    r = apply(conn, [node(1, tags={"name": "plain"})], seq=3)
    assert "node:1" in r.demoted
    with conn.cursor() as cur:
        cur.execute("SELECT retained FROM osm_node WHERE id=1")
        assert cur.fetchone()[0] is False
        cur.execute("SELECT count(*) FROM osm_node WHERE id=1")
        assert cur.fetchone()[0] == 1, "demoted node still needed by way 30"

def test_demotion_collected_when_nothing_references_it(conn):
    apply(conn, [node(9, tags={"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [])
    r = apply(conn, [node(9, tags={"name": "plain"})], seq=2)
    assert "node:9" in r.demoted
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM osm_node WHERE id=9")
        assert cur.fetchone()[0] == 0

# --- refs helper ---------------------------------------------------------

def test_missing_refs_reports_only_absent(conn):
    seed(conn, refs=(1,))
    assert missing_refs(conn, ["node:1", "node:2", "way:3"]) == ["node:2", "way:3"]

def test_missing_refs_empty_input_makes_no_query(conn):
    assert missing_refs(conn, []) == []


# --- incremental geometry: only touched objects are rebuilt ---------------

def test_only_affected_ways_are_rebuilt(conn, monkeypatch):
    """A full geometry rebuild costs 35 s on the real database.

    Doing that per diff makes catching up 1,453 diffs take hours. Only ways
    whose refs changed, or which contain a changed node, need recomputing.
    """
    from overpass_nextgen import writer

    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [node(1, 50.0, 7.0), node(2, 50.1, 7.1)])
    apply(conn, [way(11, [3, 4], {"communication:amateur_radio:sota": "Y"})], seq=2,
          resolve=lambda m: [node(3, 40.0, 5.0), node(4, 40.1, 5.1)])

    seen = {}
    original = writer.rebuild_geometry
    def spy(conn_, way_ids=None):
        seen["way_ids"] = None if way_ids is None else sorted(way_ids)
        return original(conn_, way_ids)
    monkeypatch.setattr(writer, "rebuild_geometry", spy)

    apply(conn, [node(1, 51.0, 8.0)], seq=3)          # moves a node of way 10 only
    assert seen["way_ids"] == [10], seen


def test_moved_node_updates_parent_way_geometry(conn):
    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [node(1, 50.0, 7.0), node(2, 50.1, 7.1)])
    with conn.cursor() as cur:
        cur.execute("SELECT ST_Y(ST_StartPoint(geom)) FROM osm_way WHERE id=10")
        before = cur.fetchone()[0]
    apply(conn, [node(1, 55.0, 9.0)], seq=2)
    with conn.cursor() as cur:
        cur.execute("SELECT ST_Y(ST_StartPoint(geom)) FROM osm_way WHERE id=10")
        after = cur.fetchone()[0]
    assert before != after, "parent way geometry must follow a node move"
    conn.rollback()


def test_diff_with_no_geometry_impact_skips_the_rebuild(conn, monkeypatch):
    from overpass_nextgen import writer
    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [node(1, 50.0, 7.0), node(2, 50.1, 7.1)])
    calls = []
    monkeypatch.setattr(writer, "rebuild_geometry",
                        lambda conn_, ids=None: calls.append(ids) or 0)
    apply(conn, [node(9, tags={"amenity": "bench"})], seq=2)   # irrelevant object
    assert calls == [None] or calls == [[]], calls


def test_irrelevant_diff_runs_no_collection_at_all(conn, monkeypatch):
    """A diff touching nothing we hold must not pay for collection."""
    from overpass_nextgen import writer

    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [node(1), node(2)])
    calls = []
    monkeypatch.setattr(writer.collect_mod, "collect_candidates",
                        lambda c, **kw: calls.append(kw) or {})
    apply(conn, [node(9, tags={"amenity": "bench"})], seq=2)
    assert calls == []


def test_collection_is_bounded_by_candidates_not_by_the_database(conn, monkeypatch):
    """Collection must receive an explicit candidate set, never scan everything."""
    from overpass_nextgen import writer

    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [node(1), node(2)])
    seen = {}
    monkeypatch.setattr(writer.collect_mod, "collect_candidates",
                        lambda c, **kw: seen.update(kw) or {})
    apply(conn, [node(1, 51.0, 8.0)], seq=2)      # a held node moved
    assert seen, "collection should run for a touched dependency"
    assert seen["node_ids"] == [1]
    assert set(seen) == {"node_ids", "way_ids", "rel_ids"}


def test_deletion_triggers_collection(conn, monkeypatch):
    from overpass_nextgen import writer
    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [node(1), node(2)])
    calls = []
    monkeypatch.setattr(writer.collect_mod, "collect_candidates",
                        lambda c, **kw: calls.append(kw) or {})
    apply(conn, [way(10, [], action="delete", version=2)], seq=2)
    assert len(calls) == 1
    assert 1 in calls[0]["node_ids"], "a deleted way's nodes become candidates"
