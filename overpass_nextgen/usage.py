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
        # Smallest gap between consecutive request starts. This is the number
        # that demonstrates the 10-second floor is real rather than aspirational.
        cur.execute(
            """SELECT min(gap) FROM (
                 SELECT extract(epoch FROM requested_at
                                 - lag(requested_at) OVER (ORDER BY requested_at)) AS gap
                 FROM request_log) g
               WHERE gap IS NOT NULL"""
        )
        min_gap = cur.fetchone()[0]

    by_endpoint: dict[str, dict] = {}
    by_outcome: dict[str, dict] = {}
    for endpoint, outcome, requests, nbytes in grouped:
        for bucket, key in ((by_endpoint, endpoint), (by_outcome, outcome)):
            entry = bucket.setdefault(key, {"requests": 0, "bytes": 0})
            entry["requests"] += int(requests)
            entry["bytes"] += int(nbytes)

    return {
        "first_request": first.isoformat() if first else None,
        "total": _window(conn, since_start),
        "last_24h": _window(conn, dt.timedelta(hours=24)),
        "last_7d": _window(conn, dt.timedelta(days=7)),
        "last_30d": _window(conn, dt.timedelta(days=30)),
        "by_endpoint": by_endpoint,
        "by_outcome": by_outcome,
        "min_gap_seconds": round(float(min_gap), 2) if min_gap is not None else None,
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
