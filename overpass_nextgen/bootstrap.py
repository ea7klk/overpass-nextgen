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
from .inventory import record_sample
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


def load_xml(conn: psycopg.Connection, xml_path: Path, prefix: str,
             batch_size: int = 2000) -> dict[str, int]:
    """Stream a filtered OSM XML file into an empty schema.

    ``osmium cat`` emits objects sorted by type (nodes, then ways, then
    relations), so a single ordered pass satisfies the dependency ordering
    without buffering the file. Materialising all 5.4M objects instead costs
    several GiB and gets the container OOM-killed -- measured, not theorised.
    """
    from lxml import etree as ET

    from .parse import DiffObject, _refs, _tags
    from .writer import upsert

    counts = {"node": 0, "way": 0, "relation": 0}
    pending: list[DiffObject] = []

    def flush() -> None:
        for item in pending:
            upsert(conn, item, prefix)
        pending.clear()
        conn.commit()

    with xml_path.open("rb") as handle:
        for _, element in ET.iterparse(
            handle, events=("end",), tag=("node", "way", "relation"),
            huge_tree=True, resolve_entities=False, load_dtd=False, no_network=True,
        ):
            parent_action = element.getparent()
            if parent_action is not None and parent_action.tag == "delete":
                element.clear()
                continue          # a deleted object carries no coordinates
            pending.append(
                DiffObject(
                    kind=element.tag,
                    object_id=int(element.get("id")),
                    version=int(element.get("version") or 0),
                    action="modify",
                    tags=_tags(element),
                    refs=_refs(element),
                    element=b"",          # not needed; keeps peak RSS flat
                    lat=float(element.get("lat")) if element.get("lat") else None,
                    lon=float(element.get("lon")) if element.get("lon") else None,
                )
            )
            counts[element.tag] += 1
            element.clear()
            parent = element.getparent()
            while parent is not None and element.getprevious() is not None:
                del parent[0]
            if len(pending) >= batch_size:
                flush()

    if pending:
        flush()
    rebuild_geometry(conn)
    rebuild_relation_geometry(conn)
    conn.commit()
    return counts


def bootstrap(database_url: str, pbf: Path, prefix: str, force: bool = False) -> dict:
    """Load a filtered planet extract into an empty schema.

    Refuses a non-empty database unless ``force`` is set. This is the recovery
    path for a damaged dataset, so it runs against a live database that other
    processes may be writing to: it is meant to be called with the worker
    stopped.

    The emptiness check happens before the extract is built. On a planet-sized
    PBF the filter-and-convert step takes minutes, and doing it only to discover
    there is nothing to load wastes exactly the window an operator is trying to
    keep short.
    """
    sequence, timestamp = pbf_header(pbf)
    conn = connect(database_url)
    try:
        apply_schema(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM osm_node")
            existing = cur.fetchone()[0]
        if existing and not force:
            conn.rollback()
            return {
                "sequence": sequence,
                "timestamp": timestamp,
                "already_bootstrapped": True,
                "objects": existing,
            }

        with tempfile.TemporaryDirectory(prefix="bootstrap-") as tmp:
            filtered_pbf = Path(tmp) / "filtered.osm.pbf"
            filtered_xml = Path(tmp) / "filtered.osm"
            extract(pbf, prefix, filtered_pbf)
            subprocess.run(
                ["osmium", "cat", str(filtered_pbf), "-o", str(filtered_xml), "--overwrite"],
                check=True,
            )
            with conn.cursor() as cur:
                for table in ("way_node", "relation_member", "osm_node", "osm_way",
                              "osm_relation", "enrichment_queue", "held_root"):
                    cur.execute(f"DELETE FROM {table}")
            counts = load_xml(conn, filtered_xml, prefix)
            set_state(conn, sequence, timestamp)
            # The load is the first point on the growth graph, and the only one
            # nobody can recover later: size after a bootstrap is not derivable
            # from anything the worker records. Unconditionally, not throttled --
            # there is exactly one bootstrap per database.
            record_sample(conn, "bootstrap")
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
    parser.add_argument(
        "--force", action="store_true",
        help="rebuild even though the database is not empty; "
             "stops at nothing, so stop the worker first")
    args = parser.parse_args(argv)
    sequence, timestamp = pbf_header(args.pbf)
    if args.dry_run:
        print(f"would bootstrap at sequence {sequence} ({timestamp})")
        return 0
    result = bootstrap(args.database_url, args.pbf, args.prefix, force=args.force)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
