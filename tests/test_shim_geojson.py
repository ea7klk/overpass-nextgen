"""The GeoJSON endpoint.

Exists because the Overpass JSON shape has to be converted before it can be
drawn, and the converter both deployed maps use is quadratic in relation member
count -- 113 s for a country view, against 143 ms to parse the equivalent
GeoJSON. Measured; see geojson.py.
"""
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
                       (1, 50.00, 7.00, false, '{}'),
                       (2, 50.10, 7.10, false, '{}'),
                       (3, 51.00, 8.00, true, %s)""",
                    (Jsonb({f"{PREFIX}:callsign": "EA7KLK"}),))
        cur.execute("""INSERT INTO osm_way (id, retained, node_count, tags) VALUES
                       (10, true, 2, %s)""", (Jsonb({f"{PREFIX}:pota": "DE-0133"}),))
        cur.execute("INSERT INTO way_node VALUES (10,0,1),(10,1,2)")
        cur.execute("UPDATE osm_way SET geom = ST_SetSRID(ST_MakeLine("
                    "ST_MakePoint(7.00,50.00), ST_MakePoint(7.10,50.10)),4326) WHERE id=10")
        cur.execute("""INSERT INTO osm_relation (id, retained, member_count, tags) VALUES
                       (20, true, 1, %s)""", (Jsonb({f"{PREFIX}:pota": "DE-0999"}),))
        cur.execute("INSERT INTO relation_member VALUES (20,0,'w',10,'outer')")
        cur.execute("UPDATE osm_relation SET geom = ST_SetSRID(ST_MakePoint(7.05,50.05),4326),"
                    " bbox = ST_MakeEnvelope(7.0,50.0,7.1,50.1,4326) WHERE id=20")
    conn.commit()
    return TestClient(create_app(DATABASE_URL))


def ask(client, query):
    return client.get("/api/geojson", params={"data": query})


def test_returns_a_feature_collection(client):
    r = ask(client, '[out:json];way(10);out geom;')
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/geo+json")
    body = r.json()
    assert body["type"] == "FeatureCollection"
    assert isinstance(body["features"], list)


def test_way_becomes_a_linestring(client):
    feature = ask(client, '[out:json];way(10);out geom;').json()["features"][0]
    assert feature["geometry"]["type"] == "LineString"
    # GeoJSON is [lon, lat]
    assert feature["geometry"]["coordinates"][0] == [7.0, 50.0]


def test_node_becomes_a_point(client):
    feature = ask(client, '[out:json];node(3);out geom;').json()["features"][0]
    assert feature["geometry"]["type"] == "Point"
    assert feature["geometry"]["coordinates"] == [8.0, 51.0]


def test_relation_folds_its_members_into_one_feature(client):
    """One feature per element: 74,346 country features become 516.

    A relation's member ways are geometry, not separate results. Emitting them
    individually is what makes the Overpass JSON path so expensive downstream.
    """
    body = ask(client, '[out:json];relation(20);out geom;').json()
    assert len(body["features"]) == 1
    feature = body["features"][0]
    assert feature["geometry"]["type"] == "LineString"
    assert feature["properties"]["type"] == "relation"
    assert feature["properties"]["id"] == 20


def test_multiple_member_ways_become_a_multilinestring(client, conn):
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO osm_node (id, lat, lon, retained) VALUES (4, 50.2, 7.2, false)""")
        cur.execute("""INSERT INTO osm_way (id, retained, node_count, tags) VALUES (11, true, 2, '{}')""")
        cur.execute("INSERT INTO way_node VALUES (11,0,2),(11,1,4)")
        cur.execute("UPDATE osm_way SET geom = ST_SetSRID(ST_MakeLine("
                    "ST_MakePoint(7.10,50.10), ST_MakePoint(7.20,50.20)),4326) WHERE id=11")
        cur.execute("INSERT INTO relation_member VALUES (20,1,'w',11,'')")
        cur.execute("UPDATE osm_relation SET member_count = 2 WHERE id=20")
    conn.commit()
    feature = ask(client, '[out:json];relation(20);out geom;').json()["features"][0]
    assert feature["geometry"]["type"] == "MultiLineString"
    assert len(feature["geometry"]["coordinates"]) == 2


def test_tags_are_on_the_feature(client):
    """The maps read properties.tags directly; no relation lookup needed."""
    feature = ask(client, '[out:json];relation(20);out geom;').json()["features"][0]
    assert feature["properties"]["tags"][f"{PREFIX}:pota"] == "DE-0999"


def test_out_center_gives_points(client):
    body = ask(client, '[out:json];relation(20);out center tags;').json()
    assert body["features"][0]["geometry"]["type"] == "Point"


def test_bounds_are_carried(client):
    feature = ask(client, '[out:json];way(10);out geom;').json()["features"][0]
    bounds = feature["properties"]["bounds"]
    assert bounds["minlat"] == pytest.approx(50.0)
    assert bounds["maxlon"] == pytest.approx(7.1)


def test_out_count_is_refused_by_name(client):
    """An empty collection would look like 'no results' rather than 'wrong endpoint'."""
    r = ask(client, '[out:json];way(10);out count;')
    assert r.status_code == 400
    assert "count" in r.text


def test_unknown_tag_returns_an_empty_collection(client):
    body = ask(client, f'[out:json];nwr["{PREFIX}:nonexistent"];out geom;').json()
    assert body["features"] == []


def test_post_works_like_get(client):
    r = client.post("/api/geojson", data={"data": '[out:json];way(10);out geom;'})
    assert r.status_code == 200
    assert r.json()["features"][0]["properties"]["id"] == 10


def test_compresses(client, conn):
    """The middleware covers every route, this one included.

    The body must be over the threshold, so this uses a tag large enough to
    matter -- a single way is 400 bytes and is correctly left alone.
    """
    with conn.cursor() as cur:
        cur.execute("INSERT INTO osm_node (id, lat, lon, retained, tags)"
                    " VALUES (9, 52.0, 9.0, true, %s)",
                    (Jsonb({f"{PREFIX}:callsign": "x" * 6000}),))
    conn.commit()

    plain = client.get("/api/geojson", params={"data": '[out:json];node(9);out;'},
                       headers={"Accept-Encoding": "identity"})
    packed = client.get("/api/geojson", params={"data": '[out:json];node(9);out;'},
                        headers={"Accept-Encoding": "gzip"})
    # TestClient decodes transparently, so the round trip is asserted in
    # test_shim_compression.py over a real socket. Here: the header is present
    # and the threshold was crossed.
    assert len(plain.content) > 6000
    assert "content-encoding" not in plain.headers
    assert packed.headers.get("content-encoding") == "gzip"


def test_cors_headers_are_present(client):
    r = client.get("/api/geojson", params={"data": '[out:json];way(10);out geom;'},
                   headers={"Origin": "https://potamap.ea7klk.es"})
    assert r.headers.get("access-control-allow-origin") == "*"
