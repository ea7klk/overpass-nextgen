"""Evaluation semantics: sets, recursion, filters, and output shape.

These run against a real PostGIS database and assert what Overpass would answer,
not merely that a query parses.
"""
import json

import psycopg
import contextlib

import pytest
from psycopg.types.json import Jsonb

from tests.conftest import requires_db, shim_client
from overpass_nextgen.db import set_state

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
    with shim_client() as c:
        yield c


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
    with shim_client() as c:
        yield c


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

def test_undrawable_relation_gets_no_bounds(conn, request):
    """A relation with nothing drawable anywhere must not become a box.

    This is the fallback osmtogeojson applies: bounds and no member geometry
    means the bounding box is drawn as a polygon. Suppressing bounds is what
    made the quadrilaterals disappear before the chains existed.
    """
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
    stack = contextlib.ExitStack()
    request.addfinalizer(stack.close)
    client = stack.enter_context(shim_client())

    # relation 33 holds only relation 34, whose single member is a node:
    # nothing anywhere resolves to a line, so there is nothing to draw.
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO osm_relation (id, retained, member_count, tags) VALUES
                       (33, true, 1, %s), (34, true, 1, %s)""",
                    (J({f"{PREFIX}:pota": "SUPER2"}), J({f"{PREFIX}:pota": "SUB2"})))
        cur.execute("INSERT INTO relation_member VALUES (33,0,'r',34,''),(34,0,'n',1,'')")
        for rid in (33, 34):
            cur.execute("UPDATE osm_relation SET geom = ST_SetSRID(ST_MakePoint(7.05,50.05),4326),"
                        " bbox = ST_MakeEnvelope(7.0,50.0,7.1,50.1,4326) WHERE id=%s", (rid,))
    conn.commit()

    undrawable = ask(client, '[out:json];relation(33);out geom;').json()["elements"][0]
    assert "bounds" not in undrawable, (
        "bounds without drawable members becomes a bbox-shaped polygon")

    # A relation with real members keeps its bounds.
    normal = ask(client, '[out:json];relation(30);out geom;').json()["elements"][0]
    assert normal["bounds"]["minlat"] == pytest.approx(50.0)


def test_out_center_keeps_bounds_for_a_superroute(conn, request):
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
    stack = contextlib.ExitStack()
    request.addfinalizer(stack.close)
    client = stack.enter_context(shim_client())

    element = ask(client, '[out:json];relation(41);out center tags;').json()["elements"][0]
    assert element["center"]["lat"] == pytest.approx(51.0, abs=1e-6)
    assert element["bounds"]["minlat"] == pytest.approx(50.9)


# --- superroutes must draw as paths --------------------------------------
#
# A superroute's members are relations, and Overpass inlines geometry for node
# and way members only. With no drawable member, osmtogeojson falls back to
# drawing the bounding box -- which is the quadrilateral reported over Germany.
#
# Flattening to descendant ways is correct but enormous: 11,363 ways and 89,533
# points for the Westweg. These tests pin the approach that is small enough to
# serve: merge the descendants into connected chains, simplify, and emit each
# chain as a synthetic way member.

@pytest.fixture()
def superroute_client(conn):
    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO osm_node (id, lat, lon, retained) VALUES
                       (1, 50.00, 7.00, false), (2, 50.10, 7.10, false),
                       (3, 50.25, 7.17, false), (4, 50.30, 7.30, false),
                       (5, 50.15, 7.1243, false), (6, 50.20, 7.1457, false)""")
        # two ways forming one continuous chain, belonging to a sub-relation
        cur.execute("""INSERT INTO osm_way (id, retained, node_count, tags) VALUES
                       (10, true, 2, %s), (11, true, 4, %s)""",
                    (Jsonb({"highway": "path"}), Jsonb({"highway": "path"})))
        cur.execute("INSERT INTO way_node VALUES"
                    " (10,0,1),(10,1,2),(11,0,2),(11,1,5),(11,2,6),(11,3,3)")
        cur.execute("UPDATE osm_way SET geom = ST_SetSRID(ST_MakeLine("
                    "ST_MakePoint(7.00,50.00), ST_MakePoint(7.10,50.10)),4326) WHERE id=10")
        # nodes 5 and 6 sit a thousandth of a degree off the straight line:
        # kept at street zoom, dropped at country zoom
        cur.execute("UPDATE osm_way SET geom = ST_SetSRID(ST_MakeLine(ARRAY["
                    "ST_MakePoint(7.10,50.10), ST_MakePoint(7.1243,50.15),"
                    "ST_MakePoint(7.1457,50.20), ST_MakePoint(7.17,50.25)]),4326)"
                    " WHERE id=11")
        # sub-relation holding those ways; the superroute holds only the sub-relation
        cur.execute("""INSERT INTO osm_relation (id, retained, member_count, tags) VALUES
                       (90, true, 2, %s), (91, true, 1, %s)""",
                    (Jsonb({f"{PREFIX}:sota": "SUB"}), Jsonb({f"{PREFIX}:pota": "SUPER"})))
        cur.execute("INSERT INTO relation_member VALUES (90,0,'w',10,''),(90,1,'w',11,'')")
        cur.execute("INSERT INTO relation_member VALUES (91,0,'r',90,'')")
        for rid in (90, 91):
            cur.execute("UPDATE osm_relation SET geom = ST_SetSRID(ST_MakePoint(7.1,50.1),4326),"
                        " bbox = ST_MakeEnvelope(7.0,50.0,7.2,50.2,4326) WHERE id=%s", (rid,))
    conn.commit()
    with shim_client() as c:
        yield c


def test_superroute_geom_is_drawn_as_paths(superroute_client):
    body = ask(superroute_client, '[out:json];relation(91);out geom;').json()
    element = body["elements"][0]
    ways = [m for m in element["members"] if m["type"] == "way"]
    assert ways, "the superroute must carry drawable geometry"
    assert all(w.get("geometry") for w in ways), "each member must have coordinates"
    points = sum(len(w["geometry"]) for w in ways)
    assert points >= 3, "a two-way chain needs at least three points"
    assert "bounds" in element, "a drawable relation keeps bounds"


def test_superroute_geom_is_not_a_bounding_box(superroute_client):
    """The reported bug: four corners forming a rectangle over the extent."""
    body = ask(superroute_client, '[out:json];relation(91);out geom;').json()
    points = [p for m in body["elements"][0]["members"] if m["type"] == "way"
              for p in (m.get("geometry") or [])]
    corners = {(50.0, 7.0), (50.0, 7.2), (50.2, 7.2), (50.2, 7.0)}
    seen = {(round(p["lat"], 6), round(p["lon"], 6)) for p in points}
    assert not seen <= corners, "the geometry is the bounding box corners"
    assert seen >= {(50.0, 7.0), (50.1, 7.1)}, "the trail's own vertices must be present"


def test_chain_geometry_stays_within_the_relation(superroute_client):
    body = ask(superroute_client, '[out:json];relation(91);out geom;').json()
    for member in body["elements"][0]["members"]:
        for point in member.get("geometry") or []:
            assert 49.9 < point["lat"] < 50.3 and 6.9 < point["lon"] < 7.3


def test_superroute_members_keep_their_real_way_ids(superroute_client):
    """Nothing is merged: every descendant way appears as itself.

    Merging would shrink the payload further by fusing ways into chains, but it
    invents ids that do not exist upstream and loses the way's own identity. The
    response stays a faithful account of the relation instead.
    """
    body = ask(superroute_client, '[out:json];relation(91);out geom;').json()
    refs = sorted(m["ref"] for m in body["elements"][0]["members"] if m["type"] == "way")
    assert refs == [10, 11], "the real descendant ways, unmerged"
    assert all(r > 0 for r in refs), "these are real OSM ids"


def test_simplification_scales_with_the_viewport(superroute_client):
    """A wide view gets fewer vertices than a close one, for the same relation."""
    coarse = ask(superroute_client,
                 '[out:json];relation(91)(45.0,2.0,55.0,15.0);out geom;').json()
    fine = ask(superroute_client,
               '[out:json];relation(91)(50.09,7.09,50.11,7.11);out geom;').json()

    def points(body):
        return sum(len(m.get("geometry") or [])
                   for m in body["elements"][0]["members"] if m["type"] == "way")

    assert points(coarse) < points(fine), (
        "the same trail must not carry country-scale detail when zoomed in")


def test_geometry_budget_is_bounded_both_ways():
    """Degenerate viewports must not produce absurd tolerances."""
    from overpass_nextgen.shim.evaluate import (MAX_TOLERANCE_DEG, MIN_TOLERANCE_DEG,
                                                geometry_budget)
    assert geometry_budget((0.0, -180.0, 80.0, 180.0))[0] == MAX_TOLERANCE_DEG
    assert geometry_budget((50.0, 7.0, 50.0001, 7.0001))[0] == MIN_TOLERANCE_DEG
    # no bbox at all: no zoom to infer, so the coarsest setting
    assert geometry_budget(None)[0] == MAX_TOLERANCE_DEG


def test_precision_follows_zoom():
    from overpass_nextgen.shim.evaluate import geometry_budget
    assert geometry_budget((50.0, 7.0, 50.01, 7.01))[1] == 7      # street level
    assert geometry_budget((49.0, 6.0, 51.0, 8.0))[1] == 6        # region
    assert geometry_budget((47.0, 5.5, 55.0, 15.5))[1] == 5       # country


def test_out_body_keeps_the_true_member_list(superroute_client):
    """The rewrite is a presentation of geometry, not a change to the relation."""
    body = ask(superroute_client, '[out:json];relation(91);out body;').json()
    members = body["elements"][0]["members"]
    assert [m["type"] for m in members] == ["relation"]
    assert members[0]["ref"] == 90


def test_normal_relation_geometry_is_not_rewritten(superroute_client):
    """A relation with real way members keeps those members and their ids."""
    body = ask(superroute_client, '[out:json];relation(90);out geom;').json()
    refs = sorted(m["ref"] for m in body["elements"][0]["members"])
    assert refs == [10, 11], "real members must keep their OSM ids"


def test_a_large_relation_is_not_detailed_beyond_its_own_scale():
    """A 7-degree trail must not come back at 5 m detail for a street viewport."""
    from overpass_nextgen.shim.evaluate import geometry_budget, _relation_tolerance
    viewport = (50.05, 7.05, 50.10, 7.10)
    tol, _ = geometry_budget(viewport)
    trail = (47.7, 7.7, 54.8, 10.8)          # the Westweg's extent
    assert _relation_tolerance(trail, tol) > tol * 10, (
        "the relation's own size must bound its detail")

    # but a small relation keeps the viewport's tolerance
    small = (50.05, 7.05, 50.06, 7.06)
    assert _relation_tolerance(small, tol) == tol


# --- round-trip count ----------------------------------------------------
#
# Simplification cut the payload (818k points -> 234k on the Germany query) but
# the server still took 2.6 s, because it issued 290 database queries: one per
# relation for member geometry, one per superroute for its expansion. Measured
# by profiling: _expand_superroute 1.5 s over 16 calls, _add_member_geometry
# 1.1 s over 274. Geometry assembly must not scale with the number of relations.

def test_geometry_assembly_uses_a_bounded_number_of_queries(conn):
    """Relations must be assembled in bulk, not one query at a time.

    Before this, a country view issued ~290 queries; every extra relation cost
    another round trip. The assertion is on the shape of the work, not on a
    millisecond, so it stays valid as the dataset grows.
    """
    from overpass_nextgen.shim import evaluate as ev

    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO osm_node (id, lat, lon, retained) VALUES
                       (1, 50.00, 7.00, false), (2, 50.10, 7.10, false),
                       (3, 50.20, 7.20, false), (4, 50.30, 7.30, false)""")
        cur.execute("""INSERT INTO osm_way (id, retained, node_count, tags) VALUES
                       (10, true, 2, %s), (11, true, 2, %s)""",
                    (Jsonb({"highway": "path"}), Jsonb({"highway": "path"})))
        cur.execute("INSERT INTO way_node VALUES (10,0,1),(10,1,2),(11,0,2),(11,1,3)")
        cur.execute("UPDATE osm_way SET geom = ST_SetSRID(ST_MakeLine("
                    "ST_MakePoint(7.0,50.0), ST_MakePoint(7.1,50.1)),4326) WHERE id=10")
        cur.execute("UPDATE osm_way SET geom = ST_SetSRID(ST_MakeLine("
                    "ST_MakePoint(7.1,50.1), ST_MakePoint(7.2,50.2)),4326) WHERE id=11")
        # several ordinary relations plus a superroute, so a per-relation query
        # would be plainly visible in the count
        for rid in range(100, 120):
            cur.execute("""INSERT INTO osm_relation (id, retained, member_count, tags)
                           VALUES (%s, true, 2, %s)""",
                        (rid, Jsonb({f"{PREFIX}:sota": f"S{rid}"})))
            cur.execute("INSERT INTO relation_member VALUES (%s,0,'w',10,''),(%s,1,'w',11,'')",
                        (rid, rid))
            cur.execute("UPDATE osm_relation SET geom = ST_SetSRID(ST_MakePoint(7.1,50.1),4326),"
                        " bbox = ST_MakeEnvelope(7.0,50.0,7.2,50.2,4326) WHERE id=%s", (rid,))
        cur.execute("""INSERT INTO osm_relation (id, retained, member_count, tags)
                       VALUES (200, true, 2, %s)""", (Jsonb({f"{PREFIX}:pota": "SUPER"}),))
        cur.execute("INSERT INTO relation_member VALUES (200,0,'r',100,''),(200,1,'r',101,'')")
        cur.execute("UPDATE osm_relation SET geom = ST_SetSRID(ST_MakePoint(7.1,50.1),4326),"
                    " bbox = ST_MakeEnvelope(7.0,50.0,7.2,50.2,4326) WHERE id=200")
    conn.commit()

    calls = []
    real_cursor = psycopg.Cursor.execute

    def counting(self, query, params=None, **kw):
        calls.append(query.split("\n")[0][:40])
        return real_cursor(self, query, params, **kw)

    monkey = pytest.MonkeyPatch()
    monkey.setattr(psycopg.Cursor, "execute", counting)
    try:
        with shim_client() as client:
            # every relation in scope: 20 ordinary ones plus the superroute
            body = ask(client, '[out:json];relation["communication:amateur_radio:sota"];out geom;').json()
    finally:
        monkey.undo()

    assert body["elements"], "the relations must actually be returned"
    assert len(calls) <= 12, (
        f"{len(calls)} queries for 3 relations; assembly must be batched, "
        f"not one query per relation. queries: {calls}")


def test_superroute_expansion_is_limited_to_the_viewport(conn, request):
    """Only the descent the window can show.

    Measured on a city view of the Black Forest: five trails intersect the
    window, their combined descent is 26,439 ways, and 28 of those cross the
    window. The other 26,411 are paid for in transfer, in JSON parsing, and in
    osmtogeojson's quadratic scan over every way member -- 71 s for a country
    view in the browser.

    Ways are kept whole: a way that crosses the boundary is included entire.
    Nothing is clipped, merged or dropped.
    """
    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO osm_node (id, lat, lon, retained) VALUES
                       (1, 50.00, 7.00, false), (2, 50.10, 7.10, false),
                       (3, 60.00, 7.00, false), (4, 60.10, 7.10, false)""")
        cur.execute("""INSERT INTO osm_way (id, retained, node_count, tags) VALUES
                       (10, true, 2, %s), (11, true, 2, %s)""",
                    (Jsonb({"highway": "path"}), Jsonb({"highway": "path"})))
        cur.execute("INSERT INTO way_node VALUES (10,0,1),(10,1,2),(11,0,3),(11,1,4)")
        # way 10 sits in the view, way 11 far north of it
        cur.execute("UPDATE osm_way SET geom = ST_SetSRID(ST_MakeLine("
                    "ST_MakePoint(7.0,50.0), ST_MakePoint(7.1,50.1)),4326) WHERE id=10")
        cur.execute("UPDATE osm_way SET geom = ST_SetSRID(ST_MakeLine("
                    "ST_MakePoint(7.0,60.0), ST_MakePoint(7.1,60.1)),4326) WHERE id=11")
        cur.execute("""INSERT INTO osm_relation (id, retained, member_count, tags) VALUES
                       (90, true, 2, %s), (91, true, 1, %s)""",
                    (Jsonb({f"{PREFIX}:sota": "SUB"}), Jsonb({f"{PREFIX}:pota": "SUPER"})))
        cur.execute("INSERT INTO relation_member VALUES (90,0,'w',10,''),(90,1,'w',11,'')")
        cur.execute("INSERT INTO relation_member VALUES (91,0,'r',90,'')")
        for rid in (90, 91):
            cur.execute("UPDATE osm_relation SET geom = ST_SetSRID(ST_MakePoint(7.05,50.05),4326),"
                        " bbox = ST_MakeEnvelope(7.0,50.0,7.1,60.1,4326) WHERE id=%s", (rid,))
    conn.commit()
    stack = contextlib.ExitStack()
    request.addfinalizer(stack.close)
    client = stack.enter_context(shim_client())

    # a window around way 10 only
    in_view = ask(client, '[out:json];relation(91)(49.9,6.9,50.2,7.2);out geom;').json()
    refs = [m["ref"] for m in in_view["elements"][0]["members"] if m["type"] == "way"]
    assert refs == [10], f"expected only the visible way, got {refs}"

    # no bbox at all: nothing to trim, so both come back
    unbounded = ask(client, '[out:json];relation(91);out geom;').json()
    refs = sorted(m["ref"] for m in unbounded["elements"][0]["members"] if m["type"] == "way")
    assert refs == [10, 11], "without a viewport there is nothing to trim"

    # the element itself is always returned, whatever the window
    assert in_view["elements"][0]["type"] == "relation"
    assert in_view["elements"][0]["id"] == 91
