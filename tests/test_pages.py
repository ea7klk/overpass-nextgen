"""The /queue and /database pages: readable, escaped, and honest when empty."""
import pytest

from tests.conftest import requires_db, shim_client
from overpass_nextgen.db import set_state

pytestmark = requires_db


@pytest.fixture()
def client(conn):
    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO osm_node (id, lat, lon, retained) VALUES
                       (1, 50.0, 7.0, false),
                       (2, 50.1, 7.1, true)""")
        cur.execute("INSERT INTO osm_way (id, retained, node_count) VALUES (10, true, 2)")
        cur.execute("""INSERT INTO enrichment_queue
                         (key, version, first_seen, attempts, next_try_at, last_error)
                       VALUES ('relation:60', 4, 7401100, 0, now(), NULL)""")
        cur.execute("""INSERT INTO enrichment_queue
                         (key, version, first_seen, attempts, next_try_at, last_error)
                       VALUES ('way:99', 2, 7401050, 3, now() + interval '1 hour',
                               'ResolveError: HTTP 429')""")
    conn.commit()
    with shim_client() as c:
        yield c


# --- queue ---------------------------------------------------------------

def test_queue_page_renders(client):
    r = client.get("/queue")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "Enrichment queue" in r.text
    assert "relation:60" in r.text
    assert "way:99" in r.text


def test_queue_page_distinguishes_waiting_from_backed_off(client):
    r = client.get("/queue")
    assert "due now" in r.text.lower()
    assert "ResolveError: HTTP 429" in r.text


def test_queue_page_escapes_error_text(client, conn):
    """last_error comes from a failed HTTP call; it is not trusted markup."""
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO enrichment_queue
                         (key, version, first_seen, next_try_at, last_error)
                       VALUES ('node:5', 1, 1, now(), '<script>alert(1)</script>')""")
    conn.commit()

    r = client.get("/queue")
    assert "<script>alert(1)</script>" not in r.text
    assert "&lt;script&gt;" in r.text


def test_queue_page_empty_state_explains_itself(client, conn):
    with conn.cursor() as cur:
        cur.execute("DELETE FROM enrichment_queue")
    conn.commit()

    r = client.get("/queue")
    assert r.status_code == 200
    assert "queue is empty" in r.text.lower()


def test_queue_json_is_available(client):
    r = client.get("/api/queue.json")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 2
    assert {e["key"] for e in body["entries"]} == {"relation:60", "way:99"}


# --- database ------------------------------------------------------------

def test_database_page_renders(client):
    r = client.get("/database")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "Database" in r.text


def test_database_page_states_entities_and_dependencies_separately(client):
    r = client.get("/database")
    assert "Entities" in r.text
    assert "Dependencies" in r.text
    # 2 entities (node 2, way 10), 1 dependency (node 1)
    # the cursor gives the counts a date; the digits are grouped for reading
    assert "As of replication sequence" in r.text
    assert "7,401,202" in r.text


def test_database_json_reports_counts(client):
    r = client.get("/api/database.json")
    assert r.status_code == 200
    body = r.json()
    assert body["entities"]["total"] == 2
    assert body["dependencies"]["total"] == 1
    assert body["objects_total"] == 3
    assert body["size_bytes"] > 0
    assert body["sequence"] == 7401202


def test_database_page_survives_an_empty_database(client, conn):
    with conn.cursor() as cur:
        cur.execute("DELETE FROM way_node")
        cur.execute("DELETE FROM osm_node")
        cur.execute("DELETE FROM osm_way")
    conn.commit()

    r = client.get("/database")
    assert r.status_code == 200
    assert "0" in r.text


def test_queue_page_explains_the_overpass_rules(client):
    r = client.get("/queue")
    assert "public Overpass instance" in r.text
    assert "one object per request" in r.text
    assert "60&ndash;240" in r.text
    assert "15 s, doubling" in r.text
    assert "Only one request is ever in flight" in r.text


def test_updates_page_credits_the_overpass_instance(client):
    r = client.get("/updates")
    assert r.status_code == 200
    assert "public Overpass instance" in r.text


def test_database_page_mentions_nightly_compaction(client):
    r = client.get("/database")
    assert r.status_code == 200
    assert "Nightly compaction" in r.text
    assert "No compaction has run yet" in r.text
