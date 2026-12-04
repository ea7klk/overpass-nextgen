# 04 — Writer: transaction, completeness, cursor

- Status: proposed
- Blocked by: 02, 03
- Blocks: 05, 06
- Risk: **high** — this is where the completeness invariant is enforced or lost
- Size: medium-large

## Why

The component that decides whether the database is correct. Everything else is
plumbing around it.

Six rules govern it:

1. **Dependencies are written before the object that needs them**, in type order
   (nodes → ways → relations → roots).
2. **A root with any unresolved reference is not written at all.** It goes into
   `held_root`.
3. **Deletes and demotions are followed by collection, in the same transaction.**
   See 05 for the collected-set algorithm; this issue owns calling it.
4. **The cursor advances in the same transaction as the data.** There is no
   window where the cursor is ahead of what was written.

## What to build

`writer.py`:

```python
def process(config, sequence: int) -> None
```

### Algorithm

```
diff := fetch(sequence)
roots := select_roots(diff, prefix)          # includes demotions, marked
deleted := select_deletes(diff)              # explicit <delete> elements

to_write = []          # (kind, object) in dependency order
held     = []

for obj in deleted:
    to_apply.append(("delete", obj))         # edges cascade

for root in roots:
    missing := test(config, root.refs)          # SQL, 0.1 ms
    if missing:
        enqueue(tx, root)                       # durable, paced by 03
        continue                                # do not write it yet
    to_write.append(root)

with transaction() as tx:
    apply_deletes(tx, deleted)                  # edges cascade
    write_all(tx, to_write)                     # deps first, then roots
    demote(tx, [r for r in roots if r.demoted]) # retained := false
    build_geometry(tx, touched_way_ids)
    collect(tx)                                 # 05: relations->ways->nodes
    seed_held(tx, held)
    tx.set_state(sequence, diff.timestamp)      # cursor, same transaction
verify(config, roots, deleted)                  # post-commit check
```

Note the cursor write is **inside** the transaction. If the write rolls back, so
does the cursor. This is the property Overpass's `update_from_dir` cannot offer.

**Resolution does not happen here.** A root needing enrichment is enqueued and
the cursor advances anyway — the queue row is the durable record of outstanding
work, which is equivalent to a cursor for the no-data-loss guarantee. The reason
is the 10-second request floor (03): resolving inline would hold a transaction
open for 10-30 seconds and stall the whole pipeline behind a third party.

### TEST

```sql
SELECT 'node:'||id FROM osm_node WHERE id = ANY(%s)
UNION ALL SELECT 'way:'||id FROM osm_way WHERE id = ANY(%s)
UNION ALL SELECT 'relation:'||id FROM osm_relation WHERE id = ANY(%s);
```

Three primary-key lookups. The result set is the refs that **exist**; the missing
set is the difference. No in-memory known-set, no `out ids` round trip.

### WRITE

Upserts, in dependency order, all in one transaction:

```sql
INSERT INTO osm_node (id, version, lat, lon, tags, retained)
VALUES (...) ON CONFLICT (id) DO UPDATE SET
  version = EXCLUDED.version, lat = EXCLUDED.lat, lon = EXCLUDED.lon,
  tags = EXCLUDED.tags, retained = EXCLUDED.retained;

-- a modify carries the complete nd list, so replace wholesale
DELETE FROM way_node WHERE way_id = ANY(%s);
INSERT INTO way_node (way_id, pos, node_id) VALUES (...);

INSERT INTO osm_way (id, version, tags, retained, node_count)
VALUES (...) ON CONFLICT (id) DO UPDATE SET ...;
```

### Geometry, guarded

Only after the refs are in place, and only for ways whose join is complete:

```sql
UPDATE osm_way w SET geom = s.g
FROM (
  SELECT wn.way_id, ST_MakeLine(n.geom ORDER BY wn.pos) g
  FROM way_node wn
  JOIN (SELECT id, ST_SetSRID(ST_MakePoint(lon,lat),4326) geom FROM osm_node) n
    ON n.id = wn.node_id
  WHERE wn.way_id = ANY(%s)
  GROUP BY wn.way_id
  HAVING count(*) = (SELECT count(*) FROM way_node x WHERE x.way_id = wn.way_id)
) s
WHERE w.id = s.way_id;
```

A way that fails the `HAVING` keeps `geom = NULL`, and the CHECK constraint plus
the shim's `geom IS NOT NULL` filter keep it out of every response.

Relation geometry is the centre of collected member geometry; relations whose
members are all relations need the second pass described in 05.

### Deletes and demotions

**Explicit delete** — the object is gone upstream. OSM guarantees that nothing
still references it (a node cannot be deleted while a way uses it), so a direct
delete is safe and the edge rows cascade away.

```sql
DELETE FROM osm_node WHERE id = ANY(%s);
DELETE FROM osm_way  WHERE id = ANY(%s);   -- way_node rows cascade
DELETE FROM osm_relation WHERE id = ANY(%s); -- relation_member rows cascade
```

**Demotion** — the object still exists but no longer carries a matching tag key.
This is a **modify**, not a delete, and it is the common case here: a POTA
reference is removed from a park while the park stays. Set the flag and let
collection decide:

```sql
UPDATE osm_way SET retained = false, tags = %s WHERE id = %s;
```

Never delete on the strength of losing a tag. The object may still be a
dependency of another root, in which case it must stay.

**Collection** then runs for both cases, in the same transaction, using the
reverse-dependency-order algorithm in 05. Getting the order wrong leaks
dependencies; getting it too aggressive deletes objects that are still needed and
cannot be re-fetched.

### Held roots

```sql
INSERT INTO held_root (key, since, attempts, last_error)
VALUES (%s, %s, 1, %s)
ON CONFLICT (key) DO UPDATE SET
  attempts = held_root.attempts + 1, last_error = EXCLUDED.last_error;
```

Held roots are **retried every cycle**. Decision taken: a permanently
unresolvable root is held indefinitely and surfaced in status, never written
incomplete and never silently dropped.

### Verify

After commit, confirm each applied root has all its refs present. A failure here
means the transaction wrote something inconsistent — log loudly, and do not
advance any further until investigated.

## Acceptance criteria

- A root whose refs are all present applies with no network call.
- A root with one missing ref resolves and writes deps-then-root in that order.
- A root with an unresolvable ref is **not written**, appears in `held_root`, and
  the cursor does **not** advance past it.
- An explicit delete removes the object and its edge rows in one transaction.
- A demotion sets `retained = false` and does **not** delete the object.
- After a delete or demotion, collection has run: no non-retained object remains
  unreferenced, and no orphaned `way_node`/`relation_member` rows remain.
- A demoted object that another retained object still references is kept.
- The cursor and the data are committed atomically: a simulated failure after the
  data write but before commit leaves neither.
- After a successful batch, every ref of every applied root is present.
- The CHECK constraint is never violated — test by forcing an incomplete way and
  asserting the transaction aborts.
- Re-running a failed sequence from the same cursor produces the same final state.
- A way whose nodes are only partly known has `geom IS NULL` and is excluded from
  a query that filters on `geom IS NOT NULL`.

## Verification

```
python3 -m unittest tests.test_writer -v
python3 -m unittest discover -s tests -v

# the constraint must actually fire
psql "$DATABASE_URL" -c "UPDATE osm_way SET retained=true, geom=ST_GeomFromText('LINESTRING(0 0,1 1)',4326) WHERE id=<way with node_count=3>;"
# expect: ERROR: new row violates check constraint "way_geom_complete"
```

## Out of scope

- The collection algorithm itself and propagation (05). This issue calls it and
  owns the transaction boundary.
- Bootstrap (06).

## Open decisions

- Batch size. Recommend one sequence per transaction. Throughput is irrelevant at
  0.45% relevance; a small retry unit is worth more.
