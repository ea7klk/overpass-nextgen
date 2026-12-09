"""The update log: what arrived, what changed, and what it cost.

Two requirements meet in this file. Every applied diff is counted, so "how many
updates arrived" has an answer. And a diff that changes a row the database
already holds is not merely applied but *visible* -- until this table existed,
an edit to a dependency was indistinguishable from nothing happening.
"""
import pytest
from fastapi.testclient import TestClient

from tests.conftest import requires_db, DATABASE_URL
from overpass_nextgen.db import set_state
from overpass_nextgen.parse import DiffObject
from overpass_nextgen.shim.api import create_app
from overpass_nextgen.writer import apply_diff

pytestmark = requires_db
PREFIX = "communication:amateur_radio"


def node(i, lat=50.0, lon=7.0, tags=None, action="modify", version=1):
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


def apply(conn, objects, seq=1, resolve=None, target=None):
    return apply_diff(conn, PREFIX, objects, seq, "2026-01-01T00:00:00Z",
                      resolve=resolve, target=target)


def row(conn, seq):
    with conn.cursor() as cur:
        cur.execute(
            """SELECT new_entities, updated_entities, new_dependencies,
                      updated_dependencies, dependencies_identified,
                      dependencies_present, dependencies_fetched, deleted
                 FROM update_log WHERE sequence = %s""",
            (seq,))
        found = cur.fetchone()
    if found is None:
        return None
    keys = ("new_entities", "updated_entities", "new_dependencies",
            "updated_dependencies", "dependencies_identified",
            "dependencies_present", "dependencies_fetched", "deleted")
    return dict(zip(keys, found))


# --- what the writer records ---------------------------------------------

def test_every_applied_diff_is_counted(conn):
    """The denominator: a diff touching nothing we hold still counts as received."""
    apply(conn, [node(1, tags={"amenity": "bench"})], seq=10)
    assert row(conn, 10) == {
        "new_entities": 0, "updated_entities": 0, "new_dependencies": 0,
        "updated_dependencies": 0, "dependencies_identified": 0,
        "dependencies_present": 0, "dependencies_fetched": 0, "deleted": 0,
    }


def test_new_entity_and_its_fetched_dependencies_are_counted(conn):
    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=11,
          resolve=lambda missing: [node(1), node(2)])
    r = row(conn, 11)
    assert r["new_entities"] == 1
    assert r["new_dependencies"] == 2      # the two nodes, fetched for this diff
    assert r["dependencies_identified"] == 2
    assert r["dependencies_present"] == 0  # neither was held beforehand
    # Both were produced by the resolver rather than carried by the diff, so
    # they are fetched now; anything queued instead is credited later.
    assert r["dependencies_fetched"] == 2


def test_dependencies_already_held_are_counted_separately(conn):
    apply(conn, [way(10, [1, 2], {"communication:amateur_radio:pota": "X"})], seq=12,
          resolve=lambda missing: [node(1), node(2)])
    apply(conn, [way(11, [1, 2], {"communication:amateur_radio:pota": "Y"})], seq=13)
    r = row(conn, 13)
    assert r["new_entities"] == 1
    assert r["dependencies_identified"] == 2
    assert r["dependencies_present"] == 2  # both nodes were already in the database
    assert r["new_dependencies"] == 0


def test_update_to_a_stored_dependency_is_counted(conn):
    """A moved node is applied *and* recorded.

    The requirement is explicit: an update to an entity or dependency already in
    the database must be applied, and must show up in the list. The first half
    was already true (`upsert` is an ON CONFLICT DO UPDATE); this pins both.
    """
    apply(conn, [way(10, [1], {"communication:amateur_radio:pota": "X"})], seq=14,
          resolve=lambda missing: [node(1, 50.0, 7.0)])
    apply(conn, [node(1, 51.0, 8.0)], seq=15)

    with conn.cursor() as cur:
        cur.execute("SELECT lat, lon FROM osm_node WHERE id = 1")
        assert cur.fetchone() == (51.0, 8.0)      # applied

    r = row(conn, 15)
    assert r["updated_dependencies"] == 1          # and recorded
    assert r["new_entities"] == 0
    assert r["new_dependencies"] == 0


def test_update_to_a_stored_entity_is_counted(conn):
    apply(conn, [way(10, [1], {"communication:amateur_radio:pota": "X"})], seq=16,
          resolve=lambda missing: [node(1)])
    apply(conn, [way(10, [1], {"communication:amateur_radio:pota": "Y"})], seq=17)
    r = row(conn, 17)
    assert r["updated_entities"] == 1
    assert r["new_entities"] == 0


def test_a_resolution_pass_does_not_write_an_update_row(conn):
    """Resolving a queued object is not a received update.

    `resolve_one` calls the same function with `target` set. Logging that as an
    update would overwrite the real diff's row with the resolution's numbers.
    """
    apply(conn, [way(10, [1], {"communication:amateur_radio:pota": "X"})], seq=18,
          resolve=lambda missing: [node(1)])
    before = row(conn, 18)
    apply(conn, [node(1), node(2)], seq=18, target="node:2")
    assert row(conn, 18) == before


def test_reapplying_a_sequence_keeps_the_fetched_credit(conn):
    """Credit already attributed by the worker must survive a re-apply.

    `dependencies_fetched` is incremented over the following minutes as the
    queue drains. A retry of the same diff must not reset it to zero.
    """
    apply(conn, [way(10, [1], {"communication:amateur_radio:pota": "X"})], seq=19,
          resolve=lambda missing: [node(1)])
    with conn.cursor() as cur:
        cur.execute("UPDATE update_log SET dependencies_fetched = 3 WHERE sequence = 19")
    apply(conn, [way(10, [1], {"communication:amateur_radio:pota": "X"})], seq=19,
          resolve=lambda missing: [node(1)])
    assert row(conn, 19)["dependencies_fetched"] == 3


# --- attribution in the worker -------------------------------------------

def test_dequeue_credits_the_update_that_queued_the_object(conn):
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO update_log (sequence, observed_at)
               VALUES (700, now() - interval '2 hours'),
                      (701, now() - interval '1 hour')""")
        cur.execute(
            """INSERT INTO enrichment_queue (key, version, first_seen)
               VALUES ('node:42', 1, 700)""")
    conn.commit()

    from overpass_nextgen.worker import _dequeue
    _dequeue(conn, "node:42")
    conn.commit()

    assert row(conn, 700)["dependencies_fetched"] == 1
    assert row(conn, 701)["dependencies_fetched"] == 0, (
        "credited to the cursor position rather than the update that needed it")
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM enrichment_queue WHERE key = 'node:42'")
        assert cur.fetchone()[0] == 0


def test_dequeue_without_a_matching_update_row_is_harmless(conn):
    """A queue entry older than the table must not fail the resolution."""
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO enrichment_queue (key, version, first_seen)
               VALUES ('node:43', 1, 1)""")
    conn.commit()
    from overpass_nextgen.worker import _dequeue
    _dequeue(conn, "node:43")
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM enrichment_queue")
        assert cur.fetchone()[0] == 0


# --- the page -------------------------------------------------------------

@pytest.fixture()
def client(conn):
    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    conn.commit()
    return TestClient(create_app(DATABASE_URL))


def add_updates(conn, sequences, when="now()", new_entities=1):
    with conn.cursor() as cur:
        for seq in sequences:
            cur.execute(
                f"""INSERT INTO update_log
                      (sequence, observed_at, new_entities, dependencies_identified,
                       dependencies_present)
                    VALUES (%s, {when}, %s, 4, 1)
                    ON CONFLICT (sequence) DO NOTHING""",
                (seq, new_entities))
    conn.commit()


def test_updates_page_renders_the_period_table(client):
    r = client.get("/updates")
    assert r.status_code == 200
    body = r.text
    for label in ("Last 24 hours", "This week, since Monday", "Last week",
                  "This month", "Last month", "This year", "Last year"):
        assert label in body, label


def test_updates_page_counts_the_last_day(client, conn):
    add_updates(conn, [500, 501, 502])
    add_updates(conn, [400], when="now() - interval '10 days'")
    client.get("/updates")
    body = client.get("/updates").text
    # The 24-hour row is the first data row after the header.
    row_html = body.split("Last 24 hours", 1)[1].split("</tr>", 1)[0]
    assert "<td class=n>3" in row_html, row_html


def test_updates_page_lists_only_diffs_that_changed_something(client, conn):
    add_updates(conn, [600])                       # one with new entities
    add_updates(conn, [601], new_entities=0)       # touched nothing we hold
    body = client.get("/updates").text
    assert "600" in body
    assert "601" not in body


def test_a_dependency_update_appears_in_the_list(client, conn):
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO update_log
                 (sequence, observed_at, new_entities, updated_dependencies,
                  dependencies_identified, dependencies_present)
               VALUES (650, now(), 0, 1, 0, 0)""")
    conn.commit()
    assert "650" in client.get("/updates").text


def test_updates_page_paginates_at_twenty_five_newest_first(client, conn):
    add_updates(conn, list(range(1000, 1030)))
    first = client.get("/updates").text
    assert "1,029" in first and "1,005" in first
    assert "1,004" not in first
    assert "Page 1 of 2" in first

    second = client.get("/updates?page=2").text
    assert "1,004" in second and "1,000" in second
    assert "1,029" not in second


def test_updates_page_treats_junk_page_numbers_as_page_one(client, conn):
    add_updates(conn, [700, 701])
    for query in ("?page=abc", "?page=-3", "?page=0", "?page="):
        r = client.get("/updates" + query)
        assert r.status_code == 200, query
        assert "701" in r.text, query


def test_updates_page_explains_an_empty_log(client):
    body = client.get("/updates").text
    assert "No update has yet" in body


def test_updates_json_is_available(client, conn):
    add_updates(conn, [800, 801])
    payload = client.get("/api/updates.json").json()
    assert payload["total"] == 2
    assert [e["sequence"] for e in payload["entries"]] == [801, 800]
    assert len(payload["periods"]) == 7
    day = payload["periods"][0]
    assert day["label"] == "Last 24 hours"
    assert day["updates"] == 2
    assert day["with_new_entities"] == 2
