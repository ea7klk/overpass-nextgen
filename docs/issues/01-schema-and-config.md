# 01 — PostGIS schema and configuration

- Status: **done** — implemented, in service since 2026-12-06
- Blocked by: —
- Blocks: 02, 03, 07
- Risk: medium — this is the system of record and its shape constrains everything
- Size: medium

## Why

Every other component reads or writes this schema. Two decisions in it are
load-bearing and were measured, not assumed.

## What to build

`schema.sql` and `config.py`.

### Schema

Exactly as `docs/design.md` §4. The parts that matter most:

**`retained boolean` on all three object tables.** A bbox query over 5.27M
dependency nodes is a sequential scan at **327 ms**. With a partial index
predicated on `retained` it is **0.025 ms**. A partial index on
`tags <> '{}'` does **not** work — the planner cannot prove that `tags ? 'key'`
implies it — so the boolean column is required.

**No geometry column on `osm_node`.** Dependency nodes are only ever looked up
by id, never spatially. The generated Point column plus its GiST index cost
329 MB of index and a larger heap; dropping both saved ~530 MB.

**CHECK constraint on `osm_way.geom`.** Enforces that a way with geometry has
`ST_NPoints(geom) = node_count`. This is what makes partial geometry impossible
rather than merely discouraged.

**`ON DELETE CASCADE` on both edge tables.** Deleting a way must remove its
`way_node` rows, and deleting a relation its `relation_member` rows. Without
this, stale edges make referenced objects look live forever and orphan
collection silently stops working — reproduced and measured in `design.md` §8.

**`enrichment_queue` and `held_root`.** Two distinct waiting states:

- `enrichment_queue` — roots awaiting enrichment, drained by the resolver at a
  minimum of 10 seconds per request (03). Expected to succeed.
- `held_root` — roots whose resolution failed repeatedly. Retried each cycle and
  surfaced in status; never written incomplete.

Neither is written to the object tables, so no query can serve them.

### Config

```json
{
  "tag_key_prefix": "communication:amateur_radio",
  "database_url": "postgresql://...",
  "state_dir": "/srv/overpass-nextgen/state",
  "minute_base_url": "https://planet.openstreetmap.org/replication/minute/",
  "osm_api_base": "https://api.openstreetmap.org/api/0.6",
  "osm_api_user_agent": "overpass-nextgen/1.0 (+https://github.com/ea7klk/overpass-nextgen)",
  "osm_api_max_connections": 2,
  "osm_api_batch_size": 500,
  "retry_initial_seconds": 15,
  "retry_max_seconds": 900,
  "max_resolve_depth": 4
}
```

Validation at startup, one error listing every problem. Reject
`osm_api_max_connections > 2` — OSM's policy caps download threads at two.

### Migrations

A `migrations/` directory with numbered `.sql` files and a
`schema_version` table. Idempotent: running twice is a no-op. The bootstrap and
the worker both depend on this.

## Acceptance criteria

- `schema.sql` applies cleanly to an empty PostGIS 16/3.4 database.
- Applying it twice is a no-op.
- The `way_geom_complete` CHECK rejects a way with `retained = true`, geometry
  present, and `ST_NPoints(geom) <> node_count`.
- Deleting a row from `osm_way` removes its `way_node` rows automatically
  (`ON DELETE CASCADE`); same for `osm_relation` and `relation_member`.
- A `SELECT count(*) FROM way_node wn LEFT JOIN osm_node n ON n.id=wn.node_id
  WHERE n.id IS NULL` returns 0 after the cascade test.
- A bbox count on `osm_node` uses `osm_node_root_bbox` (verify with `EXPLAIN`),
  not a sequential scan.
- Config validation reports all missing keys in one message.
- Config validation rejects `osm_api_max_connections: 3`.
- `schema_version` records what has been applied.

## Verification

The commands below were `python3 -m unittest ...` until 2026-12-06, and none of
them ran a single test: the suite is pytest, so unittest collected nothing and
exited 5 (`NO TESTS RAN`). Some file names were wrong too. Corrected here.
Database tests skip themselves unless `TEST_DATABASE_URL` is set.

```
psql "$DATABASE_URL" -f schema.sql
psql "$DATABASE_URL" -c "EXPLAIN ANALYZE SELECT count(*) FROM osm_node WHERE retained AND lat BETWEEN 50.9 AND 51.0 AND lon BETWEEN 7.0 AND 7.3;"
# expect Index Scan using osm_node_root_bbox, ~0.03 ms
python3 -m pytest tests/test_config.py tests/test_schema.py -v
```

## Work done

Built 2026-12-04, in service since 2026-12-06.

`schema.sql` carries all five load-bearing decisions as written: `retained` on
all three object tables with partial indexes predicated on it (`osm_node_root_bbox`,
`osm_node_tags`, `osm_way_geom`, `osm_relation_geom`, `osm_relation_bbox`), no
geometry column on `osm_node`, the `way_geom_complete` CHECK, `ON DELETE CASCADE`
on both edge tables, and `enrichment_queue` alongside `held_root`.

Two tables were added beyond this brief, both required by later work rather than
convenience: `request_log` (03 — the OWG email promises the volume is recorded)
and `api_slot` (03 — the shared ten-second clock; a per-process limiter was tried
first and left 0.3 s holes between processes).

Verified by `tests/test_schema.py`, 6 tests: idempotency, the partial index
exists, the CHECK rejects partial geometry and allows a held way with none, the
edge cascade, and the `replication_state` singleton.

Added 2026-12-06: `db.reset_schema()` now refuses to truncate a database whose
name does not end in `_test` (`tests/test_db_guard.py`). The test database is a
second database on the same PostGIS server as the system of record, so a
`TEST_DATABASE_URL` with the suffix left off would have pointed the fixture's
`TRUNCATE` at 6.7M live objects. CI was using a database called `nextgen`; it now
creates `nextgen_test`, so the guard holds there too instead of being softened
with an override.

### Not built: `migrations/` and `schema_version`

This section asked for a numbered migration directory and a `schema_version`
table. Neither exists. The schema is applied wholesale by `db.apply_schema()` on
every worker start and on bootstrap, and every statement is `IF NOT EXISTS`, so
"applying it twice is a no-op" holds and needs no version table.

What that does **not** cover is the case a migration system exists for: changing
a column. `CREATE TABLE IF NOT EXISTS` silently ignores the new definition, so a
future `ALTER` would have to be applied by hand against a 2.2 GB production
database with no record of which changes have landed. This is a real gap, left
open deliberately rather than papered over — the right fix is probably a version
row plus ordered statements in `apply_schema()`, and it should be decided before
the first column changes, not after.

## Out of scope

- Loading data (06).
- Any query surface (07).

## Decisions taken

- **`jsonb` for tags**, not a normalised `tag(key, value, object)` table:
  measured at 131 MB for 153,802 ways including tags, and GIN gives the
  `tags ? 'key'` lookup the shim needs. Built that way.
