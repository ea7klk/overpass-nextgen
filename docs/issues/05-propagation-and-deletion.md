# 05 — Propagation, demotion, and dependency collection

- Status: **done** — implemented, in service since 2026-12-06
- Blocked by: 04
- Blocks: 08
- Risk: **high** — collecting too little leaks; collecting too much destroys data
- Size: medium-large

## Why

Two directions, both easy to get subtly wrong.

**Propagation.** A dependency changes — a node moves — and every root referencing
it must follow. Without this the map shows the feature at its old position
forever, because nothing else will mention it again.

**Collection.** A root is deleted, or loses its tag, and its dependencies may no
longer be needed. They must go if and only if nothing else references them.

## Propagation

Measured fanout: 99.1% of nodes belong to exactly one way, mean 1.015.

```sql
SELECT DISTINCT way_id FROM way_node WHERE node_id = ANY(%s);
SELECT DISTINCT rel_id FROM relation_member WHERE type='w' AND ref = ANY(%s);
```

Bounded depth: node → way → relation, cap 3. Re-emit affected objects with their
current reference lists so their geometry and membership stay accurate.

Measured on a 20k-way subset: reverse lookup 72 ms, recompute 235 ms for 468
affected ways.

## Deletion and collection

### The rule

An object survives if **either**:

- it is `retained` — a root in its own right; or
- some retained object reaches it through the reference graph.

Everything else is collected.

Collecting too little leaks disk and breaks the "only radio objects and their
closures" contract. Collecting too much deletes data that will not come back:
the object may never appear in a diff again, so re-enrichment cannot restore it.

### The three cases

| case | trigger | action |
| --- | --- | --- |
| **Explicit delete** | `<delete>` in the diff | remove the object; edges cascade |
| **Demotion** | object no longer has a matching tag key | `retained := false`, then collect |
| **Collection** | a former dependency is now unreachable | delete in reverse dependency order |

Demotion is the common case here. A POTA reference is removed from a park; the
park is **modified**, not deleted. It may still be a dependency of something
else, so it must never be deleted on the strength of losing its tag alone.

### The algorithm

```
1. apply explicit deletes
2. mark demotions: retained := false
3. repeat until no rows deleted:
     delete orphaned relations
4. delete orphaned ways
5. delete orphaned nodes
```

Relations iterate because relations contain relations; one pass is not enough.
Ways and nodes need only one pass each, because nothing below them in the
dependency order can orphan something above it.

```sql
DELETE FROM osm_relation r
WHERE NOT r.retained
  AND NOT EXISTS (SELECT 1 FROM relation_member m
                  WHERE m.type = 'r' AND m.ref = r.id);

DELETE FROM osm_way w
WHERE NOT w.retained
  AND NOT EXISTS (SELECT 1 FROM relation_member m
                  WHERE m.type = 'w' AND m.ref = w.id);

DELETE FROM osm_node nd
WHERE NOT nd.retained
  AND NOT EXISTS (SELECT 1 FROM way_node wn WHERE wn.node_id = nd.id)
  AND NOT EXISTS (SELECT 1 FROM relation_member m
                  WHERE m.type = 'n' AND m.ref = nd.id);
```

### Two bugs this avoids, both reproduced

**No cascade.** A nodes-only query deletes nothing when a way is orphaned, and
the way's own nodes stay because the way still references them:

```
after deleting the last root referencing W1:
  W1 still present (leak): true
  N1 still present (leak): true
```

**Stale edges.** Deleting a way without removing its `way_node` rows leaves the
edges behind, so its nodes look permanently referenced:

```
orphaned way_node rows for a deleted way: 2
its nodes still present: 2
```

Both are fixed structurally: `way_node.way_id` and `relation_member.rel_id` are
`ON DELETE CASCADE`, and collection runs in reverse dependency order.

### Verified behaviour

Graph `R3(root) → R4 → W3 → {N3, N4}` plus retained `W9 → N5`. Deleting `R3`:

```
relation rounds: 2      R4 orphaned once R3 went
ways deleted: 1         W3
nodes deleted: 2        N3, N4
final: nodes 2  ways 1  relations 0
N5 survives: true       retained W9 needs it
W9 survives: true       retained
```

Demotion: a retained node that is also a dependency of `W20` stayed after its tag
was removed (`nodes deleted: 0`), and was collected only once `W20` was deleted
(`nodes deleted: 1`).

### Same transaction as the change

Collection runs in the **same transaction** as the delete or demotion that
triggered it. A separate sweep would leave a window where the database contains
objects no root needs, which violates the dataset contract even briefly.

### Daily sweep — a safety net, not the mechanism

```sql
-- each must return 0
SELECT count(*) FROM osm_node n
WHERE NOT n.retained
  AND NOT EXISTS (SELECT 1 FROM way_node w WHERE w.node_id = n.id)
  AND NOT EXISTS (SELECT 1 FROM relation_member m WHERE m.type='n' AND m.ref = n.id);
-- ...same for ways and relations

-- dangling references
SELECT count(*) FROM way_node wn
LEFT JOIN osm_node n ON n.id = wn.node_id WHERE n.id IS NULL;
```

A non-zero result is a bug in the incremental path. Alert; do not silently delete
the evidence.

## Acceptance criteria

- Deleting a root collects dependencies that only it referenced.
- Deleting a root leaves dependencies that another retained object still
  references.
- Deleting a relation that contains another relation collects the nested one,
  and iterates to a fixed point.
- Deleting an object removes its edge rows (assert zero orphaned `way_node` and
  `relation_member` rows afterwards).
- A demoted root that is still a dependency is kept, and is collected once its
  last referrer goes.
- A demoted root that nothing references is collected.
- `retained` objects are never collected, even when unreferenced.
- The collection runs in the same transaction as the triggering change.
- After a week of operation the daily sweep returns zero on all four checks.

  *Partly met, 2026-12-06. The sweep exists — `collect.sweep()` reports
  `dangling_node_refs`, `dangling_relation_members` and two more counts, and
  `status.py` treats any non-zero as a failure with a non-zero exit. What does
  not exist is anything that runs it daily: there is no CronJob, so the "daily"
  in this criterion is currently a person remembering. The elapsed-time half of
  the criterion is also unproven — the service has been ingesting for two days,
  not a week.*
- Propagation re-emits a way whose node moved, and its stored position changes.

## Verification

The commands below were `python3 -m unittest ...` until 2026-12-06, and none of
them ran a single test: the suite is pytest, so unittest collected nothing and
exited 5 (`NO TESTS RAN`). Some file names were wrong too. Corrected here.
Database tests skip themselves unless `TEST_DATABASE_URL` is set.

```
python3 -m pytest tests/test_collect.py -v
python3 -m pytest tests -q
```

Include the two leak regressions explicitly:

1. two roots sharing one way; delete both; assert the way and its nodes are gone
   and no `way_node` rows remain;
2. nested relations three deep; delete the top; assert a fixed point in ≤ depth
   rounds.

## Work done

Built 2026-12-04, in service since 2026-12-06.

`collect.py` walks relation members down through ways to nodes, collecting any
object that is not retained and no longer referenced by anything. It runs to a
fixed point, so deleting a relation that contains a relation collects the nested
one and then its ways. It is called from the writer inside the same transaction
as the change that triggered it.

The candidate narrowing matters at this scale: collection is given the set of
objects the diff could have orphaned, not the whole table, so a minutely update
does not scan 6.6M rows. `test_incremental_collect_only_touches_candidates`
pins that, and `test_incremental_collect_keeps_shared_candidates` pins that
narrowing does not collect something still referenced.

Verified by `tests/test_collect.py`, 10 tests: nested relation cascade, a shared
way surviving while any root references it, zero orphaned edge rows after a
delete, a retained object never collected even when unreferenced, and the sweep
reporting dangling references when they are deliberately introduced.

Propagation is verified from the other end in `tests/test_writer.py`:
`test_moved_node_updates_parent_way_geometry` asserts the stored geometry of a
parent way changes when one of its nodes moves.

## Out of scope

- How roots are written (04).
- Bootstrap (06).

## Open decisions

- Whether to add a FK on `way_node.node_id` → `osm_node(id)`. Recommend **no**:
  5.4M rows make the check expensive on every write, and OSM guarantees
  referential integrity, so a violation would mean our bug — better caught by the
  daily dangling-reference query than by a constraint that stalls the cursor.
