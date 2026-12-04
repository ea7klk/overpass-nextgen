# 06 — Bootstrap from the planet PBF

- Status: proposed
- Blocked by: 04
- Blocks: 07
- Risk: medium — a wrong baseline means every later diff is applied to the wrong state
- Size: small-medium

## Why

The pipeline needs a starting state. It exists already:

```
/srv/overpass-radio/planet/planet.osm.pbf
  sequence 7399363, timestamp 2026-12-03T14:58:39Z, 100,357,531,085 bytes
```

Bootstrap turns that into a filtered, compressed database with a cursor, and then
the normal pipeline takes over.

## What to build

`bootstrap.py` and a one-shot Job manifest.

### Steps

```
1. read the PBF header: sequence S, timestamp T
   refuse if S is absent  -- a raw dump has only a timestamp, and starting from
                             an unknown position silently skips diffs
2. osmium tags-filter <pbf> 'nwr/<prefix>*' -o filtered.osm.pbf   (no -R)
3. osmium cat filtered.osm.pbf -o filtered.osm
4. update_database --db-dir=<slot> --meta=no \
     --map-compression-method=lz4 --version=T < filtered.osm
5. write state/cursor = S
6. delete the intermediates
```

Step 4 is the only expensive one: measured 92 s for the current filtered extract
(1.26 GB XML). Extraction is ~2 s. Total well under 5 minutes plus PBF scan time.

### Sequencing with the existing database

The slot must be one the API pods are not serving. Publish through the existing
`building-slot` / `ready-slot` markers so the standby pod activates it and the
active one retires. This mechanism already exists and works
(`docker/overpass/entrypoint.sh` in the current repository) — reuse it rather
than inventing a second cutover protocol.

### After bootstrap

The cursor is at S, upstream is at some N > S. The normal pipeline replays
S+1..N. At the time of writing that gap was **1,228 diffs**, costing roughly
10-20 minutes, overwhelmingly download time.

Nothing special is needed for the replay: it is the same code path that runs
forever after.

### Idempotency

- `--dry-run` prints the sequence, timestamp, and expected counts, writes nothing.
- A second run without `--force` exits 0 with "already bootstrapped".
- A run that fails mid-import leaves the previous database untouched: import into
  a scratch directory, then move it into place.

## Acceptance criteria

- A PBF with no sequence number is refused with a message explaining why and
  naming recovery.
- `--dry-run` writes nothing and reports S, T, and the upstream gap.
- After a real run: `state/cursor == S`, and the database's `timestamp_osm_base`
  is `T` (not empty — this is the bug in the current system).
- The database is compressed: size under 6 GB, not ~30 GB.
- Retained object counts match `osmium tags-filter` output for the same prefix.
- Interrupting the import leaves no partially-imported slot marked ready.
- Re-running without `--force` is a no-op.

## Verification

```
python3 -m unittest tests.test_bootstrap -v
python3 -m unittest discover -s tests -v
```

End-to-end rehearsal, on a copied PBF or a smaller extract, before touching the
live slot:

```sh
du -sh <slot>                       # expect < 6G
cat state/cursor                    # expect 7399363
# compare a known bbox against the current production answer
```

## Out of scope

- Replaying the gap (that is 04, unchanged).
- Recovery after corruption (design §11, manual).

## Open decisions

- Whether the PBF is deleted after bootstrap. 94 GB. Recommend keeping it for at
  least a month so recovery does not require a re-download.
