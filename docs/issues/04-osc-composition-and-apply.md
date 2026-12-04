# 04 — OSC composition, apply, and cursor

- Status: proposed
- Blocked by: 02, 03
- Blocks: 05, 06
- Risk: **high** — this is where the completeness invariant is enforced or lost
- Size: medium-large

## Why

This is the component that decides whether the database is correct. Everything
else is plumbing around it.

Two rules govern it, and both are non-negotiable:

1. **Dependencies are applied before the object that needs them.** Otherwise
   `update_from_dir` writes a way whose nodes do not exist.
2. **A root with any unresolved reference is not applied at all.** Partial
   geometry is undetectable by consumers (design §4).

## What to build

`apply.py`:

```python
def process(config, known: KnownSet, sequence: int) -> None
```

### Algorithm

```
diff := fetch(sequence)
roots := select_roots(diff, prefix)

resolved = []                      # serialised dependency elements
held     = []                      # roots that cannot be completed

for root in roots:
    missing := [r for r in root.refs if not known.has(r)]
    if missing:
        missing = oracle.missing(config, root.refs)   # authoritative re-check
    if missing:
        try:
            resolved.extend(resolve(config, missing))
        except RefNotFound as e:
            mark_unresolvable(root, e)      # hold, do not apply
            held.append(root)
            continue
        except Exception:
            raise                            # transient: retry whole sequence

    if any ref still absent after resolve:
        held.append(root); continue
    resolved.extend([root])

if held:
    # do not apply the diff at all; retry later
    write_pending(sequence, held)
    raise RetryLater(sequence)

emit_osc(resolved)                 # nodes, ways, relations, then roots
apply(update_from_dir, sequence)
verify_completeness(sequence)      # design §4 post-apply check
write_cursor(sequence)
```

The `held` branch deserves emphasis: **the whole sequence is retried**, not
partially applied. A sequence is the atomic unit.

### OSC ordering

Emit in document order: `<create>`/`<modify>` nodes, then ways, then relations,
then the original diff's content. `update_from_dir` processes sequentially, so
ordering in the document *is* the ordering guarantee.

For a dependency that is a way, its nodes must appear before it — which means the
resolver must have returned the way's nodes too. `/full` does this; batched node
lookups do not. If a resolved way's nodes are not already known, resolve them in
a second pass, bounded to depth 4.

### Applying

```
update_from_dir --db-dir=<db> --osc-dir=<dir> --version=<diff timestamp> --flush-size=0
```

- one `.osc` file per sequence, written to a per-sequence temp dir;
- `--version` from the diff's own timestamp, which makes the database's
  `timestamp_osm_base` meaningful (the current production DB reports `""`
  because it never set this);
- never pass `--map-compression-method`; the updater reads the method from the
  database (measurements §3).

### Cursor

`state/cursor`, written **only** after the apply and the completeness check both
succeed:

```sh
printf '%s\n' "$sequence" > state/cursor.tmp && mv state/cursor.tmp state/cursor
```

Atomic rename. A cursor that is ahead of the data is unrecoverable; a cursor that
is behind merely repeats work.

### Idempotency

- create/modify: idempotent, re-applying is safe;
- delete: a repeated delete of an already-deleted object can error.

Therefore retries resume from the **last successful sequence**, and a partially
applied sequence must not be re-applied. The apply step is only ever entered with
a clean pending state.

### Completeness verification

After apply, for each root in the batch:

```
[out:json];(node(id:...);way(id:...);relation(id:...););out ids;
```

Every reference of every applied root must appear. If any does not, the sequence
is **not** committed: log the specific ids, leave the cursor, and raise. This is
the last line of defence and it is cheap — 31 ms.

### Demotion

A root that loses its matching tags, or is deleted:

- remove it from the retained set;
- then run the orphan sweep for its former dependencies (leave this to 05, but
  emit the delete here).

## Acceptance criteria

- A root whose refs are all present applies with no network call.
- A root with one missing ref resolves it and applies deps-then-root in that
  order — assert on the emitted document.
- A root with an unresolvable ref is **not applied**; the cursor does not move;
  a pending file is written.
- A transient API failure leaves the sequence retryable without partial writes.
- After a successful apply, every ref of every applied root is present
  (completeness check).
- The cursor is written atomically and equals the sequence just applied.
- `--version` is set from the diff timestamp; after applying, the database's
  `timestamp_osm_base` is non-empty and equals it.
- Re-running a failed sequence from the same starting cursor produces the same
  final state (test with a stubbed resolver that fails on the first attempt).

## Verification

```
python3 -m unittest tests.test_apply -v
python3 -m unittest discover -s tests -v
```

Rehearse against a scratch database bootstrapped by hand from the filtered PBF
(see `docs/operations.md`), replaying the three captured radio diffs and
confirming the resulting database answers the same queries as the current
production one.

## Out of scope

- Orphan collection and propagation (05).
- Bootstrap (06).

## Open decisions

- Whether to batch multiple sequences into one apply when far behind. Recommend:
  one at a time. It keeps the retry unit small and the code simple; the
  throughput cost is irrelevant at 0.45% relevance.
