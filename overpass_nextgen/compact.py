"""Nightly database compaction.

``VACUUM (FULL, ANALYZE)`` rewrites every table into a fresh file, which is the
only way plain PostgreSQL returns dead space (deleted objects, updated rows) to
the filesystem. It takes an exclusive lock per table, so it runs as a nightly
CronJob in the quiet hours, never in the worker loop.

The result is recorded in ``maintenance_log`` and a ``database_sample`` is
written so the growth graph shows the drop. On failure the error is recorded and
the process exits non-zero so the Job is visible.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

import psycopg

from .config import load_config
from .db import apply_schema, connect
from .inventory import record_sample

LOG = logging.getLogger("overpass_nextgen.compact")


def compact(database_url: str) -> dict:
    # Ensure the maintenance table exists before opening the autocommit
    # connection VACUUM requires.
    setup = connect(database_url)
    try:
        apply_schema(setup)
    finally:
        setup.close()

    conn = psycopg.connect(database_url, autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_database_size(current_database())")
            size_before = int(cur.fetchone()[0])
        started = time.monotonic()
        ok, error = True, None
        try:
            with conn.cursor() as cur:
                cur.execute("VACUUM (FULL, ANALYZE)")
        except Exception as exc:          # record and surface, do not crash silently
            ok, error = False, f"{type(exc).__name__}: {exc}"
            LOG.exception("VACUUM (FULL, ANALYZE) failed")
        duration_ms = int((time.monotonic() - started) * 1000)
        with conn.cursor() as cur:
            cur.execute("SELECT pg_database_size(current_database())")
            size_after = int(cur.fetchone()[0])
            cur.execute(
                """INSERT INTO maintenance_log
                     (duration_ms, size_before, size_after, ok, error)
                   VALUES (%s, %s, %s, %s, %s)""",
                (duration_ms, size_before, size_after, ok, error),
            )
        if ok:
            try:
                record_sample(conn, "compact")
            except Exception:
                LOG.exception("could not record a post-compaction size sample")
        return {"ok": ok, "duration_ms": duration_ms,
                "size_before": size_before, "size_after": size_after,
                "error": error}
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="overpass_nextgen.compact")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    config = load_config(args.config)
    summary = compact(config.database_url)
    print(json.dumps(summary))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
