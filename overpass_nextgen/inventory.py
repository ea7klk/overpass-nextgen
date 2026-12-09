"""What is waiting, and what is stored.

Two read-only reports, cheap enough to serve on demand from a web page.

The distinction that matters in the database report is ``retained``: a row
carrying the filter tag is an *entity* -- the thing the dataset exists to
answer questions about. A row present only because something refers to it is a
*dependency*. They are counted separately because they mean different things:
entities are the answer, dependencies are what giving it costs.

Keep these queries to aggregates over existing indexes. The sweep in
``collect.py`` is a different tool for a different occasion: it proves
invariants and costs seconds over six million rows, which is not something to
put behind a page refresh.
"""

from __future__ import annotations

import psycopg

KINDS = (("node", "osm_node"), ("way", "osm_way"), ("relation", "osm_relation"))

TABLES = (
    "osm_node",
    "osm_way",
    "osm_relation",
    "way_node",
    "relation_member",
    "replication_state",
    "enrichment_queue",
    "held_root",
    "request_log",
    "update_log",
)

# Boundaries are computed in UTC rather than in whatever timezone the session
# happens to have: "the current week" is a question about the reader's calendar,
# and a report that shifts by an hour when a connection option changes is worse
# than one that is explicit about the zone it uses.
_PERIODS_SQL = """
WITH clock AS (
    SELECT now() AS instant,
           date_trunc('week',  now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS week,
           date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS month,
           date_trunc('year',  now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS year
), periods AS (
    SELECT 1 AS ord, 'Last 24 hours' AS label,
           instant - interval '24 hours' AS started, NULL::timestamptz AS ended FROM clock
    UNION ALL SELECT 2, 'This week, since Monday', week, NULL FROM clock
    UNION ALL SELECT 3, 'Last week', week - interval '1 week', week FROM clock
    UNION ALL SELECT 4, 'This month', month, NULL FROM clock
    UNION ALL SELECT 5, 'Last month', month - interval '1 month', month FROM clock
    UNION ALL SELECT 6, 'This year', year, NULL FROM clock
    UNION ALL SELECT 7, 'Last year', year - interval '1 year', year FROM clock
)
SELECT p.ord, p.label,
       count(u.sequence)                                   AS updates,
       count(u.sequence) FILTER (WHERE u.new_entities > 0) AS with_new_entities,
       coalesce(sum(u.new_entities), 0)                    AS new_entities
  FROM periods p
  LEFT JOIN update_log u
         ON u.observed_at >= p.started
        AND (p.ended IS NULL OR u.observed_at < p.ended)
 GROUP BY p.ord, p.label
 ORDER BY p.ord
"""

# Newest first, and only the diffs that changed something we hold: a new
# radio-tagged entity, or an edit to an entity or dependency already stored.
# Everything else is planet-wide noise and is counted in the table above but not
# listed.
_UPDATES_SQL = """
SELECT sequence, observed_at, new_entities, updated_entities,
       updated_dependencies, dependencies_identified, dependencies_present,
       dependencies_fetched, count(*) OVER () AS matching
  FROM update_log
 WHERE new_entities > 0 OR updated_entities > 0 OR updated_dependencies > 0
 ORDER BY sequence DESC
 LIMIT %s OFFSET %s
"""


def queue_report(conn: psycopg.Connection) -> dict:
    """Everything outstanding, and enough context to tell stuck from waiting."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT key, version, first_seen, attempts, next_try_at, last_error
                 FROM enrichment_queue
                ORDER BY next_try_at, key"""
        )
        entries = [
            {
                "key": key,
                "version": int(version),
                "first_seen": int(first_seen),
                "attempts": int(attempts),
                "next_try_at": next_try_at.isoformat() if next_try_at else None,
                "last_error": last_error,
            }
            for key, version, first_seen, attempts, next_try_at, last_error in cur.fetchall()
        ]
        cur.execute(
            """SELECT count(*),
                      count(*) FILTER (WHERE next_try_at <= now()),
                      count(*) FILTER (WHERE attempts > 0),
                      min(first_seen)
                 FROM enrichment_queue"""
        )
        total, due_now, retrying, oldest = cur.fetchone()
        cur.execute(
            """SELECT key, since, attempts, last_error
                 FROM held_root ORDER BY since, key"""
        )
        held = [
            {"key": key, "since": int(since), "attempts": int(attempts),
             "last_error": last_error}
            for key, since, attempts, last_error in cur.fetchall()
        ]

    return {
        "entries": entries,
        "total": int(total),
        "due_now": int(due_now),
        "retrying": int(retrying),
        "oldest_first_seen": int(oldest) if oldest is not None else None,
        "held": held,
        "held_total": len(held),
    }


def database_report(conn: psycopg.Connection) -> dict:
    """Size, and what the size is spent on: entities and their dependencies."""
    entities: dict[str, int] = {}
    dependencies: dict[str, int] = {}
    with conn.cursor() as cur:
        for kind, table in KINDS:
            # One pass per table; ``retained`` is the only distinction needed.
            cur.execute(
                f"""SELECT count(*) FILTER (WHERE retained),
                           count(*) FILTER (WHERE NOT retained)
                      FROM {table}"""
            )
            held, needed = cur.fetchone()
            entities[kind] = int(held)
            dependencies[kind] = int(needed)

        cur.execute(
            """SELECT pg_database_size(current_database()),
                      pg_size_pretty(pg_database_size(current_database()))"""
        )
        size_bytes, size_pretty = cur.fetchone()

        cur.execute(
            """SELECT c.relname, pg_total_relation_size(c.oid)
                 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relname = ANY(%s)
                ORDER BY pg_total_relation_size(c.oid) DESC""",
            (list(TABLES),),
        )
        sizes = {name: int(nbytes) for name, nbytes in cur.fetchall()}

        cur.execute("SELECT sequence, timestamp FROM replication_state WHERE id")
        row = cur.fetchone()

    def pretty(n: int) -> str:
        value = float(n)
        for unit in ("bytes", "kB", "MB", "GB", "TB"):
            if value < 1024 or unit == "TB":
                return f"{value:.0f} {unit}" if unit == "bytes" else f"{value:.1f} {unit}"
            value /= 1024
        return f"{n} bytes"

    entities["total"] = sum(entities[k] for k, _ in KINDS)
    dependencies["total"] = sum(dependencies[k] for k, _ in KINDS)

    return {
        "size_bytes": int(size_bytes),
        "size_pretty": size_pretty,
        "entities": entities,
        "dependencies": dependencies,
        "objects_total": entities["total"] + dependencies["total"],
        "tables": [
            {"name": name, "size_bytes": nbytes, "size_pretty": pretty(nbytes)}
            for name, nbytes in sizes.items()
        ],
        "sequence": int(row[0]) if row else None,
        "timestamp": row[1].isoformat() if row and row[1] else None,
    }


def updates_report(conn: psycopg.Connection, page: int = 1,
                   per_page: int = 25) -> dict:
    """How many updates arrived, how many carried radio edits, and which.

    Two questions on one page because the second is the evidence for the first:
    a period that reports "6 updates with new entities" is only checkable if you
    can see the six.
    """
    page = max(1, int(page))
    with conn.cursor() as cur:
        cur.execute(_PERIODS_SQL)
        periods = [
            {"label": label, "updates": int(updates),
             "with_new_entities": int(with_new),
             "new_entities": int(entities)}
            for _ord, label, updates, with_new, entities in cur.fetchall()
        ]

        cur.execute(_UPDATES_SQL, (per_page, (page - 1) * per_page))
        rows = cur.fetchall()

    total = int(rows[0][8]) if rows else 0
    # The window count is only correct when the page is non-empty; an empty page
    # past the end would otherwise report zero rather than the real total, and
    # the pager would offer "page 1 of 1" on data it had just told you exists.
    if not rows:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT count(*) FROM update_log
                    WHERE new_entities > 0 OR updated_entities > 0
                       OR updated_dependencies > 0"""
            )
            total = int(cur.fetchone()[0])

    pages = max(1, -(-total // per_page))
    return {
        "periods": periods,
        "entries": [
            {"sequence": int(seq), "observed_at": observed.isoformat() if observed else None,
             "new_entities": int(new_entities), "updated_entities": int(updated),
             "updated_dependencies": int(updated_deps),
             "dependencies_identified": int(identified),
             "dependencies_present": int(present),
             "dependencies_fetched": int(fetched)}
            for (seq, observed, new_entities, updated, updated_deps,
                 identified, present, fetched, _matching) in rows
        ],
        "page": page,
        "pages": pages,
        "per_page": per_page,
        "total": total,
    }
