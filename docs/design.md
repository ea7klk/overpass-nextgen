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
  way_id  bigint NOT NULL,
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
  rel_id bigint  NOT NULL,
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

### RESOLVE — OSM API

External Overpass is excluded: measured HTTP 502 "at capacity" repeatedly, and
its own error page directs automated users elsewhere.

**Policy caveat, unresolved.** The OSM API Usage Policy states that the editing
API is "provided in order to edit the map data, **not** for read-only purposes or
projects". This resolver is read-only. At ~2-7 requests/day it cannot affect
service levels, but the sentence is categorical and the policy's own remedy is to
discuss the requirement with the OSMF Operations Working Group before starting.
That contact is a **gate on issue 03**, and the full analysis — including the
fallbacks if the answer is no — is in
[`policy-compliance.md`](policy-compliance.md).

The design proceeds on the assumption that a small, well-identified, read-only
use will be acceptable once described to the OWG. That assumption is not yet
confirmed by them.

| situation | call | measured |
| --- | --- | --- |
| ≤500 refs, same type | `GET /nodes?nodes=...` | 95 KB per 500 |
| a way | `GET /way/{id}/full` | 1.9 KB |
| a relation | `GET /relation/{id}/full` | 112 KB – 2 MB |

Constraints, from OSM's policy: descriptive `User-Agent` including version and a
contact URL (missing → HTTP 406), a `Referer` identifying the project, **max 2
concurrent connections**, batches of 500 (measured ceiling ~725; 1000 → HTTP
414), backoff honouring `Retry-After`, and no writes of any kind. The compliance
checklist is [`policy-compliance.md`](policy-compliance.md) §7.

At ~2–7 calls/day this is nowhere near "heavy use".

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

### Orphans

When a root is demoted or deleted:

```sql
DELETE FROM osm_node n
WHERE NOT n.retained
  AND NOT EXISTS (SELECT 1 FROM way_node w WHERE w.node_id = n.id)
  AND NOT EXISTS (SELECT 1 FROM relation_member m WHERE m.type='n' AND m.ref = n.id);
```

Same batch as the delete, so the database is never briefly inconsistent. A daily
sweep reports violations; it should always find zero.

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

**PBF is kept.** Decision taken: it stays for recovery and periodic repair.

## 10. Disk budget

```
PostGIS database          1.19 GB    measured
replica / state           <100 MB
planet PBF                 94 GB      kept by decision
                          ────────
total                     95 GB
```

Against 436 GB with 170 GB free. The PBF dominates, and that is a deliberate
choice — it is the only independent recovery source.

## 11. Decisions taken

| decision | value |
| --- | --- |
| planet PBF after bootstrap | **keep** |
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
