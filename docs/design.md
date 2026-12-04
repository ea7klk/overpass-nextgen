# Design

## 1. What is stored

Only this:

- every OSM object with a tag key starting `communication:amateur_radio`
  (the **roots**);
- every object transitively referenced by a root — nodes of ways, members of
  relations, nodes of those ways, and so on (**dependencies**).

Nothing else. A node is present because some retained object needs it, not
because it exists in OSM.

## 2. Why this is hard

A minutely diff is a delta, not a state. When a root is edited, the diff contains
its complete reference list but usually not the referenced objects:

| sequence | type | refs | already local | needed enriching |
| --- | --- | --- | --- | --- |
| 7397922 | way | 9 | 0 | 9 |
| 7398871 | way | 28 | 28 | 0 |
| 7397816 | relation | 15 members | 0 | 15 |

76% of references were already local in the way cases. The rest are objects last
touched years ago, present in no diff we will ever receive again.

So there are exactly two operations, with wildly different costs:

- **TEST** — "which of these refs do I lack?" Runs on every arriving root. Must
  be local and cheap.
- **RESOLVE** — "give me these specific objects." Runs rarely. May be a network
  call.

Conflating them is what makes systems like this slow or fragile.

## 3. Storage engine: Overpass with lz4 map compression

**Decision: keep Overpass. Do not move to PostGIS or osm2pgsql for this
workload.**

### The numbers

| engine | size | API change needed | updates |
| --- | --- | --- | --- |
| **Overpass + lz4** | **3.8 GB measured** | **none** | `update_from_dir`, verified on compressed DB |
| PostGIS, filtered schema | ~1-3 GB (estimated) | Overpass-QL shim (~600 lines) | SQL |
| osm2pgsql | ~890-1082 GB | none | mature |

### Why not osm2pgsql

The flat node file alone is ~110 GB and cannot be pruned; the middle tables must
persist for updatability. Total ~890-1082 GB against a 436 GB disk and 62.7 GiB
RAM. Ruled out by arithmetic, not preference. Detail in
[`measurements.md`](measurements.md) §10.

### Why not PostGIS

PostGIS would be 2-3x smaller and I do not dispute that. But:

1. it requires a shim that implements enough Overpass QL to keep
   `hamradiomap` and `pota-api` working — a new component with its own failure
   modes and its own compatibility surface;
2. it means reimplementing geometry assembly, and §4 below shows that assembly
   has a failure mode which produces *silently wrong* output. Overpass's
   `update_from_dir` at least has a well-defined behaviour we can test against;
3. the saving is ~1.5 GB on a node with 173 GB free.

**3.8 GB is not a problem worth rewriting the engine for.** That is the whole
argument. If the database were 30 GB, or the disk were tight, the balance would
change — and if PostGIS is wanted later, the enrichment design in §5 does not
change at all, because it is engine-agnostic.

## 4. The completeness invariant

> **An object is either complete or absent. Never present-but-incomplete.**

This is not stylistic. Partial geometry is undetectable by consumers.

Measured: given a way with two nodes where only one is known, `ST_MakeLine`
returns

```
LINESTRING(11.3100484 48.2013781)   points=1
```

— a valid `LineString`, at a valid coordinate, in the wrong place, with no
error. It renders on the map as a misplaced feature. The guarded form returns
`NULL`, which is a *visible* absence.

For Overpass the same risk exists: `update_from_dir` accepts a way whose nodes
are missing, storing it in a state whose rendering is undefined.

Therefore:

- an arriving root whose references cannot all be resolved is **not applied**;
- it stays queued, and the cursor does not advance past it;
- the database never contains a root with a dangling reference.

The cost of this rule is latency on first sight of a genuinely new object. The
cost of breaking it is wrong data that nobody can detect.

### Enforcing it

Two checks, both cheap, run after every batch:

```sql
-- 1. every reference resolves
SELECT count(*) FROM refs r
LEFT JOIN objects o ON o.key = r.target
WHERE o.key IS NULL;                       -- must be 0

-- 2. every way's geometry matches its reference count
SELECT count(*) FROM ways
WHERE geom IS NOT NULL AND ST_NPoints(geom) <> node_count;   -- must be 0
```

Overpass has no SQL surface, so the equivalent is a query-time check: after
applying, issue `out ids` for the batch's objects and confirm each reference is
present. This is the same 31 ms mechanism used for TEST.

## 5. The enrichment pipeline

### Per minute

```
1. fetch diff N+1 from planet.osm.org/replication/minute
2. parse; select objects whose tags match the prefix        (roots)
3. for each root: refs := its complete reference list
4. MISSING := refs for which the local DB has no object     TEST
5. if MISSING is empty:  apply root                          fast path, 76%
6. else:  enriched := resolve(MISSING, root)                 RESOLVE
          emit OSC: resolved deps first, then root
          apply
7. post-apply completeness check
8. cursor := N+1
```

### TEST

One batched query against the local instance:

```
[out:json];
(
  node(id:1,2,3,...);
  way(id:...);
  relation(id:...);
);
out ids;
```

Measured: **31 ms** for a mixed batch, no network, no rate limit, and it
correctly omits ids that do not exist. Zero disk cost — the database that must
exist anyway is the oracle.

Batch size: at most 500 ids per query to stay clear of URI limits.

### RESOLVE

**Source: the OSM API.** Not external Overpass (§6).

Strategy by root type:

| root | missing refs | call | measured cost |
| --- | --- | --- | --- |
| way | nodes | `GET /nodes?nodes=<≤500>` | 95 KB for 500 |
| way | many | `GET /way/{id}/full` | 1.9 KB |
| relation | ways/nodes/relations | `GET /relation/{id}/full` | 112 KB - 2 MB |

`/full` resolves the closure **server-side**. A relation with 648 member ways and
8,000 nodes came back as one 2 MB response. This replaces a hand-written
recursive walk and cannot get the traversal order wrong.

Requirements, from OSM's usage policy:

- a descriptive `User-Agent` identifying the application (requests without one
  are rejected with HTTP 406 — observed);
- **maximum 2 concurrent connections**;
- bulk users are directed to set up their own data server. At ~2-7 requests/day
  we are nowhere near that, but the design must not become bulk.

### Apply

`update_from_dir --db-dir=<slot> --osc-dir=<dir> --version=<diff timestamp>
--flush-size=0`, verified working on a compressed database.

**The `--version` parameter matters.** The current production database reports
`"timestamp_osm_base": ""` because its import never passed `--version`. Setting
it from the diff timestamp makes the database's reported freshness real.

Ordering inside the emitted OSC: create/modify **nodes**, then **ways**, then
**relations**, then the root. `update_from_dir` processes in document order, so a
way can never be applied before the nodes it needs.

### Cursor and failure handling

```
state/cursor                 sequence fully applied
state/pending/<seq>.osc      enriched but not yet applied
```

- apply succeeds → write cursor, delete pending;
- apply fails → keep pending, retry with backoff, cursor does not move;
- resolution fails → keep pending, retry; after N attempts mark the object
  unresolvable and **hold** (do not apply it incomplete).

Holding is correct because the object will not silently disappear from OSM; it
will be edited again, and if it is not, it was probably deleted. A periodic sweep
re-tests held objects and drops those deleted upstream.

**Note on idempotency:** `update_from_dir` is idempotent for create/modify (same
input, same result) but a repeated `<delete>` of an already-deleted object can
error. Retries must therefore resume from the last successful sequence, not
re-apply a batch that partially succeeded.

## 6. Why not external Overpass

Measured, repeatedly:

```
overpass-api.de  -> HTTP 502
  "This Overpass API server is currently at capacity.
   All query workers are busy and the request queue is full."
  "For heavy or automated use, run a local Overpass API instance"
```

Its own error page directs automated users elsewhere. `overpass.private.coffee`
returned HTML error bodies. Building enrichment on a service that fails under
load, with no SLA and an explicit discouragement of automation, would make the
pipeline's correctness depend on someone else's capacity.

The OSM API is the service that exists for this purpose, was reliable across
every call, and is faster.

## 7. Propagation: dependencies that change

When a **dependency** changes — a node moves — every root that references it must
be updated too. This is the other direction, and it needs a reverse index.

The filtered database answers it directly:

```
way(bn:<node_id>);       out ids;    ways containing this node
relation(bw:<way_id>);   out ids;    relations containing this way
```

Bounded depth: node → way → relation. Fanout is tiny — measured 99.1% of nodes
belong to exactly one way, mean 1.015 — so this is almost always one hop.

Without this step the database drifts: a node moves, the way's cached geometry
(or its member lookup) goes stale, and the map shows the feature in its old
position indefinitely.

## 8. Bootstrap

From the existing planet PBF (sequence 7399363):

```
1. osmium tags-filter planet.osm.pbf 'nwr/communication:amateur_radio*' \
     -o filtered.osm.pbf
   (no -R: referenced objects are exactly what we want)
2. osmium cat filtered.osm.pbf -o filtered.osm
3. update_database --db-dir=<slot> --meta=no --map-compression-method=lz4 \
     --version=<pbf header timestamp> < filtered.osm
4. cursor := 7399363
5. replay diffs 7399364 .. upstream-head through the normal pipeline
```

Step 5 covers the ~1,200-1,300 diff gap between the snapshot and now. Because
every one of those diffs goes through the enrichment pipeline, any object that
gained a radio tag during the gap is picked up — including its dependencies,
which the pipeline resolves the same way it will forever after.

**Why the PBF is enough as a base.** The snapshot at sequence S contains the
complete current state of the planet at S. Every subsequent change is in a diff
≥ S+1, which we replay. There is no change we can miss.

**Why the PBF cannot be the resolver.** A full scan is 11-28 minutes
(`measurements.md` §4). It is a bootstrap and recovery artifact, not a lookup
index.

**After bootstrap the PBF is not needed for operation.** It can be deleted to
reclaim ~94 GB, at the cost of requiring a re-download for recovery. Recommend
keeping it until the system has run cleanly for a month.

## 9. Disk budget

```
Overpass DB (lz4)          3.8 GB      measured
replica / pending state   <100 MB
PBF, during bootstrap      94 GB       deletable afterwards
PBF after deletion          0
                          ─────────
steady state              ~4 GB
```

Against 436 GB with 173 GB free. Comfortable, and small enough that a blue/green
rebuild can hold two copies during a maintenance cutover.

## 10. What could still go wrong

| failure | effect | mitigation |
| --- | --- | --- |
| OSM API down for a long period | new roots queue, cursor stalls | backoff; the diff is retained and replays later |
| OSM API changes its rate policy | enrichment throttled | 2 connections, descriptive UA, ~7 req/day |
| A reference never resolves | one root held indefinitely | sweep; drop if the object is deleted upstream |
| Diff gap larger than the PBF's age | cannot bootstrap forward | recovery: re-download PBF (§11) |
| Partial geometry applied | **wrong data, undetectable** | §4 invariant + post-apply check |
| Node moves, root not re-emitted | stale position | §7 propagation |
| Cursor advanced past a failed batch | permanent data loss | cursor written only after verified apply |

## 11. Recovery

Manual only, never scheduled:

- **database corrupt** → rebuild from the PBF (bootstrap §8), replay forward.
  Cost: a 92 s import plus the diff gap.
- **PBF missing or too old** → re-download the planet dump, `pyosmium-up-to-date`
  it forward, then bootstrap. Cost: ~90 GB download.
- **cursor lost** → compare the database's `osm_base_version` with the diffs
  available; re-anchor conservatively (replaying diffs is safe for
  create/modify, and re-anchoring too far forward is what loses data).

## 12. Open decisions

1. **Keep or delete the planet PBF after bootstrap.** 94 GB. Recommend keep for
   a month, then decide.
2. **What to do with a permanently unresolvable root.** Hold (recommended) or
   drop after N days.
3. **Whether to keep the four-hourly rebuild.** Under this design it is
   unnecessary and actively harmful (it would rebuild uncompressed). Recommend
   removing it once the incremental path has run cleanly for two weeks.
4. **PostGIS later?** The enrichment design is engine-agnostic. If the 3.8 GB
   ever becomes a problem, the pipeline is unchanged and only the writer
   changes.
