# 05 — Propagation of dependency changes

- Status: proposed
- Blocked by: 04
- Blocks: 07
- Risk: medium — silent staleness if omitted; silent data loss if done wrong
- Size: medium

## Why

04 handles a root that changes. This handles the other direction: a **dependency**
changes and the root that references it must follow.

A node moves. Every way containing that node must be re-emitted, and every
relation containing those ways. Without this the map shows the feature at its old
position forever, because nothing else will ever mention it again.

The same issue covers the opposite: a root is demoted or deleted, and the
dependencies only it needed should be removed.

## What to build

### Dependents

```python
def dependents(config, keys: list[str]) -> list[str]:
    """Return objects referencing any of these keys."""
```

Against the local database:

```
[out:json];
(
  way(bn:<node_id>);
  relation(bw:<way_id>);
);
out ids;
```

Bounded depth: node → way → relation. Measured fanout is 1.015 on average, and
99.1% of nodes belong to exactly one way (measurements §9), so this is almost
always one hop. Cap at depth 3 and log if the cap is hit.

### When to propagate

After applying a diff, for each **dependency** object in it that is not also a
root:

1. find its dependents;
2. re-emit those dependents, with their current full reference lists;
3. recurse one level for relations.

Re-emitting a way requires its nodes to be present — they are, because it was a
dependency that already existed. If not, this is a completeness violation; raise.

### Orphan collection

When a root is demoted or deleted, its dependencies may now be unreferenced:

```
[out:json];
(
  node(id:<candidates>);
);
out ids;
```

then confirm no way or relation references them. Delete those and only those.

Rules:

- never delete an object that is itself a root;
- never delete an object still referenced by any retained way or relation;
- run this as part of the same batch as the delete, not as a separate sweep,
  so the database never has a window where a needed node is gone.

**A periodic full sweep is a safety net, not the mechanism.** It should find
nothing; if it finds something, the incremental logic has a bug and that is worth
knowing. Run it daily and alert on a non-zero result.

## Acceptance criteria

- Moving a node re-emits the way containing it, and the way's geometry reflects
  the new position.
- A node in two ways re-emits both.
- A way in a relation re-emits the relation at depth 2.
- Depth is capped and a cap hit is logged rather than silently truncated.
- Deleting a root removes dependencies only it referenced, and leaves shared ones.
- Deleting a root never removes another root, even if unreferenced.
- The daily sweep returns zero orphans after a week of operation.
- Propagation does not fire for dependency objects that also appear as roots in
  the same diff (they are already handled).

## Verification

```
python3 -m unittest tests.test_propagate -v
python3 -m unittest discover -s tests -v
```

Rehearsal: take the production database, move a known POTA node by a small amount
via a synthetic diff, and confirm the containing way's stored geometry changes.
Restore afterwards by re-applying the original coordinates.

## Out of scope

- Changing how roots are applied (04).
- The bootstrap (06).

## Open decisions

- Whether orphan collection should be immediate (same batch) or deferred to the
  daily sweep. Recommend immediate — a deferred delete leaves an object in the
  database that no root needs, which violates the "only radio objects and their
  closures" contract, even temporarily.
