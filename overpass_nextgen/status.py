"""Operational status: one command answering 'is this healthy, and if not where'."""
from __future__ import annotations

import argparse
import json
import sys

from .collect import sweep
from .db import connect, get_state


def collect_status(database_url: str) -> dict:
    conn = connect(database_url)
    try:
        state = get_state(conn)
        if state is None:
            return {"ok": False, "reason": "no replication state"}
        sequence, timestamp = state
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM enrichment_queue")
            queued = int(cur.fetchone()[0])
            cur.execute("SELECT count(*), coalesce(max(attempts),0) FROM held_root")
            held, held_attempts = cur.fetchone()
            cur.execute("SELECT count(*) FROM osm_node WHERE retained")
            roots = int(cur.fetchone()[0])
            cur.execute("SELECT pg_size_pretty(pg_database_size(current_database()))")
            size = cur.fetchone()[0]
        return {
            "ok": True,
            "sequence": sequence,
            "timestamp": timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "queued": queued,
            "held": int(held),
            "held_max_attempts": int(held_attempts),
            "retained_nodes": roots,
            "database_size": size,
            "sweep": sweep(conn),
        }
    finally:
        conn.close()


def render(status: dict) -> str:
    if not status.get("ok"):
        return f"BROKEN  {status.get('reason')}"
    sweep_result = status["sweep"]
    problems = {k: v for k, v in sweep_result.items() if v}
    lines = [
        f"sequence        {status['sequence']}  ({status['timestamp']})",
        f"database        {status['database_size']}",
        f"retained nodes  {status['retained_nodes']}",
        f"queued          {status['queued']}",
        f"held            {status['held']}  (max attempts {status['held_max_attempts']})",
        f"sweep           {'clean' if not problems else problems}",
    ]
    return "\n".join(lines)


def exit_code(status: dict) -> int:
    if not status.get("ok"):
        return 2
    if any(v for v in status["sweep"].values()):
        return 2
    if status["held"]:
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    status = collect_status(args.database_url)
    print(json.dumps(status, indent=2, default=str) if args.json else render(status))
    return exit_code(status)


if __name__ == "__main__":
    sys.exit(main())
