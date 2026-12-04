"""The two questions an operator asks: what is waiting, and what is stored?

Both reports are read-only aggregates over tables that already exist. The
distinction that matters on the database page is ``retained``: a row carrying
the filter tag is an *entity*; a row present only because something refers to it
is a *dependency*. They are counted separately because they mean different
things -- entities are the answer, dependencies are the cost of giving it.
"""
import pytest

from tests.conftest import requires_db

pytestmark = requires_db


def _queue(conn, key, *, version=1, first_seen=100, attempts=0, next_try_at="now()",
           last_error=None):
    with conn.cursor() as cur:
        cur.execute(
            f"""INSERT INTO enrichment_queue
                (key, version, first_seen, attempts, next_try_at, last_error)
                VALUES (%s, %s, %s, %s, {next_try_at}, %s)""",
            (key, version, first_seen, attempts, last_error),
        )
    conn.commit()


# --- queue ---------------------------------------------------------------

def test_queue_report_lists_every_entry(conn):
    from overpass_nextgen.inventory import queue_report

    _queue(conn, "relation:60")
    _queue(conn, "way:10")
    _queue(conn, "node:1")

    report = queue_report(conn)
    assert report["total"] == 3
    assert {e["key"] for e in report["entries"]} == {"node:1", "relation:60", "way:10"}
    # ordered by when each will next be attempted
    times = [e["next_try_at"] for e in report["entries"]]
    assert times == sorted(times)


def test_queue_report_separates_due_from_waiting(conn):
    """A backed-off entry is not stuck; the page must not suggest it is."""
    from overpass_nextgen.inventory import queue_report

    _queue(conn, "relation:1")
    _queue(conn, "relation:2", attempts=3,
           next_try_at="now() + interval '20 minutes'", last_error="ResolveError: 429")

    report = queue_report(conn)
    assert report["total"] == 2
    assert report["due_now"] == 1
    assert report["retrying"] == 1
    retrying = [e for e in report["entries"] if e["attempts"]]
    assert retrying[0]["last_error"] == "ResolveError: 429"


def test_queue_report_handles_an_empty_queue(conn):
    from overpass_nextgen.inventory import queue_report

    report = queue_report(conn)
    assert report["total"] == 0
    assert report["entries"] == []
    assert report["due_now"] == 0
    assert report["oldest_first_seen"] is None


def test_queue_report_includes_held_roots(conn):
    """Held roots are outstanding work that is not in the queue."""
    from overpass_nextgen.inventory import queue_report

    with conn.cursor() as cur:
        cur.execute("INSERT INTO held_root (key, since, attempts, last_error)"
                    " VALUES ('relation:9', 12345, 2, 'boom')")
    conn.commit()

    report = queue_report(conn)
    assert report["held_total"] == 1
    assert report["held"][0]["key"] == "relation:9"
    assert report["held"][0]["attempts"] == 2


# --- database ------------------------------------------------------------

def test_database_report_counts_entities_and_dependencies_separately(conn):
    from overpass_nextgen.inventory import database_report

    with conn.cursor() as cur:
        cur.execute("""INSERT INTO osm_node (id, lat, lon, retained) VALUES
                       (1, 50.0, 7.0, false),
                       (2, 50.1, 7.1, false),
                       (3, 50.2, 7.2, true)""")
        cur.execute("""INSERT INTO osm_way (id, retained, node_count) VALUES
                       (10, true, 2),
                       (11, false, 1)""")
        cur.execute("INSERT INTO osm_relation (id, retained, member_count) VALUES (20, true, 1)")
    conn.commit()

    report = database_report(conn)
    assert report["entities"] == {"node": 1, "way": 1, "relation": 1, "total": 3}
    assert report["dependencies"] == {"node": 2, "way": 1, "relation": 0, "total": 3}
    assert report["objects_total"] == 6


def test_database_report_reports_a_real_size(conn):
    from overpass_nextgen.inventory import database_report

    report = database_report(conn)
    assert report["size_bytes"] > 0
    assert report["size_pretty"].endswith(("kB", "MB", "GB", "TB", "bytes"))


def test_database_report_survives_an_empty_database(conn):
    from overpass_nextgen.inventory import database_report

    report = database_report(conn)
    assert report["entities"]["total"] == 0
    assert report["dependencies"]["total"] == 0
    assert report["objects_total"] == 0


def test_database_report_includes_table_sizes(conn):
    from overpass_nextgen.inventory import database_report

    report = database_report(conn)
    names = {t["name"] for t in report["tables"]}
    assert {"osm_node", "osm_way", "osm_relation"} <= names
    assert all(t["size_bytes"] >= 0 for t in report["tables"])
