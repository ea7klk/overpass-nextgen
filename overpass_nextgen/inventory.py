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
    "overpass_request_log",
    "maintenance_log",
    "update_log",
    "database_sample",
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

        cur.execute(
            """SELECT ran_at, duration_ms, size_before, size_after, ok, error
                 FROM maintenance_log ORDER BY ran_at DESC LIMIT 1"""
        )
        compaction = cur.fetchone()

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
        "maintenance": ({
            "ran_at": compaction[0].isoformat() if compaction[0] else None,
            "duration_ms": int(compaction[1]),
            "size_before": int(compaction[2]) if compaction[2] is not None else None,
            "size_after": int(compaction[3]) if compaction[3] is not None else None,
            "ok": bool(compaction[4]),
            "error": compaction[5],
        } if compaction else None),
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


# --- growth over time -----------------------------------------------------

# A sample is one size lookup plus one count over every object table. Measured
# at 199 ms on the live database; cheap enough for the worker to take one every
# few minutes, far too expensive to take on a page view.
_SAMPLE_SQL = """
INSERT INTO database_sample (sampled_at, size_bytes, objects, source)
SELECT date_trunc('minute', now()),
       pg_database_size(current_database()),
       (SELECT count(*) FROM osm_node)
     + (SELECT count(*) FROM osm_way)
     + (SELECT count(*) FROM osm_relation),
       %s
 WHERE %s::int IS NULL
    OR NOT EXISTS (
         SELECT 1 FROM database_sample
          WHERE sampled_at > now() - (%s::int * interval '1 second'))
ON CONFLICT (sampled_at) DO NOTHING
RETURNING sampled_at
"""

RANGES = (("all", "All", None), ("30d", "30 days", 30), ("7d", "7 days", 7),
          ("24h", "24 hours", 1))


def record_sample(conn: psycopg.Connection, source: str,
                  min_interval_seconds: int | None = None) -> bool:
    """Write a sample, unless one was taken recently. Returns whether it wrote.

    ``min_interval_seconds`` is the throttle the worker uses: a caller running
    in a tight loop asks every few seconds and is told no most of the time,
    which costs one index probe. ``None`` records unconditionally -- that is
    what a bootstrap wants, since it has just produced a state worth recording
    exactly once.

    The timestamp is truncated to the minute so two callers in the same minute
    collide on the primary key rather than storing near-identical rows.
    """
    with conn.cursor() as cur:
        cur.execute(_SAMPLE_SQL, (source, min_interval_seconds, min_interval_seconds))
        return cur.fetchone() is not None


def _bucket(samples: list[dict], limit: int) -> list[dict]:
    """Thin the series to at most ``limit`` points, keeping both ends.

    The ends are not negotiable. The first sample is the bootstrap load -- the
    graph starts when the database did, and a thinning rule that dropped it
    would silently redraw the graph from whenever the worker first happened to
    sample. The last sample is "now".

    Between them, keep the most recent value in each time slot rather than the
    mean: between two samples the database only grew, so the newest value is the
    honest one to draw, and averaging would invent a size the database never had.
    """
    if len(samples) <= limit:
        return samples
    if limit <= 2:
        return [samples[0], samples[-1]]

    from datetime import datetime

    def parse(value: str) -> datetime:
        return datetime.fromisoformat(value)

    inner = samples[1:-1]
    slots = limit - 2
    first, last = parse(inner[0]["sampled_at"]), parse(inner[-1]["sampled_at"])
    span = (last - first).total_seconds()
    buckets: dict[int, dict] = {}
    for sample in inner:
        seen = (parse(sample["sampled_at"]) - first).total_seconds()
        index = int(seen / span * slots) if span else 0
        buckets[min(index, slots - 1)] = sample
    return [samples[0]] + [buckets[k] for k in sorted(buckets)] + [samples[-1]]


def growth_report(conn: psycopg.Connection, range_key: str = "all",
                  limit: int = 240) -> dict:
    """The samples to draw, restricted to a named range.

    The range is a label rather than a timestamp so the page can offer plain
    links instead of a date picker: `/database?range=7d` works with or without
    JavaScript, which is the same reason every other control on these pages is
    a link.
    """
    windows = {key: days for key, _label, days in RANGES}
    days = windows.get(range_key, None)
    with conn.cursor() as cur:
        if days is None:
            cur.execute(
                """SELECT sampled_at, size_bytes, objects, source
                     FROM database_sample ORDER BY sampled_at""")
        else:
            cur.execute(
                """SELECT sampled_at, size_bytes, objects, source
                     FROM database_sample
                    WHERE sampled_at >= now() - (%s * interval '1 day')
                    ORDER BY sampled_at""",
                (days,))
        rows = cur.fetchall()

    samples = [{"sampled_at": at.isoformat(), "size_bytes": int(size),
                "objects": int(objects), "source": source}
               for at, size, objects, source in rows]
    total = len(samples)
    kept = _bucket(samples, limit)
    return {
        "range": range_key if range_key in windows else "all",
        "ranges": [{"key": key, "label": label} for key, label, _ in RANGES],
        "samples": kept,
        "sampled": total,
        "shown": len(kept),
        "first": samples[0]["sampled_at"] if samples else None,
        "last": samples[-1]["sampled_at"] if samples else None,
    }
