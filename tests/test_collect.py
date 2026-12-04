"""Collection: reverse dependency order, fixed-point relations, no over-deletion."""
import pytest
from tests.conftest import requires_db
from overpass_nextgen.db import counts
from overpass_nextgen.collect import collect, sweep
from tests.test_writer import apply, node, way, relation, PREFIX

pytestmark = requires_db


def graph(conn):
    """R3(root) -> R4 -> W3 -> {N3,N4}; retained W9 -> N5."""
    with conn.cursor() as cur:
        cur.execute("INSERT INTO osm_node (id, lat, lon, retained) VALUES "
                    "(3,0,0,false),(4,0,1,false),(5,0,2,false)")
        cur.execute("INSERT INTO osm_way (id, node_count, retained) VALUES (3,2,false),(9,1,true)")
        cur.execute("INSERT INTO osm_relation (id, member_count, retained) VALUES (3,1,true),(4,1,false)")
        cur.execute("INSERT INTO way_node VALUES (3,0,3),(3,1,4),(9,0,5)")
        cur.execute("INSERT INTO relation_member VALUES (3,0,'r',4),(4,0,'w',3)")
    conn.commit()


def test_nested_relation_cascade(conn):
    graph(conn)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM osm_relation WHERE id = 3")   # edges cascade
    result = collect(conn)
    conn.commit()
    assert result["relations"] == 1, "R4 orphaned once R3 went"
    assert result["ways"] == 1, "W3 orphaned"
    assert result["nodes"] == 2, "N3, N4 orphaned"
    c = counts(conn)
    assert (c["osm_node"], c["osm_way"], c["osm_relation"]) == (1, 1, 0), c
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM osm_node")
        assert cur.fetchone()[0] == 5, "N5 kept: retained W9 needs it"
        cur.execute("SELECT id FROM osm_way")
        assert cur.fetchone()[0] == 9, "retained way never collected"


def test_shared_way_survives_while_any_root_references_it(conn):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO osm_node (id, lat, lon) VALUES (1,0,0),(2,0,1)")
        cur.execute("INSERT INTO osm_way (id, node_count, retained) VALUES (10,2,false)")
        cur.execute("INSERT INTO osm_relation (id, member_count, retained) VALUES (1,1,true),(2,1,true)")
        cur.execute("INSERT INTO way_node VALUES (10,0,1),(10,1,2)")
        cur.execute("INSERT INTO relation_member VALUES (1,0,'w',10),(2,0,'w',10)")
    conn.commit()

    with conn.cursor() as cur:
        cur.execute("DELETE FROM osm_relation WHERE id = 1")
    collect(conn); conn.commit()
    assert counts(conn)["osm_way"] == 1, "W10 still needed by R2"

    with conn.cursor() as cur:
        cur.execute("DELETE FROM osm_relation WHERE id = 2")
    collect(conn); conn.commit()
    c = counts(conn)
    assert (c["osm_way"], c["osm_node"], c["way_node"]) == (0, 0, 0), c


def test_no_orphaned_edge_rows_after_delete(conn):
    """The regression that made collection silently stop working."""
    with conn.cursor() as cur:
        cur.execute("INSERT INTO osm_node (id, lat, lon) VALUES (1,0,0),(2,0,1)")
        cur.execute("INSERT INTO osm_way (id, node_count, retained) VALUES (10,2,false)")
        cur.execute("INSERT INTO way_node VALUES (10,0,1),(10,1,2)")
        cur.execute("DELETE FROM osm_way WHERE id = 10")
        cur.execute("SELECT count(*) FROM way_node WHERE way_id = 10")
        assert cur.fetchone()[0] == 0, "FK cascade must remove edges"
    conn.commit()


def test_completed_root_survives_collection(conn):
    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [node(1), node(2)])
    collect(conn); conn.commit()
    c = counts(conn)
    assert (c["osm_way"], c["osm_node"]) == (1, 2)


def test_sweep_is_clean_on_a_consistent_database(conn):
    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=1,
          resolve=lambda m: [node(1), node(2)])
    result = sweep(conn)
    assert all(v == 0 for v in result.values()), result


def test_sweep_detects_dangling_reference(conn):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO osm_way (id, node_count, retained) VALUES (10, 1, true)")
        cur.execute("INSERT INTO way_node VALUES (10, 0, 999)")   # no such node
    conn.commit()
    assert sweep(conn)["dangling_node_refs"] == 1
