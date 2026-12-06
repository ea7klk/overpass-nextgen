# 06 — Bootstrap from the planet PBF

- Status: **done** — implemented, used once, in service since 2026-12-06
- Blocked by: 04
- Blocks: 08
- Risk: medium — a wrong baseline makes every later diff apply to the wrong state
- Size: medium

## Why

The pipeline needs a starting state.

```
/srv/overpass-radio/planet/planet.osm.pbf
  sequence 7399363, timestamp 2026-12-03T14:58:39Z
  100,357,531,085 bytes, no history
```

This has been loaded once already, by hand, to measure the schema. The numbers
below are from that run, not estimates.

**That file no longer exists.** It was deleted on 2026-12-06 with the
`overpass-radio` namespace, on the decision to decommission the old stack
immediately rather than after a soak (08). Bootstrap is therefore the *recovery*
path rather than a step that has already happened: there is no local extract to
re-run it from, and getting one means downloading a planet or a regional extract
again.

The numbers below are the state at bootstrap time. The live database has since
grown to 2,266 MB and 6,671,578 objects, because enrichment has been adding
dependency objects the original extract did not contain.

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

*Reality, 2026-12-06. The first two now hold; the third does not.*

`--force` did not exist. `bootstrap()` refused a non-empty database with the
message "use --force to rebuild", and the argument parser had no such flag, so
the refusal named a way out that was not there. A second run did not exit 0
either — it raised `BootstrapError` and produced a traceback.

Both were fixed on 2026-12-06, because this is the only recovery path the system
has and a recovery path that cannot be invoked is not one. `--force` is now a
real flag that clears the seven data tables and reloads. A run without it
returns `{"already_bootstrapped": true, ...}` and exits 0, so a Job re-applied by
hand does not crashloop. The emptiness check also moved **before** the extract:
on a planet-sized PBF the filter-and-convert step takes minutes, and spending
them to discover there is nothing to load is the opposite of what an operator
wants during an incident. Two tests pin both behaviours.

The scratch-schema swap was not built. The load runs as delete-then-insert in a
single transaction, which gives the same guarantee by a different mechanism: a
failed run rolls back and leaves the previous dataset intact. A schema swap would
be better because it does not hold locks on the live tables while loading, and
because readers would see the old data until the rename — that remains worth
doing if bootstrap ever has to run against a live system rather than one with the
worker stopped.

### The Job's 5 GiB volume is a label, not a limit

`fleet/radio-overpass-next/bootstrap-job.yaml` mounts `overpass-next-state` at
`/bootstrap` and passes `/bootstrap/source.osm.pbf`. The claim requests 5 GiB and
a planet PBF is 94 GB.

**That is not a problem, and an earlier version of this section said it was.**
The volume is provisioned by `rancher.io/local-path`, which creates a directory
under `/var/lib/rancher/k3s/storage` on the host and exposes it as a `local:` PV.
The `capacity.storage: 5Gi` field is written into the PV spec and enforced by
nothing: there is no filesystem quota and no per-volume accounting. The only
limit is free space on `/dev/md2`, which the provisioner does not consult.

Measured 2026-12-06: a scratch PVC requesting **1 GiB** accepted a **2.0 GB**
file (`dd bs=1M count=2048` → `2.0G`, `df /data` → 435.8G device, 264.1G free).
The claim was a number in an object; the write succeeded because nothing was
counting.

So recovery from a planet file works in this cluster as the manifest stands:
copy the PBF into the volume, run the Job. What the number is good for is
legibility — it tells a reader roughly what the volume was sized for — and it
would matter on a StorageClass that honoured it.

The practical constraint is the host disk. `/dev/md2` is 436 GB with 148 GB used
at the time of writing, so a 94 GB PBF plus the 2.3 GB database fits with room to
spare, but not indefinitely and not alongside another copy. Deleting the PBF
afterwards is still the right move; it is a 94 GB file that is reproducible from
a mirror.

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

The commands below were `python3 -m unittest ...` until 2026-12-06, and none of
them ran a single test: the suite is pytest, so unittest collected nothing and
exited 5 (`NO TESTS RAN`). Some file names were wrong too. Corrected here.
Database tests skip themselves unless `TEST_DATABASE_URL` is set.

```
python3 -m pytest tests/test_bootstrap.py -v
python3 -m pytest tests -q

psql "$DATABASE_URL" -c "SELECT count(*) FROM osm_way WHERE retained AND geom IS NULL;"   -- expect 0
psql "$DATABASE_URL" -c "SELECT count(*) FROM osm_way WHERE geom IS NOT NULL AND ST_NPoints(geom) <> node_count;"  -- expect 0
psql "$DATABASE_URL" -c "SELECT sequence, timestamp FROM replication_state;"
psql "$DATABASE_URL" -c "SELECT pg_size_pretty(pg_database_size(current_database()));"
```

## Work done

Built 2026-12-04, run against the 94 GB planet extract, in service since
2026-12-06.

`bootstrap.py` reads the PBF header through `osmium fileinfo` and **refuses a
file with no replication sequence** — a raw dump carries only a timestamp, and
starting from an unknown position skips diffs silently. It then filters with
`osmium tags-filter 'nwr/<prefix>*'`, converts to XML, and streams into the
schema in dependency order with COPY batches, rebuilding way geometry and
relation centres at the end before setting `replication_state`.

Verified by `tests/test_bootstrap.py`: a PBF without a sequence is refused, a PBF
with one is parsed, `load_xml` populates the schema and honours delete elements,
and — added 2026-12-06 — a second run reports rather than fails, and `--force`
clears and reloads.

## Out of scope

- Replaying the gap (04, unchanged).
- Recovery after corruption (design §11, manual).

## Decisions taken

- **The PBF was to be kept**; bootstrap reads it and leaves it in place. That
  decision was reversed on 2026-12-06 — the file was deleted with the old
  namespace. Bootstrap still does not modify its input; there is just no local
  input to leave in place.
