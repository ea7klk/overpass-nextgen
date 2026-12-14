"""Resolve queued references from a local planet PBF, not the OSM API.

The OSM Foundation refused read-only API use (docs/policy-compliance.md §3) and
external Overpass is not usable, so the dependency source is the planet file —
the route the policy itself points bulk users at. This replaces the per-object
HTTP resolver with two bulk operations over that file:

* **resolve** — ``osmium getid -r`` reads the planet once for *every* queued key
  and returns each object together with its referenced closure. That is the same
  content ``/way/{id}/full`` used to give, in one pass instead of one request
  per object.
* **refresh** — ``osmium apply-changes`` applies the minute diffs accumulated
  since the planet's own sequence. A PBF is sorted and re-encoded, so any change
  rewrites the whole file; on the 96 GB planet that is tens of minutes and is
  why the refresh is batched, never per minute.

Both are expensive enough that they belong in a scheduled job that runs only
when there is something queued (``overpass_nextgen.planetter``), not in the
worker's ingest loop.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg

from .fetch import FeedError, fetch_diff, fetch_state, latest_sequence
from .parse import DiffObject, parse_diff
from .writer import apply_diff

LOG = logging.getLogger("overpass_nextgen.planet")

# A planet file is only usable once its download has been verified. The marker
# is a sibling file written after the checksum matches (see docs/operations.md):
# a partially downloaded PBF has a valid header and would otherwise be rewritten
# by apply-changes as if it were whole.
READY_SUFFIX = ".ready"


def ready_marker(planet: Path) -> Path:
    return planet.with_name(planet.name + READY_SUFFIX)


def mark_ready(planet: Path) -> None:
    ready_marker(planet).write_text("complete\n", encoding="utf-8")


def is_ready(planet: Path) -> bool:
    return planet.exists() and ready_marker(planet).exists()

# What osmium getid calls each object type. Keys in our queue are "way:123".
_ID_LETTER = {"node": "n", "way": "w", "relation": "r"}

# Concurrent diff downloads for a planet refresh. The files are independent and
# the feed is the download service meant for bulk use; sequential fetching runs
# at ~4 files/s (250 ms each), which puts a month of catch-up at 3 h — most of
# the job's 4 h deadline — before apply-changes has even started. Eight threads
# take that to ~20 min. The apply-changes input order is kept by collecting the
# futures in sequence order.
_FETCH_CONCURRENCY = 8

# A transient network failure (a TLS handshake timeout, a reset connection)
# must not throw away a catch-up: with thousands of requests it is a certainty.
# Each diff is retried a few times with growing pauses before giving up.
_FETCH_ATTEMPTS = 4
_FETCH_RETRY_SECONDS = 2


class PlanetError(RuntimeError):
    """The planet file is missing, unreadable, or could not be updated."""


# --- id files ------------------------------------------------------------

def id_line(key: str) -> str:
    """`way:12345` -> `w12345`, the form osmium getid expects."""
    kind, _, raw = key.partition(":")
    letter = _ID_LETTER.get(kind)
    if letter is None:
        raise ValueError(f"not an object key: {key!r}")
    return f"{letter}{int(raw)}"


def write_id_file(keys: list[str], path: Path) -> int:
    path.write_text("\n".join(id_line(k) for k in keys) + "\n", encoding="utf-8")
    return len(keys)


# --- lookup --------------------------------------------------------------

def lookup(planet: Path, keys: list[str], out: Path) -> list[DiffObject]:
    """Fetch every key and its referenced closure in one pass over the planet."""
    if not is_ready(planet):
        raise PlanetError(f"planet file is missing or not marked ready: {planet}")
    with tempfile.TemporaryDirectory(prefix="planet-ids-") as tmp:
        ids = Path(tmp) / "ids.txt"
        write_id_file(keys, ids)
        proc = subprocess.run(
            ["osmium", "getid", "-r", "-i", str(ids), "-o", str(out),
             "--overwrite", str(planet)],
            capture_output=True, text=True)
    if proc.returncode != 0:
        # osmium getid exits 1 when a requested id is not in the file, while
        # still writing every object it did find. That is a normal partial
        # answer, not a failure; a real failure says so on stderr.
        if proc.stderr.strip() or not out.exists() or out.stat().st_size == 0:
            raise PlanetError(
                f"osmium getid failed ({proc.returncode}): {proc.stderr.strip()[:400]}")
    return parse_diff(out)


def closure(by_key: dict[str, DiffObject], key: str) -> list[DiffObject]:
    """Everything reachable from ``key`` through refs, within the lookup result."""
    seen: set[str] = set()
    stack = [key]
    out: list[DiffObject] = []
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        obj = by_key.get(current)
        if obj is None:
            continue
        out.append(obj)
        stack.extend(obj.refs)
    return out


def _current_versions(conn: psycopg.Connection, objects: list[DiffObject]) -> dict[str, int]:
    """What version the database holds for each object, where it holds one."""
    ids: dict[str, list[int]] = {"node": [], "way": [], "relation": []}
    for obj in objects:
        ids[obj.kind].append(obj.object_id)
    out: dict[str, int] = {}
    with conn.cursor() as cur:
        for kind, table in (("node", "osm_node"), ("way", "osm_way"),
                            ("relation", "osm_relation")):
            if not ids[kind]:
                continue
            cur.execute(f"SELECT id, version FROM {table} WHERE id = ANY(%s)",
                        (ids[kind],))
            out.update({f"{kind}:{row[0]}": int(row[1]) for row in cur.fetchall()
                        if row[1] is not None})
    return out


def _drop_stale(conn: psycopg.Connection, objects: list[DiffObject]) -> list[DiffObject]:
    """Omit objects the database already holds in a newer version.

    The lookup runs while the worker keeps applying minutely diffs, so an
    object returned by the planet can be older than the row that has landed in
    the meantime. Writing it back would regress a newer version; the newer row
    is already there and its references are its own problem (the diff that
    wrote it queued it if it was short).
    """
    current = _current_versions(conn, objects)
    return [o for o in objects if current.get(o.key, -1) <= o.version]


def resolve_pending(conn: psycopg.Connection, prefix: str, planet: Path,
                    *, limit: int | None = None) -> dict:
    """Answer the enrichment queue from the planet. One scan, every key.

    Only rows whose queuing diff is at or below the planet's recorded sequence
    are considered: the planet is only guaranteed to contain every change up to
    that sequence, and answering a newer key from an older snapshot could write
    a stale version. Later rows wait for the next refresh.
    """
    # Imported here so worker.py can import planet without a cycle.
    from .worker import _backoff, _dequeue, _sequence, _timestamp

    if not is_ready(planet):
        raise PlanetError(f"planet file is missing or not marked ready: {planet}")
    state = read_state(planet)
    if state is None:
        raise PlanetError(
            f"no recorded sequence for the planet; run a refresh first: {planet}")
    planet_sequence = int(state["sequence"])

    with conn.cursor() as cur:
        cur.execute(
            """SELECT key, version FROM enrichment_queue
               WHERE next_try_at <= now() AND first_seen <= %s
               ORDER BY next_try_at, key"""
            + (" LIMIT %s" if limit else ""),
            (planet_sequence, limit) if limit else (planet_sequence,))
        rows = cur.fetchall()
    if not rows:
        return {"queued": 0, "resolved": 0, "missing": 0, "stale": 0, "incomplete": 0}

    keys = [row[0] for row in rows]
    with tempfile.TemporaryDirectory(prefix="planet-getid-") as tmp:
        objects = lookup(planet, keys, Path(tmp) / "resolved.osm")
    by_key = {o.key: o for o in objects}

    resolved = missing = stale = incomplete = 0
    for key, queued_version in rows:
        obj = by_key.get(key)
        if obj is None:
            _backoff(conn, key, "not found in planet PBF")
            conn.commit()
            missing += 1
            LOG.info("not in planet: %s", key)
            continue
        if obj.version < int(queued_version):
            # The object changed after the snapshot and before the diff that
            # queued it landed (the worker runs concurrently). Retry after the
            # next refresh, which will include that change.
            _backoff(conn, key, f"planet has older version {obj.version} "
                     f"than the queued version {queued_version}")
            conn.commit()
            stale += 1
            LOG.info("stale in planet: %s (planet v%s, queued v%s)",
                     key, obj.version, queued_version)
            continue
        members = _drop_stale(conn, closure(by_key, key))
        result = apply_diff(conn, prefix, members, _sequence(conn), _timestamp(conn),
                            resolve=None, target=key)
        if key in result.queued:
            # Same reasoning as the API path: the apply could not complete it and
            # has queued it again, so leave the row but make it wait.
            _backoff(conn, key, "incomplete after planet lookup: "
                     + ", ".join(result.queued))
            conn.commit()
            incomplete += 1
            LOG.info("still incomplete %s: %s", key, result.queued)
            continue
        _dequeue(conn, key)
        conn.commit()
        resolved += 1
        LOG.info("resolved %s from planet: %s", key, result.applied)
    return {"queued": len(keys), "resolved": resolved, "missing": missing,
            "stale": stale, "incomplete": incomplete}


# --- keeping the planet current ------------------------------------------

def _state_file(planet: Path) -> Path:
    return planet.with_name(planet.name + ".state")


def read_state(planet: Path) -> dict | None:
    """The planet's replication position, as last recorded by refresh()."""
    try:
        return json.loads(_state_file(planet).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def write_state(planet: Path, sequence: int, timestamp: str) -> None:
    _state_file(planet).write_text(
        json.dumps({"sequence": sequence, "timestamp": timestamp}) + "\n",
        encoding="utf-8")


def header_timestamp(planet: Path) -> str:
    """The replication timestamp the planet's own PBF header carries.

    A planet dump carries the timestamp but not the sequence number, so the
    sequence has to be recovered from the replication feed (``sequence_for``).
    """
    proc = subprocess.run(
        ["osmium", "fileinfo", "-F", "pbf", "-g",
         "header.option.osmosis_replication_timestamp", str(planet)],
        capture_output=True, text=True)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise PlanetError(
            f"could not read the planet header timestamp: {proc.stderr.strip()[:200]}")
    return proc.stdout.strip()


def sequence_for(base_url: str, timestamp: str) -> int:
    """The replication sequence whose state has this timestamp.

    Binary search over the minute feed: the state file for a sequence gives its
    timestamp, and timestamps increase with the sequence.
    """
    lo, hi = 1, latest_sequence(base_url)
    while lo < hi:
        mid = (lo + hi) // 2
        if fetch_state(base_url, mid).timestamp < timestamp:
            lo = mid + 1
        else:
            hi = mid
    return lo


def refresh(planet: Path, base_url: str, *, workdir: Path | None = None) -> dict:
    """Bring the planet to the feed head by applying the missing minute diffs.

    Returns a summary. Raises PlanetError if the planet cannot be updated; the
    replacement is written to a sibling file and renamed into place only after
    ``osmium apply-changes`` succeeds, so a failed run leaves the old planet.
    """
    if not is_ready(planet):
        raise PlanetError(f"planet file is missing or not marked ready: {planet}")

    state = read_state(planet)
    if state is None:
        timestamp = header_timestamp(planet)
        state = {"sequence": sequence_for(base_url, timestamp), "timestamp": timestamp}
        write_state(planet, state["sequence"], state["timestamp"])
        LOG.info("planet sequence inferred from header timestamp: %s", state["sequence"])

    head = latest_sequence(base_url)
    start = int(state["sequence"])
    if start >= head:
        return {"from": start, "to": start, "diffs": 0}

    # The head state is read before the apply so the rewritten planet can carry
    # the matching replication timestamp in its header: apply-changes does not
    # copy it, and without it a lost .state file could not be recovered.
    head_timestamp = fetch_state(base_url, head).timestamp

    if workdir is not None:
        workdir.mkdir(parents=True, exist_ok=True)
        base_dir = workdir
    else:
        base_dir = Path(tempfile.gettempdir())

    # Named by the starting sequence and deliberately not a TemporaryDirectory:
    # a job killed mid-fetch leaves it behind, and the next attempt reuses it —
    # fetch_diff skips a file that is already there, so a retry after a network
    # failure only fetches what is missing. Scratch from an older range is not
    # useful and is removed.
    diff_dir = base_dir / f"planet-diffs-{start}"
    if workdir is not None:
        for stale in workdir.glob("planet-diffs-*"):
            if stale != diff_dir:
                shutil.rmtree(stale, ignore_errors=True)
    diff_dir.mkdir(parents=True, exist_ok=True)

    total = head - start
    LOG.info("planet refresh: applying %d diffs (%d..%d)", total, start + 1, head)

    def fetch(sequence: int) -> str:
        dest = diff_dir / f"{sequence:09d}.osc"
        last: Exception | None = None
        for attempt in range(1, _FETCH_ATTEMPTS + 1):
            try:
                fetch_diff(base_url, sequence, dest)
                return str(dest)
            except (OSError, FeedError) as exc:     # transient
                last = exc
                wait = _FETCH_RETRY_SECONDS * attempt
                LOG.warning("planet refresh: diff %d failed (attempt %d/%d): %s; "
                            "retrying in %ds", sequence, attempt, _FETCH_ATTEMPTS,
                            exc, wait)
                time.sleep(wait)
        raise PlanetError(f"diff {sequence} could not be fetched: {last}")

    files: list[str] = []
    with ThreadPoolExecutor(max_workers=_FETCH_CONCURRENCY) as pool:
        futures = [pool.submit(fetch, sequence)
                   for sequence in range(start + 1, head + 1)]
        for done, future in enumerate(futures, 1):
            # In sequence order, so apply-changes sees oldest first.
            files.append(future.result())
            if done % 500 == 0:
                LOG.info("planet refresh: fetched %d/%d diffs", done, total)

    replacement = planet.with_name(planet.name + ".new")
    replacement.unlink(missing_ok=True)
    LOG.info("planet refresh: osmium apply-changes over %d change files", total)
    proc = subprocess.run(
        ["osmium", "apply-changes", "-f", "pbf",
         "--output-header", f"osmosis_replication_timestamp={head_timestamp}",
         str(planet), *files, "-o", str(replacement)],
        capture_output=True, text=True)
    if proc.returncode != 0:
        replacement.unlink(missing_ok=True)
        raise PlanetError(
            f"osmium apply-changes failed ({proc.returncode}): "
            f"{proc.stderr.strip()[:400]}")
    replacement.replace(planet)
    shutil.rmtree(diff_dir, ignore_errors=True)
    LOG.info("planet refresh: wrote %s", planet)

    write_state(planet, head, head_timestamp)
    return {"from": start, "to": head, "diffs": head - start}
