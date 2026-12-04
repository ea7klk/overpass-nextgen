# 06 — Bootstrap from the planet PBF

- Status: proposed
- Blocked by: 04
- Blocks: 08
- Risk: medium — a wrong baseline makes every later diff apply to the wrong state
- Size: medium

## Why

The pipeline needs a starting state, and it exists:

```
/srv/overpass-radio/planet/planet.osm.pbf
  sequence 7399363, timestamp 2026-12-03T14:58:39Z
  100,357,531,085 bytes, no history
```

This has been loaded once already, by hand, to measure the schema. The numbers
below are from that run, not estimates.

## What to build

`bootstrap.py` and a one-shot Job.

### Steps

```
1. read PBF header: sequence S, timestamp T
   refuse if S is absent — a raw dump carries only a timestamp, and starting from
   an unknown position silently skips diffs
2. osmium tags-filter <pbf> 'nwr/<prefix>*' -o filtered.osm.pbf     (no -R)
3. stream the filtered PBF into the schema in dependency order:
     nodes -> ways -> way_node -> relations -> relation_member
   using COPY, not row-by-row INSERT
4. build way geometry, guarded (see 04)
5. build relation centres
6. replication_state := (S, T)
7. report counts and size
```

### Measured cost

```
nodes                        5,266,118
ways                           153,802
way-node references          5,442,757
relations                        6,542
relation members               167,346
-----------------------------------------
geometry build (153,802 ways)    12.6 s
index creation                    ~4 s
final database size            1,192 MB
```

Total elapsed: a few minutes, including the PBF scan. Well inside a maintenance
window.

### Expected completeness outcome

```
ways with complete geometry   153,802 / 153,802   (100%)
relations with centre          6,518 / 6,542      (99.6%)
```

The 24 outstanding relations have members that are all other relations (434
nested members). They are recorded and left unresolved — the second resolution
pass in 05 handles them, and until then they are correct-by-absence.

**Do not treat the 24 as a failure.** Zero incomplete ways is the real signal that
the extract is closed; the relations are a nested-membership edge case that the
runtime path resolves.

### Idempotency

- `--dry-run` prints S, T, expected counts, and the upstream gap; writes nothing.
- Second run without `--force` exits 0 with "already bootstrapped".
- Import into a scratch schema, then swap with `ALTER SCHEMA ... RENAME` in one
  transaction — a failed run must not leave a half-populated system of record.

### After bootstrap

Replay S+1 .. upstream head through the normal pipeline (04). At the time of
writing the gap was ~1,228 diffs, taking 10–20 minutes, dominated by download.

## Acceptance criteria

- A PBF with no sequence number is refused with a clear message.
- `--dry-run` reports S, T, counts, and the gap, and writes nothing.
- After a real run: `replication_state.sequence = 7399363`,
  `replication_state.timestamp = T`.
- Database size is ~1.2 GB, not ~30 GB.
- 100% of ways have complete geometry; the CHECK constraint passes for all rows.
- Retained counts match the extract: 4,153 root nodes, 3,635 root ways,
  6,126 root relations.
- An interrupted run leaves the previous schema untouched.
- Re-running without `--force` is a no-op.

## Verification

```
python3 -m unittest tests.test_bootstrap -v
python3 -m unittest discover -s tests -v

psql "$DATABASE_URL" -c "SELECT count(*) FROM osm_way WHERE retained AND geom IS NULL;"   -- expect 0
psql "$DATABASE_URL" -c "SELECT count(*) FROM osm_way WHERE geom IS NOT NULL AND ST_NPoints(geom) <> node_count;"  -- expect 0
psql "$DATABASE_URL" -c "SELECT sequence, timestamp FROM replication_state;"
psql "$DATABASE_URL" -c "SELECT pg_size_pretty(pg_database_size(current_database()));"
```

## Out of scope

- Replaying the gap (04, unchanged).
- Recovery after corruption (design §11, manual).

## Open decisions

- None. The PBF is kept by decision; bootstrap reads it and leaves it in place.
