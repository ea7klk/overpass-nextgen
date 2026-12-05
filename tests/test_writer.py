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


def apply(conn, objects, seq=1, resolve=None, target=None):
    return apply_diff(conn, PREFIX, objects, seq, "2026-01-01T00:00:00Z",
                      resolve=resolve, target=target)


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

def test_incomplete_dependency_way_is_not_stored_at_all(conn):
    """Absent is honest; a way with dangling refs would be invisible forever."""
    apply(conn, [relation(50, [("way", 20)], {"communication:amateur_radio:pota": "X"})],
          seq=1, resolve=lambda m: [way(20, [1, 2])])   # nodes 1,2 never supplied
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM osm_way WHERE id = 20")
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT count(*) FROM way_node wn LEFT JOIN osm_node n ON n.id=wn.node_id WHERE n.id IS NULL")
        assert cur.fetchone()[0] == 0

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


def test_node_move_does_not_trigger_collection(conn, monkeypatch):
    """Moving a node cannot orphan anything, so it must not pay for a scan."""
    from overpass_nextgen import writer

    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [node(1), node(2)])
    seen = {}
    monkeypatch.setattr(writer.collect_mod, "collect_candidates",
                        lambda c, **kw: seen.update(kw) or {})
    apply(conn, [node(1, 51.0, 8.0)], seq=2)
    assert seen == {}, "a node move references what it referenced before"

def test_collection_candidates_are_bounded_by_the_diff(conn, monkeypatch):
    """A way losing a reference makes that node a candidate, and nothing else."""
    from overpass_nextgen import writer

    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [node(1), node(2)])
    seen = {}
    monkeypatch.setattr(writer.collect_mod, "collect_candidates",
                        lambda c, **kw: seen.update(kw) or {})
    apply(conn, [way(10, [1], {"communication:amateur_radio:pota": "X"})], seq=2)
    assert seen["node_ids"] == [1, 2], "the way's previous members"
    # The way itself is not a candidate: it is retained and still exists.
    assert seen["way_ids"] == []
    assert seen["rel_ids"] == []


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


# --- dependency completeness --------------------------------------------
#
# A dependency way can be updated in a diff to reference a node we do not have.
# The CHECK constraint keeps its geometry NULL, so nothing wrong is served --
# but the way is then invisible forever, because nothing ever re-resolves a
# dependency. Worse, if that way is a member of a relation, the relation's bbox
# is computed from the members that do exist, so the relation can appear in the
# wrong bbox query.

def test_dependency_way_is_not_written_with_missing_nodes(conn):
    """Keep the previous complete version rather than making the way invisible."""
    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [node(1, 50.0, 7.0), node(2, 50.1, 7.1)])
    # a relation makes way 10 a dependency, not a root
    apply(conn, [relation(50, [("way", 10)], {"communication:amateur_radio:sota": "Y"})],
          seq=2, resolve=lambda m: [])

    # way 10 now arrives referencing node 3, which we do not have
    r = apply(conn, [way(10, [1, 2, 3])], seq=3)

    with conn.cursor() as cur:
        cur.execute("SELECT node_count, ST_NPoints(geom) FROM osm_way WHERE id = 10")
        count, points = cur.fetchone()
    assert (count, points) == (2, 2), "previous complete version kept"
    assert "way:10" in r.queued, "queued so it can be completed later"

def test_new_dependency_way_with_missing_nodes_is_not_stored(conn):
    """Nothing to fall back on: absent is honest, dangling is not."""
    apply(conn, [relation(50, [("way", 20)], {"communication:amateur_radio:sota": "Y"})],
          seq=1, resolve=lambda m: [way(20, [1, 2])])   # nodes never supplied
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM way_node wn LEFT JOIN osm_node n ON n.id=wn.node_id WHERE n.id IS NULL")
        assert cur.fetchone()[0] == 0, "no dangling refs may be written"

def test_relation_whose_member_way_is_dropped_is_dropped_too(conn):
    """A root is held to the same standard as a dependency.

    Relation 60 is a root whose closure resolves to a way that is itself
    incomplete. The way is dropped, so the relation must be dropped with it --
    otherwise it keeps a member row pointing at nothing, and its bbox would be
    computed from the members that do exist.
    """
    r = apply(conn, [relation(60, [("way", 1)], {"communication:amateur_radio:sota": "Y"})],
              seq=1, resolve=lambda m: [way(1, [1])])   # way 1 needs node 1, absent
    assert r.applied == []
    assert "relation:60" in r.queued
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM relation_member rm LEFT JOIN osm_way w"
                    " ON rm.type='w' AND w.id=rm.ref WHERE rm.type='w' AND w.id IS NULL")
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT count(*) FROM osm_relation")
        assert cur.fetchone()[0] == 0


# --- relation geometry ---------------------------------------------------
#
# A relation's members may be relations (a superroute of routes). The rebuild
# used to walk only nodes and ways, so a superroute got no geometry at all and
# was invisible to every bbox query -- even though it was retained because it
# carried the filter tag. The opposite mistake is worse: computing a bbox from
# the members that happen to resolve makes the extent too small, so the
# relation turns up in some queries and not others.

def _insert_relation(conn, i, members, retained=True):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO osm_relation (id, member_count, retained) VALUES (%s,%s,%s)",
                    (i, len(members), retained))
        for pos, (kind, ref) in enumerate(members):
            cur.execute("INSERT INTO relation_member (rel_id,pos,type,ref) VALUES (%s,%s,%s,%s)",
                        (i, pos, kind, ref))
    conn.commit()


def test_superroute_geometry_comes_from_member_relations(conn):
    from overpass_nextgen.writer import rebuild_relation_geometry

    apply(conn, [relation(100, [("way", 10)], {"communication:amateur_radio:sota": "A"})],
          seq=1, resolve=lambda m: [way(10, [1, 2], {"highway": "path"}),
                                    node(1, 50.0, 7.0), node(2, 50.2, 7.4)])
    _insert_relation(conn, 200, [("r", 100)])

    rebuild_relation_geometry(conn, [200])
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT geom IS NOT NULL, bbox IS NOT NULL FROM osm_relation WHERE id=200")
        assert cur.fetchone() == (True, True)


def test_relation_with_a_missing_member_gets_no_geometry(conn):
    """Never publish a bbox computed from the members that happen to resolve."""
    from overpass_nextgen.writer import rebuild_relation_geometry

    apply(conn, [relation(100, [("way", 10)], {"communication:amateur_radio:sota": "A"})],
          seq=1, resolve=lambda m: [way(10, [1, 2], {"highway": "path"}),
                                    node(1, 50.0, 7.0), node(2, 50.2, 7.4)])
    _insert_relation(conn, 300, [("r", 100), ("w", 999)])   # way 999 does not exist

    rebuild_relation_geometry(conn, [300])
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT geom, bbox FROM osm_relation WHERE id=300")
        assert cur.fetchone() == (None, None)


def test_node_move_redraws_ancestor_relation_geometry(conn):
    """A moved node must reach the superroute two levels up."""
    from overpass_nextgen.writer import rebuild_relation_geometry

    apply(conn, [relation(100, [("way", 10)], {"communication:amateur_radio:sota": "A"})],
          seq=1, resolve=lambda m: [way(10, [1, 2], {"highway": "path"}),
                                    node(1, 50.0, 7.0), node(2, 50.2, 7.4)])
    _insert_relation(conn, 200, [("r", 100)])
    rebuild_relation_geometry(conn, [200])
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT ST_AsText(bbox) FROM osm_relation WHERE id=200")
        before = cur.fetchone()[0]

    # node 1 is a dependency of way 10, which belongs to relation 100
    apply(conn, [node(1, 40.0, 3.0)], seq=2)

    with conn.cursor() as cur:
        cur.execute("SELECT ST_AsText(bbox) FROM osm_relation WHERE id=200")
        after = cur.fetchone()[0]
    assert after != before
    assert "40" in after, "the superroute extent must cover the moved node"


def test_relation_short_of_its_member_rows_gets_no_geometry(conn):
    """member_count is upstream truth: fewer rows than it declares is short.

    Every row resolving is not enough. If a member row is missing -- because its
    target was deleted, or was never fetched -- the remaining rows all resolve
    and the bbox is measured from an incomplete member set, which is the same
    wrong extent by another route.
    """
    from overpass_nextgen.writer import rebuild_relation_geometry

    apply(conn, [relation(100, [("way", 10)], {"communication:amateur_radio:sota": "A"})],
          seq=1, resolve=lambda m: [way(10, [1, 2], {"highway": "path"}),
                                    node(1, 50.0, 7.0), node(2, 50.2, 7.4)])
    _insert_relation(conn, 400, [("r", 100)])
    with conn.cursor() as cur:
        cur.execute("UPDATE osm_relation SET member_count = 2 WHERE id = 400")
    conn.commit()

    rebuild_relation_geometry(conn, [400])
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT geom, bbox FROM osm_relation WHERE id=400")
        assert cur.fetchone() == (None, None)


def test_dependency_way_whose_nodes_arrive_with_it_is_written(conn):
    """A resolved payload carries the object and its refs in one go.

    Judging completeness against the database alone marks those refs missing,
    so the way is dropped and re-queued on every pass -- the enrichment loop
    never converges and spends an API call per minute doing it.
    """
    apply(conn, [relation(50, [("way", 20)], {"communication:amateur_radio:pota": "X"})],
          seq=1, resolve=lambda m: [])
    with conn.cursor() as cur:
        cur.execute("INSERT INTO enrichment_queue (key, version, first_seen)"
                    " VALUES ('way:20', 1, 1)")
    conn.commit()

    # exactly what /way/20/full returns: the way and its nodes together, with
    # no root in the payload because the request was for a dependency
    r = apply(conn, [way(20, [1, 2]), node(1, 50.0, 7.0), node(2, 50.1, 7.1)],
              seq=2, target="way:20")

    assert r.queued == [], "a complete payload must not re-queue"
    with conn.cursor() as cur:
        cur.execute("SELECT node_count, ST_NPoints(geom) FROM osm_way WHERE id=20")
        assert cur.fetchone() == (2, 2)


def test_relation_sorted_before_its_members_is_still_written(conn):
    """Relations contain relations, and ids do not order them.

    A superroute with a lower id than its own members was judged incomplete and
    re-queued on every resolution: the write order was kind-then-id, so the
    parent was always seen first and always deferred.
    """
    r = apply(conn, [relation(300, [("relation", 900)], {"communication:amateur_radio:pota": "X"})],
              seq=1, resolve=lambda m: [relation(900, [("way", 10)]),
                                        way(10, [1], {"highway": "path"}),
                                        node(1, 50.0, 7.0)])
    assert r.applied == ["relation:300"], "the parent must be written"
    assert r.queued == [], "nothing may be re-queued"
    with conn.cursor() as cur:
        cur.execute("SELECT geom IS NOT NULL FROM osm_relation WHERE id=300")
        assert cur.fetchone() == (True,)


# --- relation member roles -----------------------------------------------
#
# relation_member.role was never populated: _refs() kept type and ref but
# dropped the role, and the upsert inserted the default ''. The column existed
# and the read path used it, so nothing failed -- the roles were simply empty.
#
# It matters because the consumer is osmtogeojson, which assembles multipolygons
# from member roles. Without them a park boundary splits into unordered lines:
# measured on the POTA query, 84 features became 685, and every boundary lost
# its fill.

def relation_with_roles(i, members, tags=None):
    """``members`` is [(type, ref, role)] -- the shape a real diff carries."""
    tag_xml = "".join(f'<tag k="{k}" v="{v}"/>' for k, v in (tags or {}).items())
    mem = "".join(f'<member type="{t}" ref="{r}" role="{role}"/>' for t, r, role in members)
    xml = f'<relation id="{i}" version="1">{mem}{tag_xml}</relation>'
    return DiffObject(kind="relation", object_id=i, version=1, action="modify",
                      tags=tags or {}, refs=[f"{t}:{r}" for t, r, _ in members],
                      element=xml.encode())


def test_relation_roles_are_stored(conn):
    apply(conn, [way(10, [1], {"highway": "path",
                               "communication:amateur_radio:pota": "WAY"})], seq=1,
          resolve=lambda m: [node(1, 50.0, 7.0)])
    apply(conn, [relation_with_roles(
        20, [("way", 10, "outer"), ("node", 1, "admin_centre")],
        {"communication:amateur_radio:pota": "P"})], seq=2)

    with conn.cursor() as cur:
        cur.execute("SELECT pos, type, ref, role FROM relation_member"
                    " WHERE rel_id = 20 ORDER BY pos")
        assert cur.fetchall() == [(0, "w", 10, "outer"), (1, "n", 1, "admin_centre")]


def test_empty_role_stays_empty(conn):
    apply(conn, [way(10, [1], {"highway": "path",
                               "communication:amateur_radio:pota": "WAY"})], seq=1,
          resolve=lambda m: [node(1, 50.0, 7.0)])
    apply(conn, [relation_with_roles(20, [("way", 10, "")],
                                     {"communication:amateur_radio:pota": "P"})], seq=2)
    with conn.cursor() as cur:
        cur.execute("SELECT role FROM relation_member WHERE rel_id = 20")
        assert cur.fetchone()[0] == ""


def test_role_update_replaces_the_previous_role(conn):
    apply(conn, [way(10, [1], {"highway": "path",
                               "communication:amateur_radio:pota": "WAY"})], seq=1,
          resolve=lambda m: [node(1, 50.0, 7.0)])
    apply(conn, [relation_with_roles(20, [("way", 10, "outer")],
                                     {"communication:amateur_radio:pota": "P"})], seq=2)
    apply(conn, [relation_with_roles(20, [("way", 10, "inner")],
                                     {"communication:amateur_radio:pota": "P"})], seq=3)
    with conn.cursor() as cur:
        cur.execute("SELECT role FROM relation_member WHERE rel_id = 20")
        assert cur.fetchone()[0] == "inner"
