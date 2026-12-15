"""Database helpers: schema application and small accessors."""

from __future__ import annotations

from pathlib import Path

import psycopg

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

# Objects that must be dropped to reach a clean slate. Order matters only for the
# FK-bearing edge tables, which are dropped first.
_TABLES = (
    "way_node",
    "relation_member",
    "osm_node",
    "osm_way",
    "osm_relation",
    "replication_state",
    "enrichment_queue",
    "held_root",
    "request_log",
    "overpass_request_log",
    "maintenance_log",
    "api_slot",
    "update_log",
    "database_sample",
)


def connect(database_url: str) -> psycopg.Connection:
    return psycopg.connect(database_url, autocommit=False)


def apply_schema(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.commit()


class NotATestDatabase(RuntimeError):
    """Refused to empty something that is not a test database."""


def check_test_database(name: str) -> None:
    """Raise unless ``name`` is a test database.

    The test database lives on the same PostGIS server as production, so a
    TEST_DATABASE_URL with the suffix left off points at the system of record.
    Truncating it would be one keystroke away and unrecoverable without a
    re-bootstrap, so the destructive path checks where it is pointed.
    """
    if not name.endswith("_test"):
        raise NotATestDatabase(
            f"refusing to empty database {name!r}: test databases end in '_test'")


def reset_schema(conn: psycopg.Connection) -> None:
    """Empty the schema. Tests only.

    Truncating is much cheaper than dropping and recreating: index build
    dominates the cost, and there are eight tables with several indexes each.
    Falls back to a rebuild when the schema is absent or stale.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT current_database()")
        check_test_database(cur.fetchone()[0])
        cur.execute("SELECT to_regclass('osm_node') IS NOT NULL")
        if cur.fetchone()[0]:
            try:
                cur.execute(
                    "TRUNCATE " + ", ".join(_TABLES) + " RESTART IDENTITY CASCADE"
                )
                # The schema may have grown since this database was created, and
                # TRUNCATE would not notice. Creating what is missing is the
                # whole point of the file being idempotent.
                _apply_missing(conn)
                return
            except psycopg.Error:
                pass
        for table in _TABLES:
            cur.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    apply_schema(conn)


def _apply_missing(conn: psycopg.Connection) -> None:
    """Create any table the schema declares but this database lacks."""
    import re
    wanted = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", SCHEMA_PATH.read_text(encoding="utf-8"))
    if not wanted:
        return
    with conn.cursor() as cur:
        cur.execute("SELECT array_agg(to_regclass(t)::text) FROM unnest(%s::text[]) AS t",
                    (wanted,))
        present = {p for p in (cur.fetchone()[0] or []) if p}
    if any(f"public.{name}" not in present and name not in present for name in wanted):
        apply_schema(conn)


def get_state(conn: psycopg.Connection) -> tuple[int, object] | None:
    with conn.cursor() as cur:
        cur.execute("SELECT sequence, timestamp FROM replication_state WHERE id")
        row = cur.fetchone()
    return (int(row[0]), row[1]) if row else None


def set_state(conn: psycopg.Connection, sequence: int, timestamp: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO replication_state (id, sequence, timestamp)
               VALUES (true, %s, %s)
               ON CONFLICT (id) DO UPDATE
                 SET sequence = EXCLUDED.sequence, timestamp = EXCLUDED.timestamp""",
            (sequence, timestamp),
        )


def counts(conn: psycopg.Connection) -> dict[str, int]:
    with conn.cursor() as cur:
        out = {}
        for table in ("osm_node", "osm_way", "osm_relation", "way_node", "relation_member"):
            cur.execute(f"SELECT count(*) FROM {table}")
            out[table] = int(cur.fetchone()[0])
    return out
