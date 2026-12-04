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
)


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
