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

## 3. Storage engine: PostGIS

**Decision: PostGIS as the system of record, behind an Overpass-compatible shim.**

This reverses an earlier draft that kept Overpass. The reasons for reversing are
measured, not stylistic.

### Measured size, on the real data

The current filtered extract, loaded into the schema in §4:

```
way_node         550 MB
osm_node         468 MB
osm_way          131 MB
relation_member   15 MB
osm_relation       8 MB
                 -------
                 1,192 MB
```

Against the compressed Overpass database at **3.8 GB** — PostGIS is **3.2×
smaller** for identical content.

```
                          Overpass+lz4     PostGIS
database size                3.8 GB        1.19 GB
bbox count query              ~30 ms        0.025 ms
update mechanism        update_from_dir    SQL
completeness enforced   no                 CHECK constraint
API contract            native             needs shim
```

### Why the earlier "keep Overpass" conclusion was wrong

The earlier argument was: 3.8 GB is small enough that a shim is not worth
writing. Two things changed it.

1. **The measured PostGIS size is 1.19 GB, not the 1–3 GB that was estimated.**
   The saving is 2.6 GB and, more importantly, the schema makes completeness
   *structural* rather than convention.
2. **The shim turned out to be a bounded problem.** Both consumers issue two
   query shapes (§6). That is a parser and a SQL generator, not an
   implementation of Overpass QL.

The shim is real work and is issue 07. It is justified because it buys two
things Overpass cannot give: a CHECK constraint that makes partial geometry
impossible, and SQL for every update.

### What Overpass still does better

Being honest about the cost: Overpass is a mature, tested implementation of
exactly this problem. Moving off it means owning geometry assembly, refcount
bookkeeping and OQL parsing. The mitigations are:

- the completeness rule is enforced by the database, not by code (§5);
- the shim is scoped to two query shapes and fails loudly outside them (§6);
- Overpass stays running until the new path has served production for two weeks
  (§9), and rollback is an ingress edit.

## 4. Schema

```sql
CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE osm_node (
  id        bigint PRIMARY KEY,
  version   int,
  lat       double precision NOT NULL,
  lon       double precision NOT NULL,
  tags      jsonb NOT NULL DEFAULT '{}'::jsonb,
  retained  boolean NOT NULL DEFAULT false      -- is this a root?
);
-- bbox queries only ever touch roots, which are 4,153 of 5.27M rows.
CREATE INDEX osm_node_root_bbox ON osm_node (lat, lon) WHERE retained;
CREATE INDEX osm_node_tags ON osm_node USING GIN (tags jsonb_path_ops)
  WHERE retained;

CREATE TABLE osm_way (
  id          bigint PRIMARY KEY,
  version     int,
  tags        jsonb NOT NULL DEFAULT '{}'::jsonb,
  retained    boolean NOT NULL DEFAULT false,
  node_count  int NOT NULL,                     -- refs in the current version
  geom        geometry(LineString,4326),
  CONSTRAINT way_geom_complete CHECK (
    (geom IS NULL AND NOT retained) OR
    (geom IS NOT NULL AND ST_NPoints(geom) = node_count) OR
    (geom IS NULL AND retained)                 -- held: not yet resolvable
  )
);
CREATE INDEX osm_way_geom ON osm_way USING GIST (geom) WHERE retained;

CREATE TABLE way_node (
  way_id  bigint NOT NULL REFERENCES osm_way(id)      ON DELETE CASCADE,
  pos     int    NOT NULL,
  node_id bigint NOT NULL,
  PRIMARY KEY (way_id, pos)
);
CREATE INDEX way_node_node ON way_node (node_id);

CREATE TABLE osm_relation (
  id           bigint PRIMARY KEY,
  version      int,
  tags         jsonb NOT NULL DEFAULT '{}'::jsonb,
  retained     boolean NOT NULL DEFAULT false,
  member_count int NOT NULL,
  geom         geometry(Point,4326)              -- centre, for bbox + out center
);
CREATE INDEX osm_relation_geom ON osm_relation USING GIST (geom) WHERE retained;

CREATE TABLE relation_member (
  rel_id bigint  NOT NULL REFERENCES osm_relation(id) ON DELETE CASCADE,
  pos    int     NOT NULL,
  type   char(1) NOT NULL,
  ref    bigint  NOT NULL,
  role   text    NOT NULL DEFAULT '',
  PRIMARY KEY (rel_id, pos)
);
CREATE INDEX relation_member_ref ON relation_member (type, ref);

CREATE TABLE replication_state (
  id        boolean PRIMARY KEY DEFAULT true CHECK (id),
  sequence  bigint NOT NULL,
  timestamp timestamptz NOT NULL
);

-- roots awaiting enrichment; the resolver drains this at random 60-240 s per request
CREATE TABLE enrichment_queue (
  key         text PRIMARY KEY,          -- 'way:123'
  version     int  NOT NULL,
  first_seen  bigint NOT NULL,
  attempts    int  NOT NULL DEFAULT 0,
  next_try_at timestamptz NOT NULL DEFAULT now(),
  last_error  text
);

-- roots we cannot yet complete; held, never served
CREATE TABLE held_root (
  key        text PRIMARY KEY,
  since      bigint NOT NULL,
  attempts   int NOT NULL DEFAULT 0,
  last_error text
);
```

### The `retained` flag matters more than it looks

Two independent jobs depend on it:

1. **Query performance.** Without it, a bbox count over 5.27M nodes is a
   sequential scan: **327 ms measured**. With the partial index it is
   **0.025 ms** — 13,000× faster. The planner can use a partial index only when
   it can prove the predicate, and `tags ? 'key'` does not imply
   `tags <> '{}'`, so a `retained` column is required. This was measured, not
   assumed.
2. **Orphan collection.** "Is this object still needed?" is
   `NOT retained AND NOT referenced`.

### Node geometry is deliberately not stored

An earlier draft had a generated `geometry(Point)` column on `osm_node`. Dropped
after measuring: it cost 329 MB of index plus a larger heap, and **dependency
nodes are never queried spatially** — only by id. Points are built from
`lat`/`lon` when needed. Saving: ~530 MB.

## 5. The completeness invariant

> **A retained object is never served with incomplete geometry.**

Partial geometry is undetectable by consumers. Measured: given a way with two
nodes where only one is known, `ST_MakeLine` returns

```
LINESTRING(11.3100484 48.2013781)   points=1
```

— a valid `LineString`, at a valid coordinate, in the wrong place, with no
error. It renders as a misplaced feature. The guarded form returns `NULL`,
which is a *visible* absence.

The rule, in order of precedence:

1. **Resolve first.** A root whose refs cannot all be found is not written.
   It goes into `held_root` and the cursor does not advance past it.
2. **Enforce in the database.** If a way is `retained` and has geometry, its
   point count must equal `node_count`. The CHECK constraint makes a partial
   write impossible, not merely discouraged.
3. **Never fabricate.** A reference that resolves nowhere is not replaced with a
   placeholder coordinate.

`retained` ways with `geom IS NULL` are held, and the shim filters them out of
every query. They are visible in `held_root` and in the status output.

### Measured at full scale

Loading the real filtered extract:

```
ways                       153,802
ways with complete geometry 153,802   (100%)
ways incomplete                   0
relations                    6,542
relations with centre       6,518   (99.6%)
relations incomplete            24
```

The 24 are relations whose members are **all other relations** (434 nested
members in total). Their geometry needs a second resolution pass. They are the
one real gap the schema surfaces, and they are why §7 exists.

Importantly, **zero ways were incomplete**, which confirms that
`osmium tags-filter` produces a genuinely closed set — every way's nodes are in
the extract.

## 6. The shim

`/api/interpreter` must keep working for two consumers, unchanged.

### The actual surface

Traced from the deployed consumers. `hamradiomap` sends:

```
[out:json][timeout:25];
(
  nwr["communication:amateur_radio:pota"](s,w,n,e);
  ...one line per selected key, 11 keys...
);
out count;          or          out center tags;
```

`pota-api` sends `node(s,w,n,e); out 3;`.

That is the whole grammar required:

```
[out:json] [timeout:N] ;
( selector+ ) ;
out [count | center tags | body | N] ;
```

with `selector := (node|way|relation|nwr) ["k"] | ["k"="v"] (bbox)`.

**Anything outside this must return an Overpass-shaped error, not an empty
result.** A shim that silently returns empty for unrecognised input gets a
reputation for being intermittently broken.

### Response shape

```json
{
  "version": 0.6,
  "generator": "overpass-nextgen 1.0",
  "osm3s": {
    "timestamp_osm_base": "<replication_state.timestamp>",
    "copyright": "The data included in this document is from www.openstreetmap.org. The data is made available under ODbL."
  },
  "elements": [...]
}
```

`out count` returns one element of `type: "count"` with `nodes`, `ways`,
`relations`, `total` as **strings** — that is what Overpass does and what the
consumer parses.

`out center tags` returns `{type, id, center:{lat,lon}, tags, bounds}` for ways
and relations, and `{type, id, lat, lon, tags}` for nodes.

### Performance

Measured on the real 1.19 GB database:

```
bbox + tag, ways        0.36 ms
bbox + tag, relations   0.03 ms
bbox + tag, nodes       0.025 ms   (retained partial index)
out center tags         0.4 ms
```

Comfortably faster than the current Overpass instance.

## 7. The enrichment pipeline

### Per minute

```
1. fetch diff N+1 from planet.osm.org/replication/minute
2. parse; select objects whose tag keys match the prefix        (roots)
3. for each root: refs := its complete reference list
4. MISSING := refs absent from the database                      TEST
5. if MISSING: enriched := resolve(MISSING, root)                RESOLVE
6. if anything still missing: hold the root, do not write
7. write deps then root, in one transaction                      WRITE
8. verify completeness, then cursor := N+1
```

### TEST — SQL, ~0.1 ms

```sql
SELECT 'node:'||id FROM osm_node WHERE id = ANY($1)
UNION ALL SELECT 'way:'||id FROM osm_way WHERE id = ANY($2)
UNION ALL SELECT 'relation:'||id FROM osm_relation WHERE id = ANY($3);
```

Three primary-key lookups. No bloom filter, no in-memory set, no `out ids`
round trip — the index *is* the known set. This removes a whole component from
the earlier design.

### RESOLVE — OSM API, decoupled from the write path

> **Status 2026-12-15 — moved to Overpass.** The OSM Foundation refused
> read-only API use (`policy-compliance.md` §3), and the resolver now uses the
> public Overpass instance `overpass.openstreetmap.fr`: one queued object per
> request, one dependency level, retries at 15 s doubling with ±10 s jitter,
> successful requests 60–240 s apart, one request in flight via a database
> advisory lock. The planet-PBF fallback was built and removed on 2026-12-14.
> The section below is kept as the historical OSM API design; see
> [`policy-compliance.md`](policy-compliance.md) §9 and
> [`operations.md`](operations.md#enrichment-overpass-instance-spacing-and-retries)
> for the current implementation.

External Overpass is excluded: measured HTTP 502 "at capacity" repeatedly, and
its own error page directs automated users elsewhere.

**Policy position.** The API Usage Policy says the editing API is "not for
read-only purposes or projects", and the OSM Foundation declined the project's
request. The project owner has directed continued use anyway at this volume,
with randomised 1–4 minute spacing. See
[`policy-compliance.md`](policy-compliance.md) §3. Do not describe it as
compliant anywhere.

| situation | call | measured |
| --- | --- | --- |
| ≤500 refs, same type | `GET /nodes?nodes=...` | 95 KB per 500 |
| a way | `GET /way/{id}/full` | 1.9 KB |
| a relation | `GET /relation/{id}/full` | 112 KB – 2 MB |

#### Why resolution must not run inside the write transaction

A hard minimum of **60 seconds (randomized up to 4 minutes) between request
starts** changes the structure. If resolution happened inline:

- a transaction would stay open for minutes, holding a snapshot and blocking
  autovacuum;
- the cursor would stall behind a third party's latency;
- a diff needing three lookups would occupy the writer for a quarter of an hour
  while more diffs arrive.

So resolution is moved out of the transaction entirely:

```
ingest (per diff)                      resolver (own loop)
  parse, TEST                            claim next queued root
  roots needing work -> queue            wait for a 60-240 s slot
  roots already complete -> write        fetch, verify closure
  advance cursor                         write root + collect, one transaction
```

The cursor may advance past a diff whose roots are still queued, because the
**queue row is the durable record** of outstanding work. That is equivalent to a
cursor for the no-data-loss guarantee: a crash loses nothing that is not on disk.

#### Queue

```sql
CREATE TABLE enrichment_queue (
  key        text PRIMARY KEY,          -- 'way:123'
  version    int  NOT NULL,             -- version of the object to resolve
  first_seen bigint NOT NULL,           -- sequence that introduced it
  attempts   int  NOT NULL DEFAULT 0,
  next_try_at timestamptz NOT NULL DEFAULT now(),
  last_error text
);
```

- One row per root, keyed by object. A later edit of the same root replaces the
  row and bumps `version`.
- **Staleness check on claim:** if the queued `version` is older than the
  database's current version for that object, the queued work is obsolete —
  discard it. Without this, a root edited twice in a minute could be written at
  an old version after a newer one landed.
- `next_try_at` implements backoff without blocking the limiter.

#### The limiter

A `DatabaseLimiter` consulted before every request. The slot is a single row
(`api_slot`) in the database every caller already shares, so the floor is
enforced across processes rather than within one:

```python
UPDATE api_slot
   SET next_at = greatest(now(), next_at) + interval '10.05 seconds'
 WHERE id = 1
RETURNING next_at - interval '10.05 seconds' - now()   -- how long to sleep
```

The reservation is atomic, so concurrent callers get distinct, ordered slots.
`greatest(now(), next_at)` is what stops idle time accumulating into a burst.
The 0.05 s margin over the floor covers wake-up jitter: slots spaced exactly
10.000 s were observed 3 ms apart under load, and a floor has to hold when
measured, not when intended.

This replaced an in-process `SpacedLimiter`, which was wrong in a way the
documentation had already predicted: two processes each keeping their own clock
interleave and halve the interval. The request log recorded 0.3 s gaps while
every process believed it was compliant. The in-process limiter remains for
offline use and its tests.

Two properties, both tested (`measurements.md` §14):

- **no two starts closer than the interval**, under contention;
- **no credit banking** — idle time does not accumulate a burst.

The second is the one naive token buckets get wrong, and a burst after idleness
is the worst possible behaviour for a shared service.

Reserving the slot *inside* the lock, before sleeping, is what makes it correct:
sleeping outside the lock without reserving lets several callers wake at once.

#### Constraints carried from the policy

Descriptive `User-Agent` with version and contact URL (missing → HTTP 406), a
`Referer` identifying the project, at most 2 concurrent connections (redundant
at multi-minute spacing, kept as a guard), batches of 500 (measured URI ceiling ~725;
1000 → HTTP 414), backoff honouring `Retry-After`, no writes of any kind.

At ~2-7 requests/day this is negligible load.

### WRITE — one transaction

```sql
BEGIN;
  -- deps first, in type order
  INSERT INTO osm_node ... ON CONFLICT (id) DO UPDATE ...;
  INSERT INTO osm_way  ... ON CONFLICT (id) DO UPDATE ...;
  DELETE FROM way_node WHERE way_id = $w;
  INSERT INTO way_node VALUES ...;
  -- then the root, with geometry only if complete
  UPDATE osm_way SET geom = sub.g, node_count = sub.n
  FROM (...) sub WHERE osm_way.id = sub.way_id
    AND sub.n = (SELECT count(*) FROM way_node x WHERE x.way_id = sub.way_id);
  UPDATE replication_state SET sequence=$n, timestamp=$t;
COMMIT;
```

A batch either lands entirely or not at all. There is no cursor to get stuck and
no half-written database — the failure mode that Overpass's `update_from_dir`
has and this does not.

**Ordering inside the transaction**: nodes before ways before relations before
roots. `way_node` rows are replaced wholesale for an updated way, because a
modify always carries the complete `nd` list.

## 8. Propagation: dependencies that change

When a **dependency** changes — a node moves — the roots referencing it must
follow. Measured fanout: 99.1% of nodes belong to exactly one way, mean 1.015.

```sql
-- ways containing this node
SELECT DISTINCT way_id FROM way_node WHERE node_id = ANY($1);
-- relations containing those ways
SELECT DISTINCT rel_id FROM relation_member WHERE type='w' AND ref = ANY($2);
```

Bounded depth: node → way → relation, cap 3.

### Deletion and orphan collection

When a root is **deleted** in a diff, or **demoted** (loses its matching tag),
its dependencies may no longer be needed. They must be removed if and only if
nothing else references them. This is the mirror of enrichment and it is easy to
get subtly wrong.

#### What "needed" means

An object is kept if **either**:

- it is `retained` — it is a root in its own right; or
- some retained object reaches it, directly or through the reference graph.

Anything else is collected. Collecting too little leaks disk and violates the
"only radio objects and their closures" contract. Collecting too much deletes
data that is still in use — and `update_from_dir`/round-trip re-enrichment will
not bring it back, because the object may never appear in a diff again.

#### The cascade, measured

A single-pass query over nodes is **wrong**, and so is one that ignores edges.
Both bugs were reproduced on PostGIS 3.4.

**Bug 1 — no cascade.** Two roots shared one way. Deleting the first root left
the way (correctly) because the second still referenced it. Deleting the second
root orphaned the way, but a nodes-only query deleted nothing:

```
after deleting R2:  nodes 6  ways 2  relations 2
W1 still present (leak): true
N1 still present (leak): true
```

The way leaks, and worse, its nodes leak *because* the way still references
them.

**Bug 2 — stale edges block collection.** Deleting a way without removing its
`way_node` rows left those rows behind:

```
orphaned way_node rows for deleted W1: 2
N1/N2 still present: 2
```

The node query then sees a reference from a way that no longer exists, and
retains nodes forever.

#### The correct order

Delete in **reverse dependency order**, with relations iterated to a fixed
point because relations may contain relations:

```
1. apply explicit deletes from the diff
2. mark demotions: retained := false        (do not delete yet)
3. repeat until no rows deleted:
     delete orphaned relations
4. delete orphaned ways
5. delete orphaned nodes
```

```sql
-- 3. nested relations may orphan each other; iterate
DELETE FROM osm_relation r
WHERE NOT r.retained
  AND NOT EXISTS (SELECT 1 FROM relation_member m
                  WHERE m.type = 'r' AND m.ref = r.id);

-- 4.
DELETE FROM osm_way w
WHERE NOT w.retained
  AND NOT EXISTS (SELECT 1 FROM relation_member m
                  WHERE m.type = 'w' AND m.ref = w.id);

-- 5.
DELETE FROM osm_node nd
WHERE NOT nd.retained
  AND NOT EXISTS (SELECT 1 FROM way_node wn WHERE wn.node_id = nd.id)
  AND NOT EXISTS (SELECT 1 FROM relation_member m
                  WHERE m.type = 'n' AND m.ref = nd.id);
```

**Edges must cascade.** `way_node.way_id` and `relation_member.rel_id` are
declared `ON DELETE CASCADE` so deleting an object removes its edges atomically.
Without this, bug 2 above is unavoidable and every collection pass leaves the
database inconsistent.

#### Verified behaviour

On a graph with `R3(root) → R4 → W3 → {N3, N4}` plus a retained way `W9 → N5`,
deleting `R3`:

```
relation rounds: 2      (R4 orphaned after R3 went)
ways deleted: 1         (W3)
nodes deleted: 2        (N3, N4)
final: nodes 2  ways 1  relations 0
N5 survives: true       (retained W9 needs it)
W9 survives: true       (retained)
```

And for demotion: a retained node that is also a dependency of `W20` stayed when
its tag was removed (`nodes deleted: 0`), and was collected only after `W20` was
deleted (`nodes deleted: 1`).

#### Explicit deletes from the diff

OSM maintains referential integrity: a node cannot be deleted while a way
references it, and a way cannot be deleted while a relation does. So an explicit
`<delete>` in a diff is safe to apply directly — no dependent object can still
need it.

Demotion is different and is the common case for this dataset: a POTA reference
is removed from a park without the park being deleted. That is a **modify**, not
a delete, and it must be handled by setting `retained := false` and letting the
cascade decide — never by deleting the object, because it may still be a
dependency of something else.

#### Daily sweep

The sweep is a safety net, not the mechanism:

```sql
-- must return 0
SELECT count(*) FROM osm_node n
WHERE NOT n.retained
  AND NOT EXISTS (SELECT 1 FROM way_node w WHERE w.node_id = n.id)
  AND NOT EXISTS (SELECT 1 FROM relation_member m WHERE m.type='n' AND m.ref = n.id);
```

plus the way and relation equivalents, and a dangling-reference check:

```sql
-- must return 0
SELECT count(*) FROM way_node wn
LEFT JOIN osm_node n ON n.id = wn.node_id WHERE n.id IS NULL;
```

A non-zero result means the incremental logic has a bug. Alert; do not silently
"fix" by deleting the evidence.

## 9. Bootstrap

From the existing planet PBF, sequence **7399363**, timestamp
`2026-12-03T14:58:39Z`, 94 GiB:

```
1. osmium tags-filter planet.osm.pbf 'nwr/communication:amateur_radio*' \
     -o filtered.osm.pbf          # no -R: referenced objects come along
2. load nodes, ways, relations and refs into the schema (§4)
3. build way geometry (measured 12.6 s for 153,802 ways)
4. build relation centres
5. replication_state := (7399363, 2026-12-03T14:58:39Z)
6. replay 7399364 .. upstream head through the normal pipeline
```

The replay gap was ~1,228 diffs at the time of writing.

**Measured load capacity**: the whole extract — 5,266,118 nodes, 153,802 ways,
5,442,757 way-node refs, 6,542 relations, 167,346 members — imported and
indexed to **1,192 MB** in a few minutes, with the geometry pass at 12.6 s.

**Why the PBF cannot be the resolver**: a full scan is 11–28 minutes
(measurements §4). It is a bootstrap artifact.

**PBF was to be kept.** That decision was reversed on 2026-12-06 and the file
deleted with the old namespace — see §10. Recovery now begins with a download;
nothing in the design depended on the file being local.

## 10. Disk budget

```
PostGIS database          2.3 GB     measured 2026-12-06, after two days of enrichment
replica / state            57 MB     measured
planet PBF                  0        deleted 2026-12-06 (was 94 GB)
                          ────────
total                     2.4 GB
```

The PBF was 94 GB of the 95 GB this section used to budget for. It was deleted
along with the old namespace, on the reasoning that it is reproducible from a
mirror and that a recovery artifact nobody has tested is worth less than the disk
it occupies. Re-downloading one is the first step of any re-bootstrap.

**Capacity on these volumes is not enforced.** `local-path` and
`retained-local-path` both provision a directory under
`/var/lib/rancher/k3s/storage` on the node's root filesystem and write the
requested size into the PV spec without any quota behind it. The only real limit
is free space on `/dev/md2`. Sizing a claim is therefore documentation, not a
constraint — true for this deployment's volumes and worth knowing before treating
a `5Gi` claim as a 5 GiB budget.

## 11. Decisions taken

| decision | value |
| --- | --- |
| planet PBF after bootstrap | **keep** → deleted 2026-12-06 (reversed) |
| permanently unresolvable root | **hold indefinitely**, surface in status |
| old rebuild CronJob | **remove after two weeks** of clean running |
| storage engine | **PostGIS** + Overpass-conforming shim |

## 12. What could still go wrong

| failure | effect | mitigation |
| --- | --- | --- |
| shim does not match a consumer's query | map goes blank | fixtures captured from production; soak before cutover |
| OSM API down for hours | new roots queue, cursor stalls | backoff; diffs retained and replayed |
| nested relation never resolves | 24 relations held, invisible | second resolution pass (§7); visible in `held_root` |
| partial geometry written | **wrong data, undetectable** | CHECK constraint + hold rule + post-write verification |
| node moves, root not re-emitted | stale position | §8 propagation |
| cursor advanced past a failed batch | permanent loss | cursor written inside the same transaction as the data |

## 13. Rollback

Overpass keeps running, unscathed, until the new path has served production for
two weeks. Rollback is reverting the IngressRoute to the `overpass` Service —
one edit, seconds. That is why the Overpass Deployments and database are not
touched by this design until the soak completes.
