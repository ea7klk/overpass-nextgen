"""The two loops: ingest diffs, and drain the enrichment queue.

They are separate because a lookup can wait a long time behind Overpass retry
backoff. Resolving inside the ingest transaction would hold it open for
minutes, block autovacuum and stall the cursor behind a third party's latency.

The cursor may therefore advance past a diff whose roots are still queued: the
queue row is the durable record of outstanding work, which is equivalent to a
cursor for the no-data-loss guarantee.

Queue discipline (owner's rules, 2026-12-15):

* one queued object per Overpass request;
* successful requests are separated by a random 60-240 s gap;
* a failed request is retried after 15 s, doubling, with +/-10 s jitter (first
  retry as low as 5 s);
* at most one request is in flight across all processes (``SingleFlight``);
* each resolved target is applied in its own transaction, and missing direct
  members are enqueued for separate requests.
"""

from __future__ import annotations

import argparse
import logging
import time
from dataclasses import dataclass
from pathlib import Path

import psycopg

from .backoff import retry_delay
from .config import Config, load_config
from .db import apply_schema, connect, get_state
from .fetch import FeedError, fetch_diff, fetch_state
from .inventory import record_sample
from .limiter import DatabaseLimiter, SingleFlight
from .parse import parse_diff
from .resolve import OverpassClient, OverpassError
from .overpass_usage import record as record_overpass_request
from .writer import apply_diff

LOG = logging.getLogger("overpass_nextgen")


@dataclass
class Outcome:
    sequence: int
    applied: list[str]
    queued: list[str]
    held: list[str]


@dataclass(frozen=True)
class QueueItem:
    key: str
    version: int
    first_seen: int
    attempts: int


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


def claim(conn: psycopg.Connection) -> QueueItem | None:
    """The next due queue item: retries first, then dependencies before parents.

    Only rows whose ``next_try_at`` has arrived are returned. The caller checks
    the successful-request spacing slot before asking, so this does not need a
    separate "normal vs retry" flag.
    """
    with conn.cursor() as cur:
        cur.execute(
            """SELECT key, version, first_seen, attempts
                 FROM enrichment_queue
                WHERE next_try_at <= now()
                ORDER BY (attempts = 0), next_try_at,
                         CASE WHEN key LIKE 'node:%' THEN 0
                              WHEN key LIKE 'way:%' THEN 1
                              ELSE 2 END,
                         key
                LIMIT 1"""
        )
        row = cur.fetchone()
    if row is None:
        return None
    return QueueItem(key=row[0], version=int(row[1]), first_seen=int(row[2]),
                     attempts=int(row[3]))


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
    has reached by the time the resolver got round to it. Dependencies found
    while resolving a parent inherit the parent's ``first_seen``, so the cost
    stays on the update that started the chain.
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


def _schedule_retry(conn, key: str, attempts: int, delay_seconds: float,
                    reason: str) -> None:
    """Record a failed attempt and put the entry off for the retry delay."""
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE enrichment_queue
                  SET attempts = %s,
                      next_try_at = now() + make_interval(secs => %s),
                      last_error = %s
                WHERE key = %s""",
            (attempts, float(delay_seconds), reason[:500], key),
        )


def _backoff(conn, key: str, reason: Exception | str) -> None:
    """Backoff helper kept for the unscheduled planet-PBF fallback code.

    It follows the same schedule as the Overpass resolver: 15 s doubling with
    +/-10 s jitter. The live queue path uses ``_schedule_retry`` directly.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT attempts FROM enrichment_queue WHERE key = %s", (key,))
        row = cur.fetchone()
    attempts = (int(row[0]) if row and row[0] is not None else 0) + 1
    delay = retry_delay(attempts)
    _schedule_retry(conn, key, attempts, delay,
                    reason if isinstance(reason, str) else f"{type(reason).__name__}: {reason}")


def _requeue_incomplete(conn, key: str, reason: str, wait_seconds: float) -> None:
    """Make an incomplete target wait while its newly queued children run.

    The transport succeeded, so this is not a retry and does not consume the
    retry schedule; ``attempts`` resets to zero so it becomes an ordinary
    request once its dependencies are present.
    """
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE enrichment_queue
                  SET attempts = 0,
                      next_try_at = now() + make_interval(secs => %s),
                      last_error = %s
                WHERE key = %s""",
            (float(wait_seconds), reason[:500], key),
        )


def resolve_one(conn: psycopg.Connection, config: Config, item: QueueItem | str,
                version: int | None, client: OverpassClient,
                limiter: DatabaseLimiter, *, rng=None) -> bool:
    """Resolve one queued key in one request. Returns True when it is finished.

    Accepts the ``(key, version)`` positional form for tests and older callers,
    or a full :class:`QueueItem` carrying ``first_seen`` and ``attempts``.
    """
    if isinstance(item, QueueItem):
        queued = item
    else:
        queued = QueueItem(key=str(item), version=int(version or 0),
                           first_seen=int(version or 0), attempts=0)
    kind, _, raw_id = queued.key.partition(":")
    object_id = int(raw_id)
    attempt_no = queued.attempts + 1

    try:
        objects = client.fetch_one(kind, object_id, target=queued.key,
                                   attempt=attempt_no)
    except OverpassError as exc:
        delay = retry_delay(attempt_no,
                            initial=config.retry_initial_seconds,
                            maximum=config.retry_max_seconds,
                            jitter=config.retry_jitter_seconds,
                            rng=rng, retry_after=exc.retry_after)
        _schedule_retry(conn, queued.key, attempt_no, delay, str(exc))
        conn.commit()
        LOG.info("overpass retry for %s in %.0fs (attempt %d): %s",
                 queued.key, delay, attempt_no, exc)
        return False

    # A valid Overpass answer: the successful-request spacing clock starts now,
    # whether or not the answer lets us write the target.
    limiter.note_success()

    target = next((o for o in objects if o.key == queued.key), None)
    if target is None:
        delay = retry_delay(attempt_no,
                            initial=config.retry_initial_seconds,
                            maximum=config.retry_max_seconds,
                            jitter=config.retry_jitter_seconds, rng=rng)
        _schedule_retry(conn, queued.key, attempt_no, delay,
                        "not found in Overpass response")
        conn.commit()
        LOG.info("not in Overpass: %s; retry in %.0fs", queued.key, delay)
        return False

    db_version = _current_version(conn, kind, object_id)
    if target.version < queued.version or (db_version is not None and target.version < db_version):
        delay = retry_delay(attempt_no,
                            initial=config.retry_initial_seconds,
                            maximum=config.retry_max_seconds,
                            jitter=config.retry_jitter_seconds, rng=rng)
        reason = (f"stale Overpass version {target.version} "
                  f"(queued {queued.version}, db {db_version})")
        _schedule_retry(conn, queued.key, attempt_no, delay, reason)
        conn.commit()
        LOG.info("%s; retry in %.0fs", reason, delay)
        return False

    result = apply_diff(conn, config.tag_key_prefix, objects,
                        _sequence(conn), _timestamp(conn),
                        resolve=None, target=queued.key,
                        queue_sequence=queued.first_seen, queue_due_now=False)
    if queued.key in result.queued:
        # The request succeeded; the object is still short of direct members
        # that were just queued (or already queued). Wait a full normal gap so
        # its children can be fetched first.
        _requeue_incomplete(conn, queued.key,
                            "incomplete after resolution: " + ", ".join(result.queued),
                            config.request_interval_max_seconds)
        conn.commit()
        LOG.info("still incomplete %s: %s", queued.key, result.queued)
        return False

    _dequeue(conn, queued.key)
    conn.commit()
    LOG.info("resolved %s: applied=%s", queued.key, result.applied)
    return True


def _sequence(conn) -> int:
    return get_state(conn)[0]


def _timestamp(conn) -> str:
    return get_state(conn)[1].strftime("%Y-%m-%dT%H:%M:%SZ")


def run(mode: str | None, config_path: Path, once: bool = False) -> int:
    import os
    # Both loops: ingest diffs and drain the queue. The resolver talks to the
    # public Overpass instance (docs/policy-compliance.md §9), not the OSM API.
    mode = mode or os.environ.get("WORKER_MODE", "all")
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

    limiter = DatabaseLimiter(lambda: connect(config.database_url),
                              config.request_interval_min_seconds,
                              config.request_interval_max_seconds)
    gate = SingleFlight(lambda: connect(config.database_url))

    def on_request(entry: dict) -> None:
        """Persist usage. The Usage page is the evidence of our real volume."""
        try:
            record_overpass_request(conn, **entry)
            conn.commit()
        except Exception:  # a logging failure must never stop enrichment
            LOG.exception("could not record Overpass request")
            conn.rollback()

    client = OverpassClient(
        base_url=config.overpass_base_url,
        user_agent=config.overpass_user_agent,
        referer=config.overpass_referer,
        contact=config.overpass_contact,
        query_timeout=config.http_timeout_seconds,
        timeout=config.http_timeout_seconds + 15,
        on_request=on_request,
    )
    try:
        while True:
            # Recorded before the work, not after: a loop that blocks on a slow
            # diff would otherwise leave a gap in the graph exactly when
            # something interesting is happening. Throttled inside the helper,
            # so this costs one index probe per pass.
            try:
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
                # Both gates live in the database: the spacing slot keeps
                # successful requests 1-4 minutes apart; the advisory lock
                # guarantees at most one request in flight across processes.
                if limiter.ready() and gate.try_acquire():
                    try:
                        item = claim(conn)
                        if item is not None:
                            did_work = True
                            resolve_one(conn, config, item, None, client, limiter)
                    finally:
                        gate.release()
            if once and not did_work:
                return 0
            if not did_work:
                time.sleep(5 if mode in ("all", "resolve") else 30)
            if once:
                return 0
    finally:
        gate.close()
        limiter.close()
        conn.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--mode", default=None, choices=("ingest", "resolve", "all"),
                        help="defaults to $WORKER_MODE, then 'all' "
                             "(ingest plus the Overpass resolver)")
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
