import pytest
from tests.conftest import requires_db
from overpass_nextgen.db import apply_schema, counts, get_state, set_state

pytestmark = requires_db

def test_schema_is_idempotent(conn):
    apply_schema(conn)
    apply_schema(conn)
    assert counts(conn)["osm_node"] == 0

def test_retained_partial_index_exists(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT indexname FROM pg_indexes WHERE indexname = 'osm_node_root_bbox'")
        assert cur.fetchone() is not None

def test_way_geom_check_rejects_partial_geometry(conn):
    """A 2-point line with node_count=3 must be rejected by the database."""
    with pytest.raises(Exception, match="way_geom_complete"):
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO osm_way (id, node_count, retained, geom) VALUES "
                "(1, 3, true, ST_SetSRID(ST_MakeLine(ST_MakePoint(0,0), ST_MakePoint(1,1)),4326))"
            )

def test_way_geom_check_allows_held_way_without_geometry(conn):
    """A retained way that could not be resolved is stored with NULL geometry."""
    with conn.cursor() as cur:
        cur.execute("INSERT INTO osm_way (id, node_count, retained, geom) VALUES (2, 3, true, NULL)")
        cur.execute("SELECT count(*) FROM osm_way WHERE geom IS NULL AND retained")
        assert cur.fetchone()[0] == 1

def test_edge_cascade_on_way_delete(conn):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO osm_node (id, lat, lon) VALUES (1, 0, 0), (2, 0, 1)")
        cur.execute("INSERT INTO osm_way (id, node_count) VALUES (10, 2)")
        cur.execute("INSERT INTO way_node VALUES (10, 0, 1), (10, 1, 2)")
        cur.execute("DELETE FROM osm_way WHERE id = 10")
        cur.execute("SELECT count(*) FROM way_node WHERE way_id = 10")
        assert cur.fetchone()[0] == 0
    conn.commit()

def test_replication_state_singleton(conn):
    set_state(conn, 123, "2026-01-01T00:00:00Z")
    set_state(conn, 124, "2026-01-01T00:01:00Z")
    seq, _ = get_state(conn)
    assert seq == 124
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM replication_state")
        assert cur.fetchone()[0] == 1
