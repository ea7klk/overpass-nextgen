"""The two loops: ingest diffs, and drain the enrichment queue.

They are separate because of the 10-second request floor. Resolving inside the
ingest transaction would hold it open for tens of seconds, block autovacuum and
stall the cursor behind a third party's latency.

The cursor may therefore advance past a diff whose roots are still queued: the
queue row is the durable record of outstanding work, which is equivalent to a
cursor for the no-data-loss guarantee.
"""

from __future__ import annotations

import argparse
import logging
import time
from dataclasses import dataclass
from pathlib import Path

import psycopg

from .config import Config, load_config
from .db import apply_schema, connect, get_state
from .inventory import record_sample
from .fetch import FeedError, fetch_diff, fetch_state, latest_sequence
from .limiter import DatabaseLimiter
from .parse import parse_diff
from .resolve import ApiClient, resolver_for
from .usage import record as record_request
from .writer import apply_diff, hold, rebuild_geometry, rebuild_relation_geometry

LOG = logging.getLogger("overpass_nextgen")


@dataclass
class Outcome:
    sequence: int
    applied: list[str]
    queued: list[str]
    held: list[str]


def ingest_once(conn: psycopg.Connection, config: Config, state_dir: Path,
                resolver=None) -> Outcome | None:
    """Fetch and apply the next diff. Returns None when already current."""
    state = get_state(conn)
    if state is None:
        raise RuntimeError("no replication state; run bootstrap first")
    sequence = state[0] + 1
    try:
        remote = fetch_state(config.minute_base_url, sequence)
    except FeedError:
        return None                      # feed has not published it yet
    path = fetch_diff(config.minute_base_url, sequence,
                      state_dir / "diffs" / f"{sequence:09d}.osc")
    objects = parse_diff(path)
    result = apply_diff(conn, config.tag_key_prefix, objects, sequence,
                        remote.timestamp, resolve=resolver)
    path.unlink(missing_ok=True)         # applied; no need to keep the raw diff
    return Outcome(sequence, result.applied, result.queued, result.held)


def claim(conn: psycopg.Connection) -> tuple[str, int] | None:
    now = time.time()
    with conn.cursor() as cur:
        cur.execute(
            """SELECT key, version FROM enrichment_queue
               WHERE next_try_at <= now() ORDER BY next_try_at LIMIT 1"""
        )
        row = cur.fetchone()
    return (row[0], int(row[1])) if row else None


def resolve_one(conn: psycopg.Connection, config: Config, key: str, version: int,
                client: ApiClient) -> bool:
    """Resolve one queued root. Returns True when the queue entry is finished."""
    kind, _, raw_id = key.partition(":")
    object_id = int(raw_id)
    with conn.cursor() as cur:
        cur.execute("SELECT 1")          # ensure the session is live
    # No stale-version shortcut. A newer row is not evidence the object is
    # complete: diffs update relations without restoring a member that went
    # missing, so the object stays short of its own member_count and skipping
    # the fetch leaves it unmeasurable for good. The fetch is one request.
    try:
        # One call, one object and its immediate members. Anything still
        # missing is queued by the writer and fetched in its own call, so the
        # cascade costs one request per genuinely missing object. Expanding the
        # whole closure here instead is not viable: a hiking superroute reaches
        # thousands of ways and tens of thousands of nodes, which at one request
        # per ten seconds is hours per root.
        objects = client.full(kind, object_id)
    except Exception as exc:             # transient
        _backoff(conn, key, exc); conn.commit()
        return False
    result = apply_diff(conn, config.tag_key_prefix, objects, _sequence(conn),
                        _timestamp(conn), resolve=None, target=key)
    if key in result.queued:
        # apply_diff could not write it and has queued it again. Deleting the
        # row here would erase that fresh entry and abandon the work silently,
        # but committing it untouched is just as wrong: claim() would hand the
        # same key back on the next iteration, and the object would be re-fetched
        # every ten seconds for as long as it stays unsatisfiable. It has to
        # wait, and the wait has to grow.
        _backoff(conn, key, f"incomplete after resolution: {', '.join(result.queued)}")
        conn.commit()
        LOG.info("still incomplete %s: %s", key, result.queued)
        return False
    _dequeue(conn, key); conn.commit()
    LOG.info("resolved %s: applied=%s", key, result.applied)
    return True


def _current_version(conn, kind: str, object_id: int) -> int | None:
    table = {"node": "osm_node", "way": "osm_way", "relation": "osm_relation"}[kind]
    with conn.cursor() as cur:
        cur.execute(f"SELECT version FROM {table} WHERE id = %s", (object_id,))
        row = cur.fetchone()
    return int(row[0]) if row and row[0] is not None else None


def _dequeue(conn, key: str) -> None:
    """Remove the queue entry, and credit the update that first needed it.

    One dequeued key is one dependency actually fetched. It is attributed to the
    sequence whose diff queued it -- ``first_seen`` -- not to whatever the cursor
    has reached by the time the resolver got round to it. Those are different
    questions, and only the first one answers "what did this update cost?".

    The update log row may not exist (a queue entry older than the table), in
    which case the UPDATE matches nothing and says nothing. That is the right
    outcome: inventing a row would claim an update we have no record of.
    """
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE update_log
                  SET dependencies_fetched = dependencies_fetched + 1
                WHERE sequence = (SELECT first_seen FROM enrichment_queue
                                   WHERE key = %s)""",
            (key,),
        )
        cur.execute("DELETE FROM enrichment_queue WHERE key = %s", (key,))


def _backoff(conn, key: str, reason: Exception | str) -> None:
    """Count the attempt and put the entry off for a while.

    Quadratic at first, capped at an hour: a transient 429 clears in one or two
    tries, while an object that is genuinely unsatisfiable costs one request an
    hour instead of one every ten seconds.
    """
    message = (reason if isinstance(reason, str)
               else f"{type(reason).__name__}: {reason}")
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE enrichment_queue
               SET attempts = attempts + 1,
                   next_try_at = now() + (least(3600, 15 * (attempts + 1))) * interval '1 second',
                   last_error = %s
               WHERE key = %s""",
            (message[:500], key),
        )


def _sequence(conn) -> int:
    return get_state(conn)[0]


def _timestamp(conn) -> str:
    return get_state(conn)[1].strftime("%Y-%m-%dT%H:%M:%SZ")


def run(mode: str | None, config_path: Path, once: bool = False) -> int:
    import os
    # Ingest is the default since 2026-12-14: the OSM Foundation refused the
    # read-only API, so `resolve`/`all` (which call it) must never be the
    # accidental default. Dependencies are resolved from the planet PBF by
    # the overpass-next-planet job (planetter.py); docs/policy-compliance.md.
    mode = mode or os.environ.get("WORKER_MODE", "ingest")
    if mode not in ("ingest", "resolve", "all"):
        raise ValueError(f"WORKER_MODE must be ingest, resolve or all, got {mode!r}")
    if os.environ.get("WORKER_ENABLED", "1") != "1" and not once:
        # Sleep rather than exit: an exiting container restarts forever and
        # shows as CrashLoopBackOff, which hides the real state from operators.
        LOG.info("WORKER_ENABLED is not 1; idling")
        while True:
            time.sleep(3600)
    config = load_config(config_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    conn = connect(config.database_url)
    apply_schema(conn)
    # Not SpacedLimiter: that only orders callers inside this process, and the
    # floor is a promise to OSM that must survive a second worker, a repair job,
    # or anything else running at the same time. The slot is the database row
    # every caller already shares, on its own connection so claiming a slot
    # cannot commit this process's in-flight work.
    limiter = DatabaseLimiter(lambda: connect(config.database_url),
                              config.request_interval_seconds)
    def on_request(entry: dict) -> None:
        """Persist usage. The OWG email promises this volume is reportable."""
        try:
            record_request(conn, **entry)
            conn.commit()
        except Exception:  # a logging failure must never stop enrichment
            LOG.exception("could not record request usage")
            conn.rollback()

    client = ApiClient(
        base_url=config.osm_api_base,
        user_agent=config.osm_api_user_agent,
        referer=config.osm_api_referer,
        limiter=limiter,
        max_connections=config.osm_api_max_connections,
        batch_size=config.osm_api_batch_size,
        timeout=config.http_timeout_seconds,
        on_request=on_request,
    )
    try:
        while True:
            # Recorded before the work, not after: a loop that blocks on a slow
            # diff would otherwise leave a gap in the graph exactly when
            # something interesting is happening. Throttled inside the helper,
            # so this costs one index probe per pass.
            try:
                # The statement runs whether or not it inserts, so it opens a
                # transaction either way; commit unconditionally rather than
                # leaving the session idle-in-transaction when throttled.
                record_sample(conn, "worker", min_interval_seconds=300)
                conn.commit()
            except Exception:  # a chart is never a reason to stop ingesting
                conn.rollback()
                LOG.exception("could not record a size sample")

            did_work = False
            if mode in ("ingest", "all"):
                try:
                    while ingest_once(conn, config, config.state_dir) is not None:
                        did_work = True
                except FeedError as exc:
                    LOG.warning("feed unavailable: %s", exc)
            if mode in ("resolve", "all"):
                item = claim(conn)
                if item:
                    did_work = True
                    resolve_one(conn, config, item[0], item[1], client)
            if once and not did_work:
                return 0
            if not did_work:
                time.sleep(5 if mode == "all" else 30)
            if once:
                return 0
    finally:
        limiter.close()
        conn.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--mode", default=None, choices=("ingest", "resolve", "all"),
                        help="defaults to $WORKER_MODE, then 'ingest'; resolve/all "
                             "drive the retired OSM API resolver and are not for deployment")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    return run(args.mode, args.config, once=args.once)


if __name__ == "__main__":
    raise SystemExit(main())
