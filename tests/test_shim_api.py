"""End-to-end shim behaviour against a real PostGIS database."""
import json
import pytest
from psycopg.types.json import Jsonb
from tests.conftest import requires_db, shim_client
from overpass_nextgen.db import set_state

pytestmark = requires_db
PREFIX = "communication:amateur_radio"

PARK = {"communication:amateur_radio:pota": "DE-0133", "name": "Test Park"}


@pytest.fixture()
def client(conn):
    with conn.cursor() as cur:
        # a root way with geometry
        cur.execute("INSERT INTO osm_node (id, lat, lon) VALUES (1, 50.90, 7.00), (2, 51.00, 7.30)")
        cur.execute(
            """INSERT INTO osm_way (id, tags, retained, node_count) VALUES
               (10, %s, true, 2)""",
            (Jsonb(PARK),),
        )
        cur.execute("INSERT INTO way_node VALUES (10,0,1),(10,1,2)")
        cur.execute(
            "UPDATE osm_way SET geom = ST_SetSRID(ST_MakeLine(ST_MakePoint(7.00,50.90), ST_MakePoint(7.30,51.00)),4326) WHERE id=10"
        )
        # a root node
        cur.execute(
            "INSERT INTO osm_node (id, lat, lon, tags, retained) VALUES (3, 50.95, 7.10, %s, true)",
            (Jsonb({"communication:amateur_radio:callsign": "EA7KLK"}),),
        )
        # a root relation
        cur.execute(
            "INSERT INTO osm_relation (id, tags, retained, member_count) VALUES (20, %s, true, 1)",
            (Jsonb({"communication:amateur_radio:pota": "DE-0767"}),),
        )
        cur.execute("INSERT INTO relation_member VALUES (20,0,'w',10,'')")
        cur.execute(
            "UPDATE osm_relation SET geom = ST_SetSRID(ST_MakePoint(7.15, 50.95),4326),"
            " bbox = ST_Envelope(ST_Collect(ST_SetSRID(ST_MakePoint(7.0,50.9),4326),"
            " ST_SetSRID(ST_MakePoint(7.3,51.0),4326))) WHERE id=20"
        )
        # a non-retained dependency node far away: must never be returned
        cur.execute("INSERT INTO osm_node (id, lat, lon, retained) VALUES (4, 10.0, 10.0, false)")
        set_state(conn, 7400591, "2026-12-04T11:52:06Z")
    conn.commit()
    with shim_client() as c:
        yield c


BBOX = "50.9,7.0,51.0,7.3"

def get_count(client, key="communication:amateur_radio:pota"):
    q = f'[out:json][timeout:25];(nwr["{key}"]({BBOX}););out count;'
    r = client.post("/api/interpreter", data={"data": q})
    assert r.status_code == 200, r.text
    return r.json()

def test_envelope_shape(client):
    body = get_count(client)
    assert body["version"] == 0.6
    assert body["generator"].startswith("overpass-nextgen")
    assert "timestamp_osm_base" in body["osm3s"]
    assert body["osm3s"]["timestamp_osm_base"].startswith("2026-12-04")
    assert "openstreetmap.org" in body["osm3s"]["copyright"] and "ODbL" in body["osm3s"]["copyright"]

def test_count_element_uses_strings(client):
    body = get_count(client)
    el = body["elements"][0]
    assert el["type"] == "count"
    assert el["id"] == 0
    assert set(el["tags"]) == {"nodes", "ways", "relations", "total"}
    assert all(isinstance(v, str) for v in el["tags"].values())

def test_count_values(client):
    tags = get_count(client)["elements"][0]["tags"]
    assert tags == {"nodes": "0", "ways": "1", "relations": "1", "total": "2"}, tags

def test_out_center_tags_shape(client):
    q = f'[out:json][timeout:25];(nwr["communication:amateur_radio:pota"]({BBOX}););out center tags;'
    body = client.post("/api/interpreter", data={"data": q}).json()
    assert isinstance(body["elements"], list) and body["elements"]
    way = next(e for e in body["elements"] if e["type"] == "way")
    assert way["id"] == 10
    assert way["tags"]["communication:amateur_radio:pota"] == "DE-0133"
    assert 50.9 <= way["center"]["lat"] <= 51.0
    assert 7.0 <= way["center"]["lon"] <= 7.3
    assert set(way["bounds"]) == {"minlat", "minlon", "maxlat", "maxlon"}
    rel = next(e for e in body["elements"] if e["type"] == "relation")
    assert rel["tags"]["communication:amateur_radio:pota"] == "DE-0767"

def test_non_retained_dependency_never_returned(client):
    q = f'[out:json];nwr["communication:amateur_radio:pota"](10.0,10.0,10.0,10.0);out count;'
    body = client.post("/api/interpreter", data={"data": q}).json()
    assert body["elements"][0]["tags"]["total"] == "0"

def test_bbox_is_respected(client):
    outside = "0.0,0.0,1.0,1.0"
    q = f'[out:json];nwr["communication:amateur_radio:pota"]({outside});out count;'
    body = client.post("/api/interpreter", data={"data": q}).json()
    assert body["elements"][0]["tags"]["total"] == "0"

def test_limit_is_applied(client):
    q = f'[out:json];nwr["communication:amateur_radio:pota"]({BBOX});out 1;'
    body = client.post("/api/interpreter", data={"data": q}).json()
    assert len(body["elements"]) == 1

def test_get_method_works(client):
    q = f'[out:json];nwr["communication:amateur_radio:pota"]({BBOX});out count;'
    r = client.get("/api/interpreter", params={"data": q})
    assert r.status_code == 200 and r.json()["elements"][0]["type"] == "count"


TURBO_SPELLINGS = (
    "/api/interpreter",          # Turbo server value https://host/api/
    "/api/interpreter/",         # server value with a trailing slash
    "/api/interpreter/interpreter",  # server value https://host/api/interpreter/
    "/api/interpreterinterpreter",   # server value https://host/api/interpreter
    "/apiinterpreter",            # server value https://host/api
    "/interpreter",              # server value https://host/
)

@pytest.mark.parametrize("path", TURBO_SPELLINGS)
def test_turbo_endpoint_spellings_all_serve_the_interpreter(client, path):
    """Overpass Turbo appends `interpreter` to its Server field.

    Pasting the complete interpreter URL into that field makes Turbo request
    `/api/interpreterinterpreter` (or `/api/interpreter/interpreter`). Those
    used to be 404; they now answer the same as the canonical endpoint.
    """
    q = f'[out:json];nwr({BBOX});out geom;'
    post = client.post(path, data={"data": q})
    assert post.status_code == 200, (path, post.text)
    body = post.json()
    assert {e["type"] for e in body["elements"]} == {"node", "way", "relation"}
    get = client.get(path, params={"data": q})
    assert get.status_code == 200
    assert get.json() == body


@pytest.mark.parametrize("path", TURBO_SPELLINGS)
def test_turbo_endpoint_spellings_have_cors_headers(client, path):
    q = f'[out:json];nwr({BBOX});out count;'
    post = client.post(path, data={"data": q}, headers={"Origin": "https://overpass-turbo.eu"})
    assert post.headers.get("access-control-allow-origin") == "*"
    preflight = client.options(
        path, headers={"Origin": "https://overpass-turbo.eu",
                       "Access-Control-Request-Method": "POST",
                       "Access-Control-Request-Headers": "content-type"})
    assert preflight.status_code in (200, 204)
    assert preflight.headers.get("access-control-allow-origin") == "*"

def test_relation_selected_by_extent_not_centre(client, conn):
    """Overpass returns a relation when any member intersects the bbox.

    Measured against production: filtering on the centre drops relations that
    straddle the edge, which is why relations carry an extent as well as a
    centre.
    """
    with conn.cursor() as cur:
        cur.execute("INSERT INTO osm_node (id, lat, lon) VALUES (900, 50.0, 7.0)")
        cur.execute(
            "INSERT INTO osm_relation (id, tags, retained, member_count) VALUES (30, %s, true, 2)",
            (Jsonb({"communication:amateur_radio:pota": "EDGE"}),),
        )
        cur.execute("INSERT INTO relation_member VALUES (30,0,'n',900,'')")
        # centre far outside the query bbox; extent crosses into it
        cur.execute(
            "UPDATE osm_relation SET geom = ST_SetSRID(ST_MakePoint(7.0, 50.0),4326),"
            " bbox = ST_Envelope(ST_Collect(ST_SetSRID(ST_MakePoint(7.0,50.0),4326),"
            " ST_SetSRID(ST_MakePoint(7.2,50.95),4326))) WHERE id = 30"
        )
    conn.commit()
    q = f'[out:json];nwr["communication:amateur_radio:pota"]({BBOX});out count;'
    tags = client.post("/api/interpreter", data={"data": q}).json()["elements"][0]["tags"]
    assert tags["relations"] == "2", tags


def test_keyless_selector_returns_retained_objects(client):
    """pota-api sends node(s,w,n,e) with no tag filter."""
    q = f'[out:json];node({BBOX});out 3;'
    body = client.post("/api/interpreter", data={"data": q}).json()
    assert len(body["elements"]) == 1
    assert body["elements"][0]["type"] == "node"
    assert body["elements"][0]["id"] == 3

def test_union_across_two_keys(client):
    q = ('[out:json];(nwr["communication:amateur_radio:pota"](' + BBOX + ');'
         'nwr["communication:amateur_radio:callsign"](' + BBOX + '););out count;')
    tags = client.post("/api/interpreter", data={"data": q}).json()["elements"][0]["tags"]
    assert tags["total"] == "3", tags

def test_malformed_query_returns_400_not_empty(client):
    r = client.post("/api/interpreter", data={"data": "[out:json];way(around:100;out;"})
    assert r.status_code == 400
    assert "parse error" in r.text.lower()
    assert "elements" not in r.text or '"elements": []' not in r.text

def test_missing_data_parameter_returns_400(client):
    assert client.post("/api/interpreter", data={}).status_code == 400

def test_oversized_bbox_rejected(client):
    q = '[out:json];nwr["communication:amateur_radio:pota"](-90,-180,90,180);out count;'
    r = client.post("/api/interpreter", data={"data": q})
    assert r.status_code == 400
    assert "area" in r.text.lower()

def test_healthz(client):
    assert client.get("/healthz").status_code == 200

def test_status_endpoint(client):
    r = client.get("/api/status")
    assert r.status_code == 200 and "7400591" in r.text


# --- CORS ----------------------------------------------------------------
#
# The map is served from one hostname and queries the shim on another, so every
# request is cross-origin. Without an Access-Control-Allow-Origin header the
# browser discards the response: the page renders, the map stays empty, and
# nothing server-side ever records an error. Overpass sends `*`; so must we.

ORIGIN = "https://hamradiomap.ea7klk.es"


def test_cors_header_on_get(client):
    r = client.get("/api/interpreter",
                   params={"data": "[out:json];node(1);out;"},
                   headers={"Origin": ORIGIN})
    assert r.headers.get("access-control-allow-origin") == "*"


def test_cors_header_on_post(client):
    """The map posts its query, so the POST response needs the header too."""
    r = client.post("/api/interpreter", data={"data": "[out:json];node(1);out;"},
                    headers={"Origin": ORIGIN})
    assert r.headers.get("access-control-allow-origin") == "*"


def test_cors_header_on_errors(client):
    """A 400 without CORS looks, in the browser, exactly like a network failure."""
    r = client.get("/api/interpreter", params={"data": "not a query"},
                   headers={"Origin": ORIGIN})
    assert r.status_code == 400
    assert r.headers.get("access-control-allow-origin") == "*"


def test_cors_preflight_is_answered(client):
    r = client.options("/api/interpreter",
                       headers={"Origin": ORIGIN,
                                "Access-Control-Request-Method": "POST",
                                "Access-Control-Request-Headers": "content-type"})
    assert r.status_code in (200, 204)
    assert "POST" in r.headers.get("access-control-allow-methods", "")
