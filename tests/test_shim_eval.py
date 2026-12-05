"""Evaluation semantics: sets, recursion, filters, and output shape.

These run against a real PostGIS database and assert what Overpass would answer,
not merely that a query parses.
"""
import json

import pytest
from psycopg.types.json import Jsonb
from fastapi.testclient import TestClient

from tests.conftest import requires_db, DATABASE_URL
from overpass_nextgen.db import set_state
from overpass_nextgen.shim.api import create_app

pytestmark = requires_db
PREFIX = "communication:amateur_radio"


@pytest.fixture()
def client(conn):
    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO osm_node (id, lat, lon, retained, tags) VALUES
                       (1, 50.0, 7.0, false, '{}'),
                       (2, 50.1, 7.1, true,  '{}'),
                       (3, 50.2, 7.2, true,  %s)""",
                    (Jsonb({f"{PREFIX}:callsign": "EA7KLK"}),))
        cur.execute("""INSERT INTO osm_way (id, retained, node_count, tags) VALUES
                       (10, true, 2, %s)""", (Jsonb({f"{PREFIX}:pota": "DE-0133"}),))
        cur.execute("INSERT INTO way_node VALUES (10,0,1),(10,1,2)")
        cur.execute("UPDATE osm_way SET geom = ST_SetSRID(ST_MakeLine("
                    "ST_MakePoint(7.0,50.0), ST_MakePoint(7.1,50.1)),4326) WHERE id=10")
        cur.execute("""INSERT INTO osm_relation (id, retained, member_count, tags) VALUES
                       (20, true, 1, %s)""", (Jsonb({f"{PREFIX}:sota": "Y"}),))
        cur.execute("INSERT INTO relation_member VALUES (20,0,'w',10,'')")
        cur.execute("UPDATE osm_relation SET geom = ST_SetSRID(ST_MakePoint(7.05,50.05),4326),"
                    " bbox = ST_MakeEnvelope(7.0,50.0,7.1,50.1,4326) WHERE id=20")
    conn.commit()
    return TestClient(create_app(DATABASE_URL))


def ids(body):
    return [(e["type"], e["id"]) for e in body.get("elements", [])]


def ask(client, query):
    return client.get("/api/interpreter", params={"data": query})


# --- selection ------------------------------------------------------------

def test_id_selector(client):
    body = ask(client, '[out:json];relation(20);out ids;').json()
    assert ids(body) == [("relation", 20)]


def test_id_list(client):
    body = ask(client, '[out:json];node(1,3);out ids;').json()
    assert ids(body) == [("node", 3)], "dependency node 1 is not published"


def test_not_equals_matches_absent_key(client):
    body = ask(client, f'[out:json];nwr["{PREFIX}:pota"!="x"];out ids;').json()
    assert ("way", 10) in ids(body)


def test_regex_filter(client):
    body = ask(client, f'[out:json];nwr["{PREFIX}:pota"~"^DE-"];out ids;').json()
    assert ids(body) == [("way", 10)]


def test_missing_filter(client):
    body = ask(client, f'[out:json];nwr["{PREFIX}:sota"][!"{PREFIX}:pota"];out ids;').json()
    assert ids(body) == [("relation", 20)]


def test_keyregex_filter(client):
    body = ask(client, '[out:json];nwr[~"callsign"~"EA"];out ids;').json()
    assert ids(body) == [("node", 3)]


# --- sets and recursion ---------------------------------------------------

def test_named_set_round_trip(client):
    body = ask(client, f'[out:json];way["{PREFIX}:pota"]->.a;.a out ids;').json()
    assert ids(body) == [("way", 10)]


def test_recursion_down_reaches_dependency_nodes(client):
    """`out body; >; out ids;` is how a client fetches a way's geometry."""
    body = ask(client, '[out:json];way(10);out ids;>;out ids;').json()
    assert set(ids(body)) == {("way", 10), ("node", 1), ("node", 2)}


def test_recursion_up_reaches_the_containing_way(client):
    body = ask(client, '[out:json];node(2);out ids;<;out ids;').json()
    assert set(ids(body)) == {("node", 2), ("way", 10)}


def test_transitive_recursion(client):
    body = ask(client, '[out:json];relation(20);out ids;>>;out ids;').json()
    assert set(ids(body)) == {("relation", 20), ("way", 10), ("node", 1), ("node", 2)}


def test_union_of_two_selectors(client):
    body = ask(client, f'[out:json];(way["{PREFIX}:pota"];relation["{PREFIX}:sota"];);out ids;').json()
    assert set(ids(body)) == {("way", 10), ("relation", 20)}


# --- serialisation --------------------------------------------------------

def test_out_tags_omits_geometry(client):
    body = ask(client, '[out:json];way(10);out tags;').json()
    element = body["elements"][0]
    assert element["tags"][f"{PREFIX}:pota"] == "DE-0133"
    assert "nodes" not in element and "center" not in element


def test_out_ids_is_minimal(client):
    body = ask(client, '[out:json];way(10);out ids;').json()
    assert set(body["elements"][0]) == {"type", "id"}


def test_out_geom_inlines_coordinates(client):
    body = ask(client, '[out:json];way(10);out geom;').json()
    geometry = body["elements"][0]["geometry"]
    assert geometry[0]["lat"] == pytest.approx(50.0)
    assert len(geometry) == 2


def test_out_center(client):
    body = ask(client, '[out:json];relation(20);out center;').json()
    element = body["elements"][0]
    assert element["center"]["lat"] == pytest.approx(50.05, abs=1e-6)
    assert "members" in element


def test_count_element(client):
    body = ask(client, '[out:json];nwr["communication:amateur_radio:pota"];out count;').json()
    assert body["elements"][0]["tags"] == {
        "nodes": "0", "ways": "1", "relations": "0", "total": "1"}


def test_key_filter_is_exact_not_a_prefix(client):
    """["k"] means "has this exact key", not "has a key starting with k".

    It is easy to assume prefix semantics because every tag here is namespaced;
    Overpass does not, and a shim that did would silently answer a different
    question.
    """
    body = ask(client, '[out:json];nwr["communication:amateur_radio"];out count;').json()
    assert body["elements"][0]["tags"]["total"] == "0"


def test_xml_output_is_wellformed(client):
    from lxml import etree
    response = ask(client, '[out:xml];way(10);out body;')
    assert response.headers["content-type"].startswith("application/osm3s+xml")
    root = etree.fromstring(response.content)
    assert root.tag == "osm"
    assert root.find("note") is not None
    assert root.find("way").get("id") == "10"


def test_timeout_setting_is_accepted(client):
    assert ask(client, '[out:json][timeout:25];node(3);out;').status_code == 200


def test_history_query_is_refused_by_name(client):
    r = ask(client, '[out:json][date:"2020-01-01T00:00:00Z"];node(3);out;')
    assert r.status_code == 400
    assert "date" in r.text


# --- out geom ------------------------------------------------------------
#
# potamap asks for `out geom` and runs the result through osmtogeojson, which
# reads geometry from *members*, not from the relation. A relation emitted
# without member geometry is silently dropped from the map -- the park does not
# appear and no error is raised anywhere.
#
# Overpass emits, for a way: bounds, geometry and nodes; for a relation: bounds
# and a members list where way members carry their own geometry and node members
# carry lat/lon. Verified against the reference instance.

@pytest.fixture()
def geom_client(conn):
    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO osm_node (id, lat, lon, retained, tags) VALUES
                       (1, 50.0, 7.0, false, '{}'),
                       (2, 50.1, 7.1, false, '{}'),
                       (3, 50.05, 7.05, true, '{}')""")
        cur.execute("""INSERT INTO osm_way (id, retained, node_count, tags) VALUES
                       (10, true, 2, %s)""", (Jsonb({f"{PREFIX}:pota": "DE-1"}),))
        cur.execute("INSERT INTO way_node VALUES (10,0,1),(10,1,2)")
        cur.execute("UPDATE osm_way SET geom = ST_SetSRID(ST_MakeLine("
                    "ST_MakePoint(7.0,50.0), ST_MakePoint(7.1,50.1)),4326) WHERE id=10")
        cur.execute("""INSERT INTO osm_relation (id, retained, member_count, tags) VALUES
                       (20, true, 2, %s)""", (Jsonb({f"{PREFIX}:pota": "DE-2"}),))
        cur.execute("INSERT INTO relation_member VALUES (20,0,'w',10,'outer'),(20,1,'n',3,'label')")
        cur.execute("UPDATE osm_relation SET geom = ST_SetSRID(ST_MakePoint(7.05,50.05),4326),"
                    " bbox = ST_MakeEnvelope(7.0,50.0,7.1,50.1,4326) WHERE id=20")
    conn.commit()
    return TestClient(create_app(DATABASE_URL))


def test_out_geom_way_carries_bounds_and_nodes(geom_client):
    body = ask(geom_client, '[out:json];way(10);out geom;').json()
    element = body["elements"][0]
    assert [p["lat"] for p in element["geometry"]] == [50.0, 50.1]
    assert element["nodes"] == [1, 2]
    assert element["bounds"]["minlat"] == pytest.approx(50.0)
    assert element["bounds"]["maxlon"] == pytest.approx(7.1)


def test_out_geom_relation_members_carry_geometry(geom_client):
    """osmtogeojson reads member geometry; without it the relation is dropped."""
    body = ask(geom_client, '[out:json];relation(20);out geom;').json()
    element = body["elements"][0]
    way_member = next(m for m in element["members"] if m["type"] == "way")
    assert [p["lat"] for p in way_member["geometry"]] == [50.0, 50.1]
    assert way_member["role"] == "outer"

    node_member = next(m for m in element["members"] if m["type"] == "node")
    assert node_member["lat"] == pytest.approx(50.05)
    assert node_member["lon"] == pytest.approx(7.05)


def test_out_geom_relation_has_bounds(geom_client):
    body = ask(geom_client, '[out:json];relation(20);out geom;').json()
    assert body["elements"][0]["bounds"]["minlat"] == pytest.approx(50.0)


def test_out_body_does_not_add_geometry(geom_client):
    """Only `out geom` inlines coordinates; body stays references only."""
    body = ask(geom_client, '[out:json];relation(20);out body;').json()
    element = body["elements"][0]
    assert "geometry" not in json.dumps(element["members"][0])


def test_out_geom_does_not_emit_center(geom_client):
    """center is `out center`; emitting it under `out geom` duplicates features.

    osmtogeojson turns any element carrying `center` into a Point as well as its
    real geometry. Measured on the POTA query: 84 correct features became 168.
    """
    body = ask(geom_client, '[out:json];way(10);out geom;').json()
    assert "center" not in body["elements"][0]

    rel = ask(geom_client, '[out:json];relation(20);out geom;').json()["elements"][0]
    assert "center" not in rel


def test_out_center_still_emits_center(geom_client):
    body = ask(geom_client, '[out:json];way(10);out center;').json()
    assert body["elements"][0]["center"]["lat"] == pytest.approx(50.05)


# --- bounds must not become a shape --------------------------------------
#
# osmtogeojson draws a relation's bounding box as a polygon whenever the
# relation has `bounds` and no member carrying geometry:
#
#   var has_full_geometry = rel.members.some(m => m.type == "node" && m.lat ||
#                                                m.type == "way" && m.geometry && ...);
#   if (has_full_geometry) fullGeometryRelation(rel);
#   else if (rel.bounds) boundsGeometry(rel);
#
# A superroute has only relation-type members, so it produced a quadrilateral
# the size of its whole extent -- measured in Germany as ten polygons spanning
# up to 7.8 degrees. The old Overpass never showed this only because it does not
# hold superroutes; ours does, because it keeps the dependency closure.
#
# Emitting no bounds for such a relation means it does not render at all, which
# is the same outcome as the old map and follows the rule the rest of this
# project uses: absent rather than wrong.

def test_superroute_gets_no_bounds_in_out_geom(conn):
    """A relation whose members are relations has nothing to draw from."""
    from psycopg.types.json import Jsonb as J
    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO osm_relation (id, retained, member_count, tags) VALUES
                       (30, true, 1, %s), (31, true, 1, %s), (32, true, 1, %s)""",
                    (J({f"{PREFIX}:pota": "SUB"}), J({f"{PREFIX}:pota": "SUPER"}),
                     J({f"{PREFIX}:pota": "WAYKID"})))
        cur.execute("INSERT INTO relation_member VALUES (30,0,'w',10,''),(32,0,'w',10,'')")
        cur.execute("INSERT INTO relation_member VALUES (31,0,'r',30,'')")
        cur.execute("""INSERT INTO osm_node (id, lat, lon, retained) VALUES
                       (1, 50.0, 7.0, false), (2, 50.1, 7.1, false)""")
        cur.execute("""INSERT INTO osm_way (id, retained, node_count, tags) VALUES
                       (10, true, 2, %s)""", (J({"highway": "path"}),))
        cur.execute("INSERT INTO way_node VALUES (10,0,1),(10,1,2)")
        cur.execute("UPDATE osm_way SET geom = ST_SetSRID(ST_MakeLine("
                    "ST_MakePoint(7.0,50.0), ST_MakePoint(7.1,50.1)),4326) WHERE id=10")
        for rid in (30, 31, 32):
            cur.execute("UPDATE osm_relation SET geom = ST_SetSRID(ST_MakePoint(7.05,50.05),4326),"
                        " bbox = ST_MakeEnvelope(7.0,50.0,7.1,50.1,4326) WHERE id=%s", (rid,))
    conn.commit()
    client = TestClient(create_app(DATABASE_URL))

    superroute = ask(client, '[out:json];relation(31);out geom;').json()["elements"][0]
    assert "bounds" not in superroute, (
        "bounds without member geometry becomes a bbox-shaped polygon")

    # A relation with real members keeps its bounds.
    normal = ask(client, '[out:json];relation(30);out geom;').json()["elements"][0]
    assert normal["bounds"]["minlat"] == pytest.approx(50.0)


def test_out_center_keeps_bounds_for_a_superroute(conn):
    """`out center` is how hamradiomap places markers; it needs the centre."""
    from psycopg.types.json import Jsonb as J
    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO osm_relation (id, retained, member_count, tags) VALUES
                       (40, true, 1, %s), (41, true, 1, %s)""",
                    (J({f"{PREFIX}:pota": "SUB"}), J({f"{PREFIX}:pota": "SUPER"})))
        cur.execute("INSERT INTO relation_member VALUES (41,0,'r',40,'')")
        for rid in (40, 41):
            cur.execute("UPDATE osm_relation SET geom = ST_SetSRID(ST_MakePoint(9.0,51.0),4326),"
                        " bbox = ST_MakeEnvelope(8.9,50.9,9.1,51.1,4326) WHERE id=%s", (rid,))
    conn.commit()
    client = TestClient(create_app(DATABASE_URL))

    element = ask(client, '[out:json];relation(41);out center tags;').json()["elements"][0]
    assert element["center"]["lat"] == pytest.approx(51.0, abs=1e-6)
    assert element["bounds"]["minlat"] == pytest.approx(50.9)
