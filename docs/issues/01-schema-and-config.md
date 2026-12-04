# 01 — PostGIS schema and configuration

- Status: proposed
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

```
psql "$DATABASE_URL" -f schema.sql
psql "$DATABASE_URL" -c "EXPLAIN ANALYZE SELECT count(*) FROM osm_node WHERE retained AND lat BETWEEN 50.9 AND 51.0 AND lon BETWEEN 7.0 AND 7.3;"
# expect Index Scan using osm_node_root_bbox, ~0.03 ms
python3 -m unittest tests.test_config -v
```

## Out of scope

- Loading data (06).
- Any query surface (07).

## Open decisions

- Whether to use `jsonb` for tags or a normalised `tag(key, value, object)`
  table. Recommend `jsonb`: measured at 131 MB for 153,802 ways including tags,
  and GIN gives the `tags ? 'key'` lookup the shim needs.
