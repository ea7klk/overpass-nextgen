"""Record and summarise outbound requests to the public Overpass instance.

This is the current usage log; ``usage.py`` keeps the immutable history of the
retired OSM API requests shown on the Usage (old) page. Every attempt — success,
retry, 429, timeout, remark — is recorded because the volume is the evidence we
promised to show.
"""

from __future__ import annotations

import csv
import datetime as dt
import io

import psycopg

COLUMNS = ("requested_at", "endpoint", "target", "attempt", "status",
           "bytes", "duration_ms", "outcome")

# Minimum gap promised between successful Overpass requests (the lower bound of
# the 60-240 s random window). Retries can be closer together; only outcome='ok'
# rows count for the successful-request floor.
FLOOR_SECONDS = 60.0
FLOOR_TOLERANCE = 0.5
RECENT = dt.timedelta(hours=24)


def record(
    conn: psycopg.Connection,
    *,
    endpoint: str,
    target: str | None,
    attempt: int,
    status: int,
    nbytes: int,
    duration_ms: int,
    outcome: str,
    when: dt.datetime | None = None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO overpass_request_log
                 (requested_at, endpoint, target, attempt, status, bytes,
                  duration_ms, outcome)
               VALUES (coalesce(%s, now()), %s, %s, %s, %s, %s, %s, %s)""",
            (when, endpoint, target, int(attempt), int(status), int(nbytes),
             int(duration_ms), outcome),
        )


def _window(conn, since: dt.timedelta | None) -> dict:
    clause = "" if since is None else "WHERE requested_at >= now() - %s"
    params = () if since is None else (since,)
    with conn.cursor() as cur:
        cur.execute(
            f"""SELECT count(*), coalesce(sum(bytes), 0), coalesce(sum(duration_ms), 0),
                       count(*) FILTER (WHERE outcome = 'ok'),
                       count(*) FILTER (WHERE attempt > 1)
                  FROM overpass_request_log {clause}""",
            params,
        )
        requests, nbytes, duration, ok, retries = cur.fetchone()
    return {
        "requests": int(requests),
        "ok": int(ok),
        "retries": int(retries),
        "bytes": int(nbytes),
        "mean_duration_ms": round(duration / requests, 1) if requests else None,
    }


def _gap_stats(conn, since: dt.timedelta | None = None,
               after: dt.datetime | None = None) -> dict:
    """Gaps between consecutive successful (outcome='ok') request starts."""
    if after is not None:
        clause, params = "WHERE outcome = 'ok' AND requested_at > %s", (after,)
    elif since is not None:
        clause, params = ("WHERE outcome = 'ok' AND requested_at >= now() - %s",
                          (since,))
    else:
        clause, params = "WHERE outcome = 'ok'", ()
    with conn.cursor() as cur:
        cur.execute(
            f"""
            WITH ordered AS (
              SELECT requested_at,
                     extract(epoch FROM requested_at
                             - lag(requested_at) OVER (ORDER BY requested_at)) AS gap
              FROM overpass_request_log {clause}
            )
            SELECT min(gap),
                   count(*) FILTER (WHERE gap < %s),
                   max(requested_at) FILTER (WHERE gap < %s)
              FROM ordered
             WHERE gap IS NOT NULL
            """,
            params + (FLOOR_SECONDS - FLOOR_TOLERANCE,
                      FLOOR_SECONDS - FLOOR_TOLERANCE),
        )
        least, violations, last = cur.fetchone()
    return {
        "min_gap": float(least) if least is not None else None,
        "violations": int(violations or 0),
        "last_violation": last.isoformat() if last is not None else None,
    }


def last_breach(conn: psycopg.Connection) -> dt.datetime | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH o AS (
              SELECT requested_at,
                     extract(epoch FROM requested_at
                             - lag(requested_at) OVER (ORDER BY requested_at)) AS gap
              FROM overpass_request_log WHERE outcome = 'ok'
            )
            SELECT max(requested_at) FROM o WHERE gap < %s
            """,
            (FLOOR_SECONDS - FLOOR_TOLERANCE,),
        )
        row = cur.fetchone()
    return row[0] if row else None


def summary(conn: psycopg.Connection) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT min(requested_at) FROM overpass_request_log")
        first = cur.fetchone()[0]
        cur.execute(
            """SELECT endpoint, outcome, count(*), coalesce(sum(bytes), 0)
                 FROM overpass_request_log GROUP BY endpoint, outcome"""
        )
        grouped = cur.fetchall()
        cur.execute("SELECT count(*) FROM overpass_request_log WHERE attempt > 1")
        retries = int(cur.fetchone()[0])

    by_endpoint: dict[str, dict] = {}
    by_outcome: dict[str, dict] = {}
    for endpoint, outcome, requests, nbytes in grouped:
        for bucket, key in ((by_endpoint, endpoint), (by_outcome, outcome)):
            entry = bucket.setdefault(key, {"requests": 0, "bytes": 0})
            entry["requests"] += int(requests)
            entry["bytes"] += int(nbytes)

    all_time = _gap_stats(conn)
    recent = _gap_stats(conn, RECENT)
    gaps = {
        "last_hour": _gap_stats(conn, dt.timedelta(hours=1)),
        "last_24h": recent,
        "all_time": all_time,
    }
    breach = last_breach(conn)
    if breach is not None:
        gaps["since_last_breach"] = _gap_stats(conn, after=breach)
        gaps["since_last_breach"]["after"] = breach.isoformat()

    return {
        "floor_seconds": FLOOR_SECONDS,
        "first_request": first.isoformat() if first else None,
        "retries": retries,
        "total": _window(conn, None),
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
                      count(*), coalesce(sum(bytes), 0),
                      count(*) FILTER (WHERE outcome <> 'ok')
                 FROM overpass_request_log
                WHERE requested_at >= now() - (%s || ' days')::interval
                GROUP BY 1 ORDER BY 1""",
            (days,),
        )
        return [
            {"day": str(row[0]), "requests": int(row[1]), "bytes": int(row[2]),
             "failures": int(row[3])}
            for row in cur.fetchall()
        ]


def recent(conn: psycopg.Connection, limit: int = 100) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            """SELECT requested_at, endpoint, target, attempt, status, bytes,
                      duration_ms, outcome
                 FROM overpass_request_log
                ORDER BY requested_at DESC LIMIT %s""",
            (limit,),
        )
        return [
            {
                "timestamp": row[0].strftime("%Y-%m-%dT%H:%M:%SZ"),
                "endpoint": row[1],
                "target": row[2],
                "attempt": row[3],
                "status": row[4],
                "bytes": row[5],
                "duration_ms": row[6],
                "outcome": row[7],
            }
            for row in cur.fetchall()
        ]


def as_csv(rows: list[dict]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(("timestamp", "endpoint", "target", "attempt", "status",
                     "bytes", "duration_ms", "outcome"))
    for row in rows:
        writer.writerow((row["timestamp"], row["endpoint"], row["target"],
                         row["attempt"], row["status"], row["bytes"],
                         row["duration_ms"], row["outcome"]))
    return buffer.getvalue()
