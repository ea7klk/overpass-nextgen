"""Record and summarise outbound OSM API requests.

The OWG email promises "volume logging, so I can show you actual usage if you
ask". That makes this a commitment rather than a nice-to-have: every request
that reaches the API must leave a row, including failures, because a failed
request still consumes the service's capacity.
"""

from __future__ import annotations

import csv
import datetime as dt
import io

import psycopg

COLUMNS = ("requested_at", "endpoint", "status", "bytes", "duration_ms", "outcome")

# record() takes exactly the keys ApiClient reports, so the worker can splat the
# reporter's entry straight in. Renaming one side silently breaks the volume
# accounting the OWG email promises, and the worker swallows the TypeError.


def record(
    conn: psycopg.Connection,
    *,
    endpoint: str,
    status: int,
    nbytes: int,
    duration_ms: int,
    outcome: str,
    when: dt.datetime | None = None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO request_log
                 (requested_at, endpoint, status, bytes, duration_ms, outcome)
               VALUES (coalesce(%s, now()), %s, %s, %s, %s, %s)""",
            (when, endpoint, status, nbytes, duration_ms, outcome),
        )


def _window(conn, since: dt.timedelta | None) -> dict:
    clause = "" if since is None else "WHERE requested_at >= now() - %s"
    params = () if since is None else (since,)
    with conn.cursor() as cur:
        cur.execute(
            f"""SELECT count(*), coalesce(sum(bytes), 0), coalesce(sum(duration_ms), 0)
                FROM request_log {clause}""",
            params,
        )
        requests, nbytes, duration = cur.fetchone()
    return {
        "requests": int(requests),
        "bytes": int(nbytes),
        "mean_duration_ms": round(duration / requests, 1) if requests else None,
    }


# The minimum gap promised to OSM (the lower bound of the randomized 1-4
# minute spacing). Small gaps are measured against this, and the tolerance
# exists because a scheduler can deliver a sleeping process a moment early.
FLOOR_SECONDS = 60.0
FLOOR_TOLERANCE = 0.5
RECENT = dt.timedelta(hours=24)


def last_breach(conn: psycopg.Connection) -> dt.datetime | None:
    """When the most recent gap below the floor ended, if there ever was one."""
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH o AS (
              SELECT requested_at,
                     extract(epoch FROM requested_at
                             - lag(requested_at) OVER (ORDER BY requested_at)) AS gap
              FROM request_log
            )
            SELECT max(requested_at) FROM o WHERE gap < %s
            """,
            (FLOOR_SECONDS - FLOOR_TOLERANCE,),
        )
        row = cur.fetchone()
    return row[0] if row else None


def gap_stats(conn: psycopg.Connection, since: dt.timedelta | None = None,
              after: dt.datetime | None = None) -> dict:
    """Gaps between consecutive request starts, over a window or all time.

    ``requested_at`` is the moment a request was made, so these are the gaps
    the floor is about. A window's first row has no in-window predecessor; that
    boundary gap is not counted rather than guessed at.
    """
    if after is not None:
        clause, params = "WHERE requested_at > %s", (after,)
    elif since is not None:
        clause, params = "WHERE requested_at >= now() - %s", (since,)
    else:
        clause, params = "", ()
    with conn.cursor() as cur:
        cur.execute(
            f"""
            WITH ordered AS (
              SELECT requested_at,
                     extract(epoch FROM requested_at
                             - lag(requested_at) OVER (ORDER BY requested_at)) AS gap
              FROM request_log {clause}
            )
            SELECT min(gap),
                   count(*) FILTER (WHERE gap < %s),
                   max(requested_at) FILTER (WHERE gap < %s)
            FROM ordered
            WHERE gap IS NOT NULL
            """,
            params + (FLOOR_SECONDS - FLOOR_TOLERANCE, FLOOR_SECONDS - FLOOR_TOLERANCE),
        )
        least, violations, last = cur.fetchone()
    return {
        "min_gap": float(least) if least is not None else None,
        "violations": int(violations or 0),
        "last_violation": last.isoformat() if last is not None else None,
    }


def summary(conn: psycopg.Connection) -> dict:
    since_start = None
    with conn.cursor() as cur:
        cur.execute("SELECT min(requested_at) FROM request_log")
        first = cur.fetchone()[0]
        cur.execute(
            """SELECT endpoint, outcome, count(*), coalesce(sum(bytes), 0)
               FROM request_log GROUP BY endpoint, outcome"""
        )
        grouped = cur.fetchall()

    by_endpoint: dict[str, dict] = {}
    by_outcome: dict[str, dict] = {}
    for endpoint, outcome, requests, nbytes in grouped:
        for bucket, key in ((by_endpoint, endpoint), (by_outcome, outcome)):
            entry = bucket.setdefault(key, {"requests": 0, "bytes": 0})
            entry["requests"] += int(requests)
            entry["bytes"] += int(nbytes)

    # Two questions, deliberately kept apart. All time answers "has the floor
    # ever been broken"; the recent window answers "is it holding now". The
    # breaches are real and stay visible; the verdict is about the present.
    all_time = gap_stats(conn)
    recent = gap_stats(conn, RECENT)
    # Three windows, three questions: is it holding right now, did it hold
    # today, and has it ever been broken. Collapsing them into one number lets
    # a stale breach stand in for current behaviour, or lets a recent fix erase
    # the record of a real one.
    gaps = {
        "last_hour": gap_stats(conn, dt.timedelta(hours=1)),
        "last_24h": recent,
        "all_time": all_time,
    }
    # The window an operator actually wants after a fix: everything since the
    # last gap below the floor. It is derived from the data rather than from a
    # deploy timestamp, so it cannot be reset by a restart, and it can never
    # hide a breach -- the breach is what defines where the window starts.
    breach = last_breach(conn)
    if breach is not None:
        gaps["since_last_breach"] = gap_stats(conn, after=breach)
        gaps["since_last_breach"]["after"] = breach.isoformat()

    return {
        "floor_seconds": FLOOR_SECONDS,
        "first_request": first.isoformat() if first else None,
        "total": _window(conn, since_start),
        "last_24h": _window(conn, dt.timedelta(hours=24)),
        "last_7d": _window(conn, dt.timedelta(days=7)),
        "last_30d": _window(conn, dt.timedelta(days=30)),
        "by_endpoint": by_endpoint,
        "by_outcome": by_outcome,
        "min_gap_seconds": round(all_time["min_gap"], 2) if all_time["min_gap"] is not None else None,
        "floor_violations": all_time["violations"],
        "last_violation": all_time["last_violation"],
        "gaps": gaps,
        "min_gap_recent_seconds": round(recent["min_gap"], 2) if recent["min_gap"] is not None else None,
        "recent_violations": recent["violations"],
    }


def daily(conn: psycopg.Connection, days: int = 30) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            """SELECT date_trunc('day', requested_at)::date AS day,
                      count(*), coalesce(sum(bytes), 0)
               FROM request_log
               WHERE requested_at >= now() - (%s || ' days')::interval
               GROUP BY 1 ORDER BY 1""",
            (days,),
        )
        return [
            {"day": str(row[0]), "requests": int(row[1]), "bytes": int(row[2])}
            for row in cur.fetchall()
        ]


def recent(conn: psycopg.Connection, limit: int = 100) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            """SELECT requested_at, endpoint, status, bytes, duration_ms, outcome
               FROM request_log ORDER BY requested_at DESC LIMIT %s""",
            (limit,),
        )
        return [
            {
                "timestamp": row[0].strftime("%Y-%m-%dT%H:%M:%SZ"),
                "endpoint": row[1],
                "status": row[2],
                "bytes": row[3],
                "duration_ms": row[4],
                "outcome": row[5],
            }
            for row in cur.fetchall()
        ]


def as_csv(rows: list[dict]) -> str:
    """Plain CSV, because the evidence has to survive being pasted into an email."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(("timestamp", "endpoint", "status", "bytes", "duration_ms", "outcome"))
    for row in rows:
        writer.writerow(
            (row["timestamp"], row["endpoint"], row["status"],
             row["bytes"], row["duration_ms"], row["outcome"])
        )
    return buffer.getvalue()
