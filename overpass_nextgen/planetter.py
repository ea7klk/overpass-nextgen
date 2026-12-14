"""One pass of the planet resolver: refresh the planet, then drain the queue.

Run by the ``overpass-next-planet`` CronJob. It exits immediately when nothing
is queued — the planet is only worth touching when there is a reference the
database could not supply from the minutely diffs.

The order matters: the planet is refreshed *before* the lookup, because a
planet that lags the diffs could return a stale version of an object, and the
minute that changed it has already been applied and forgotten.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from .config import load_config
from .db import apply_schema, connect
from .planet import PlanetError, refresh, resolve_pending

LOG = logging.getLogger("overpass_nextgen.planetter")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="overpass_nextgen.planetter")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--planet", type=Path, default=None,
                        help="planet PBF path; defaults to the config's planet_path")
    parser.add_argument("--no-refresh", action="store_true",
                        help="resolve from the planet as-is, without applying diffs")
    parser.add_argument("--refresh-only", action="store_true",
                        help="bring the planet to the feed head and exit, even "
                             "when the queue is empty")
    parser.add_argument("--limit", type=int, default=None,
                        help="resolve at most this many queued keys")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s")

    config = load_config(args.config)
    planet = args.planet or config.planet_path

    if args.refresh_only:
        try:
            summary = {"refresh": refresh(planet, config.minute_base_url,
                                          workdir=config.state_dir)}
        except PlanetError as exc:
            LOG.error("%s", exc)
            print(json.dumps({"error": str(exc)}))
            return 1
        print(json.dumps(summary))
        return 0

    conn = connect(config.database_url)
    try:
        apply_schema(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM enrichment_queue")
            pending = int(cur.fetchone()[0])
        if pending == 0:
            print(json.dumps({"queued": 0, "note": "nothing to resolve"}))
            return 0

        summary: dict = {"queued": pending}
        if not args.no_refresh:
            summary["refresh"] = refresh(planet, config.minute_base_url,
                                         workdir=config.state_dir)
        summary.update(resolve_pending(conn, config.tag_key_prefix, planet,
                                       limit=args.limit))
        print(json.dumps(summary))
        return 0
    except PlanetError as exc:
        LOG.error("%s", exc)
        print(json.dumps({"error": str(exc)}))
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
