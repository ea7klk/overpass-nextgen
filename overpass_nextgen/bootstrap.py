"""Populate the database from a planet PBF.

Runs once per deployment and again only after a recovery. Never scheduled.

The PBF must already carry a replication sequence number. A raw planet dump has
only a timestamp, and starting from an unknown position would silently skip every
diff in between -- so this refuses rather than guessing.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import psycopg

from .db import apply_schema, connect, set_state
from .writer import rebuild_geometry, rebuild_relation_geometry
from .parse import parse_diff


class BootstrapError(RuntimeError):
    pass


def pbf_header(pbf: Path) -> tuple[int, str]:
    """Return (sequence, timestamp) from the PBF header."""
    output = subprocess.run(
        ["osmium", "fileinfo", "--json", "--no-crc", str(pbf)],
        check=True, capture_output=True, text=True,
    ).stdout
    options = json.loads(output)["header"]["option"]
    sequence = options.get("osmosis_replication_sequence_number")
    timestamp = options.get("osmosis_replication_timestamp")
    if sequence is None:
        raise BootstrapError(
            f"{pbf} has no replication sequence number. A freshly downloaded "
            "dump carries only a timestamp; advance it with pyosmium-up-to-date "
            "(or run the recovery procedure) before bootstrapping, otherwise the "
            "gap between the dump and now would be skipped silently."
        )
    if not timestamp:
        raise BootstrapError(f"{pbf} has no replication timestamp")
    return int(sequence), timestamp


def extract(pbf: Path, prefix: str, destination: Path) -> None:
    subprocess.run(
        ["osmium", "tags-filter", str(pbf), f"nwr/{prefix}*",
         "-o", str(destination), "--overwrite", "--progress"],
        check=True,
    )


def load_xml(conn: psycopg.Connection, xml_path: Path, prefix: str) -> dict[str, int]:
    """Load a filtered OSM XML file into an empty schema."""
    from .writer import upsert
    objects = [o for o in parse_diff(xml_path) if o.action != "delete"]
    counts = {"node": 0, "way": 0, "relation": 0}
    for obj in sorted(objects, key=lambda o: ({"node": 0, "way": 1, "relation": 2}[o.kind],
                                              o.object_id)):
        upsert(conn, obj, prefix)
        counts[obj.kind] += 1
    rebuild_geometry(conn)
    rebuild_relation_geometry(conn)
    return counts


def bootstrap(database_url: str, pbf: Path, prefix: str) -> dict:
    sequence, timestamp = pbf_header(pbf)
    with tempfile.TemporaryDirectory(prefix="bootstrap-") as tmp:
        filtered_pbf = Path(tmp) / "filtered.osm.pbf"
        filtered_xml = Path(tmp) / "filtered.osm"
        extract(pbf, prefix, filtered_pbf)
        subprocess.run(
            ["osmium", "cat", str(filtered_pbf), "-o", str(filtered_xml), "--overwrite"],
            check=True,
        )
        conn = connect(database_url)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM osm_node")
                if cur.fetchone()[0]:
                    raise BootstrapError("database is not empty; use --force to rebuild")
            conn.rollback()
            with conn.cursor() as cur:
                for table in ("way_node", "relation_member", "osm_node", "osm_way",
                              "osm_relation", "enrichment_queue", "held_root"):
                    cur.execute(f"DELETE FROM {table}")
            counts = load_xml(conn, filtered_xml, prefix)
            set_state(conn, sequence, timestamp)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return {"sequence": sequence, "timestamp": timestamp, "loaded": counts}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--pbf", required=True, type=Path)
    parser.add_argument("--prefix", default="communication:amateur_radio")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    sequence, timestamp = pbf_header(args.pbf)
    if args.dry_run:
        print(f"would bootstrap at sequence {sequence} ({timestamp})")
        return 0
    result = bootstrap(args.database_url, args.pbf, args.prefix)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
