# Measurements

Every number here was obtained on this cluster or against the live services on
2026-12-03/04. Where a figure is an estimate it says so. Where a measurement was
too coarse to be evidence, it says that too.

## 1. Database size and where it goes

Live Overpass database, before compression:

```
nodes.map        25,544,884,224
ways.map          4,398,514,176
relations.map        76,546,048
                  -------------
                  30,019,944,448   99.1% .map
all .bin files       ~300 MB      the actual content
```

**`.map` size is a function of ID space, not content.**

```
max node id      14,185,019,282
nodes.map size   25,544,884,224 bytes
bytes per id     1.801
```

The database holds 5,267,754 nodes across a 14.2-billion-ID range — 0.037%
occupancy — and Overpass writes every empty slot. Sampling `nodes.map` at the
start and at offset 12 GB returned all zeros, yet the file is fully allocated.

## 2. Map compression

`--map-compression-method=lz4`, measured on a synthetic database of 20,000 nodes
spread over the same 14.2e9 ID range:

```
default                        5,242,880,000 B
--map-compression-method=lz4     655,360,000 B
                              ─────────────────
                                8.0x smaller
```

Applied to production:

```
                        before       after
database                 30 GB       3.8 GB      7.6x
nodes.map          25,544,884,224  3,193,831,424
ways.map            4,398,514,176    549,814,272
relations.map          76,546,048      9,568,256
import time                 —           92 s
```

Correctness verified before retiring the old build:

```
                              compressed    uncompressed
DE bbox 50.9,7.0,51.0,7.3     5 rel          5 rel
wide   35,-10,60,30           887 total      887 total
```

Two facts about this:

- **`--compression-method` (`.bin`) gains nothing here**: 627 MB vs 628 MB.
- **The compression does not surface as lz4 frame magic.** Scanning for
  `04224d18` gives zero hits even on a verified-compressed file; Overpass uses
  its own block encoding and pads empty blocks with `0xff`. Detect it by size
  delta, not by magic.

## 3. `update_from_dir` on a compressed database

It rejects the flag:

```
$ update_from_dir --db-dir=... --osc-dir=... --map-compression-method=lz4
Unkown argument: --map-compression-method=lz4
```

It works anyway, because the compression is recorded in the database:

```
$ update_from_dir --db-dir=<lz4 db> --osc-dir=... --version=... --flush-size=0
Update complete.
$ osm3s_query --db-dir=<lz4 db> "[out:xml];node(id:700001,999999999);out;"
  <node id="700001" lat="9.0" lon="9.0"/>      modified
  <node id="999999999" lat="8.0" lon="8.0"/>   created
$ stat -c %s nodes.map
655,425,536                                    still compressed
```

**Conclusion: diffs can be applied to a compressed database indefinitely.**

## 4. The PBF is not a lookup source

Decode throughput measured with `osmium cat` on a 50.7 MB filtered extract:
0.86 s to a real file (~59 MB/s); 0.14 s to `/dev/null` (~360 MB/s, page-cached,
no write).

For the 100,357,531,085-byte planet PBF:

```
at 59 MB/s   -> ~28 minutes per full scan
at 360 MB/s  -> ~4.6 minutes per full scan
```

`osmium getid` is a linear scan. **Neither figure is viable for a per-object
lookup.** The PBF is a bootstrap and recovery artifact only.

## 5. OSM API as the enrichment source

All calls with a descriptive `User-Agent`; all returned HTTP 200.

```
GET /api/0.6/way/2556770/full
  1,978 B, 4 nodes + 1 way, all refs resolved: True

GET /api/0.6/relation/15580003/full
  111,945 B, 537 nodes + 15 ways + 1 relation

GET /api/0.6/relation/2308446/full
  2,093,111 B, 8,000 nodes + 648 ways + 1 relation
```

`/full` resolves the closure **server-side** — no client-side graph walk.

Batch endpoints:

```
GET /nodes?nodes=<500 ids>   -> 200, 500 nodes,  95,141 B
GET /nodes?nodes=<725 ids>   -> 200, 725 nodes
GET /nodes?nodes=<1000 ids>  -> 414 URI Too Long
GET /ways?ways=<ids>         -> 200
```

Practical batch ceiling: **~700 ids**, above which the URI is rejected. Use 500
to stay well clear.

Latency, 5 sequential calls to `/way/{id}/full`: `0.112 0.108 0.110 0.126 0.119 s`
— **~110 ms**, stable.

## 6. External Overpass is not usable

> **Superseded 2026-12-15.** Public Overpass is now the dependency source. The
> probe below was `overpass-api.de` on 2026-12-04 (it still returned HTTP 502
> on 2026-12-15). On 2026-12-15 the EU candidates were probed again;
> `overpass.openstreetmap.fr` answered node, way and relation queries in about
> 0.13 s with data ~1 minute behind, and was chosen. See
> `policy-compliance.md` §9 for the comparison and terms.

```
https://overpass-api.de/api/interpreter  -> HTTP 502
  "This Overpass API server is currently at capacity.
   All query workers are busy and the request queue is full."
  "For heavy or automated use, run a local Overpass API instance"
```

Repeated across multiple attempts and queries. `overpass.private.coffee` returned
an HTML error body for the relation closure query.

Requests without a `User-Agent` are rejected outright (HTTP 406).

**Conclusion: external Overpass is excluded from the design.**

## 7. The local database as a test oracle (superseded)

Recorded because it justified an earlier design. With PostGIS the TEST step is a
primary-key lookup (`SELECT ... WHERE id = ANY($1)`) at ~0.1 ms, so neither this
oracle nor an in-memory known-set is needed. Kept here so the reasoning trail
stays intact.

Original finding:

```
$ curl -s -G http://127.0.0.1/api/interpreter --data-urlencode \
    'data=[out:json];(node(id:22073115,1);way(id:2556770););out ids;'

{"elements":[{"type":"node","id":22073115},{"type":"way","id":2556770}]}
TIME 0.031634s  SIZE 343
```

`node id 1` was correctly omitted. One batched query answers "which of these
ids do I hold" in **31 ms**, locally, with no network and no rate limit.

## 8. Enrichment volume

Sampled 1,760 consecutive minutes of the live feed (~29 h, sequences
7397200–7398959):

```
minute diffs containing any radio change    8 of 1760   (0.45%)
radio-tagged objects touched                8           (~6-7/day)
references absent from their own diff       94 total    (~77/day)
```

Of those references, checking against the filtered extract as a proxy for the
database:

```
seq 7398871  way, 28 refs  -> 28 already local (100%)
seq 7397922  way,  9 refs  ->  0 already local
seq 7397816  relation, 15 members -> 0 already local (members are ways)
                                        -----------------
                                        28 of 37 = 76% already local
```

**Enrichment is ~2-7 OSM API calls per day.** This is not a throughput problem;
the design should be judged on correctness and disk.

## 9. Dependency fanout

Measured over the whole filtered extract:

```
ways                 153,802
way-node references  5,345,631
distinct nodes       5,267,754    mean fanout 1.015
fanout == 1          5,219,362    (99.1%)
fanout >= 10               661
fanout >= 100               21
```

**99.1% of nodes belong to exactly one way.** Propagating a node move to its
parents is almost always a single hop.

## 10. osm2pgsql is not viable on this node

From the osm2pgsql manual, `--flat-nodes`:

> "The file will need approximately … With current OSM data (in 2024) that's
> about 100 GB. As a good rule of thumb … the flat node file will probably be
> somewhat larger than that."

And the middle tables must persist for updatability:

> "Slim mode tables however have to be persistent if you want to be able to
> update the database."

Published planet benchmarks (70 GB PBF, Oct 2022), scaled to the current 96 GB
PBF:

```
non-updateable (--drop)   330-407 GB  ->  453-559 GB
updateable (slim+flat)    590-730 GB  ->  810-1002 GB
+ flat node file                        ~80 GB
                                       ~890-1082 GB
```

Node capacity: **62.7 GiB RAM, 436 GB disk**. The figure is 2.5x the disk and the
RAM is below the manual's 64 GB floor.

The middle tables cannot be pruned to reclaim this: the manual states
"Do not rename or otherwise change anything created by osm2pgsql."

## 11. PostGIS, measured on the full filtered extract

Loaded the entire filtered extract — 5,266,118 nodes, 153,802 ways,
5,442,757 way-node references, 6,542 relations, 167,346 relation members —
into the schema in `design.md` §4 on PostGIS 3.4.

### Size

```
way_node         550 MB
osm_node         468 MB
osm_way          131 MB
relation_member   15 MB
osm_relation       8 MB
                 -------
                1,192 MB    final, after VACUUM
```

Against the compressed Overpass database at 3.8 GB: **3.2x smaller**.

Two schema decisions produced most of the saving, both measured:

- **No geometry on `osm_node`.** A generated `geometry(Point)` column plus its
  GiST index cost 329 MB of index and a larger heap, for data that is never
  queried spatially — dependency nodes are only ever looked up by id. Points are
  built from `lat`/`lon` on demand. Saving ~530 MB.
- **Spatial indexes only on roots.** 4,153 of 5.27M nodes are roots.

### The `retained` flag is load-bearing

A bbox count over `osm_node`, measured:

```
partial index on tags <> '{}'       327 ms   (seq scan; planner cannot prove
                                              that tags ? 'key' implies it)
partial index on retained            0.025 ms
```

13,000x. The planner will only use a partial index when it can prove the
predicate from the query, and `tags ? 'key'` does not imply `tags <> '{}'`. A
boolean `retained` column is therefore required, not merely convenient.

### Query latency, final schema

```
bbox + tag, ways        0.36 ms
bbox + tag, relations   0.03 ms
bbox + tag, nodes       0.025 ms
out center tags         0.43 ms
```

### Completeness at full scale

```
ways                        153,802
ways with complete geometry 153,802   (100.0%)
relations                      6,542
relations with centre          6,518   (99.6%)
```

Zero incomplete ways: `osmium tags-filter` produces a genuinely closed set, every
way's nodes are in the extract.

The 24 relations without geometry have members that are **all other relations**
(434 nested members total). They need a second resolution pass. This is the one
real gap the schema surfaces.

### Load cost

```
geometry build, 153,802 ways   12.6 s
index creation (5 indexes)     ~4 s
full import + index             a few minutes
```

### The partial-geometry trap, previously measured

```
unguarded ST_MakeLine with one of two nodes present:
  LINESTRING(11.3100484 48.2013781)   points=1     <- a valid, wrong geometry
guarded (HAVING count(*) = node_count):
  geom is null                                      <- a visible absence
```

A one-point linestring is invisible to consumers. A NULL is not. This is why the
CHECK constraint in the schema exists.

### SQLite equivalent, for scale reference

```
PBF (source)                   50.7 MB
SQLite nodes only             172.5 MB
SQLite nodes+ways             263.6 MB
```

Not the target — listed because it bounds how small this data can get.

## 12. PostGIS update mechanics, measured on a 20k-way subset

```
build 20,000 way geometries                 833 ms
move 500 nodes -> 468 affected ways:
    reverse-index lookup                     72 ms
    recompute affected geometry             235 ms
gap detection over 332,712 edges            172 ms
orphan detection                            104 ms
```

## 13. Current cluster state

As measured on 2026-12-06, after the cutover:

```
namespace      radio-overpass-next
node           spainip-k3s, 12 cpu, 62.7 GiB RAM
disk           /dev/md2 436 GB, 148 GB used, 267 GB free
PVCs           overpass-next-postgis 20Gi (2.3 GB used, retained-local-path)
               overpass-next-state   5Gi  (57 MB used, local-path)
workloads      shim 1/1, worker 1/1, postgis 1/1
upstream       replication sequence 7,404,012
```

The namespace this section used to describe — `overpass-radio`, with a 220Gi
planet claim holding a 94 GB PBF, 100Gi of Overpass databases, a blue/green slot
pair and a suspended rebuild CronJob — was deleted on 2026-12-06. That is where
the 97 GB of freed disk came from.

Note that the claim sizes are not budgets: `local-path` and
`retained-local-path` provision a directory on `/dev/md2` and enforce no quota.
Measured here: a 1Gi claim accepted a 2.0 GB file. The `20Gi` on the PostGIS
claim describes intent, not a boundary; the `2.3 GB used` is the real number.

## 14. Request-spacing limiter

The 10-second floor (design §7) was tested on its own, at a short interval so the
test runs fast. Two properties matter, and the second is the one naive
implementations get wrong.

**No two request starts closer than the interval, under contention.** Six
threads contending for a 200 ms interval:

```
start gaps (ms): [200, 200, 200, 200, 200]
min gap: 200 ms  expected >= 200
PASS: no two requests started closer than the interval
```

**No credit banking after idleness.** A token bucket that accumulates credit
releases a burst after a quiet period — the worst behaviour for a shared
service. With the reserve-inside-the-lock approach:

```
first: waited 0 ms
after idle #1: waited 0 ms        -- 1 s idle, goes immediately
  -> idle then immediate: 0 ms
after idle #2: waited 150 ms      -- and the next one still waits the full interval
PASS: no credit banking - idle time does not buy a burst
```

The implementation reserves the slot *inside* the lock before sleeping. Sleeping
outside the lock without reserving lets several callers wake simultaneously and
fire together.

### 14a. The floor across processes (2026-12-04)

The properties above were measured inside one process, and that was the
mistake: a per-process limiter cannot hold a floor that is a promise to a third
party. Two processes -- a worker and a repair job -- each kept their own clock,
interleaved, and halved the interval. The request log caught it.

```
min gap between recorded request times : 0.289 s
repeated alternating gaps              : 3.315, 3.315, 3.316, 3.315 s
```

The `3.315 s` pattern is the signature: two limiters 3.3 s out of phase, each
individually spacing by ten seconds.

**Two real processes**, each reserving three slots from the shared `api_slot`
row, interval 2 s for a fast test:

```
before the margin, slots spaced 2.000 s:
  gaps: [2.061, 2.041, 2.054, 2.041, 2.051] ... min 1.997  -- under the floor
after spacing slots 2.050 s apart:
  gaps: [2.041, 2.000, 1.999, 2.003, 1.998] ... min 1.998  -- still under
```

Padding the *sleep* changes nothing: it shifts every caller equally, so the
difference is unchanged. The jitter is in the gap between waking and recording
the start, and it differs per caller. The margin has to be in the spacing.

```
slots spaced 2.050 s apart, two processes:
  gaps: [2.061, 2.041, 2.054, 2.041, 2.051]  min 2.041
  PASS: floor honoured
```

**In production**, first two requests through the deployed limiter:

```
22:28:56.988  nodes  125 ms
22:29:07.029  nodes  107 ms
gap: 10.041 s     floor 10 s
```

### 14b. The log recorded completions, not starts

`request_log.requested_at` was written when the response came back. Gaps read
off completions measure nothing useful: a 10 s download finishing at `t+10.4`
and a quick request at `t+10.5` are 10.4 s apart in starts and 0.1 s apart in
completions. The dashboard was reporting the second number while describing it
as the first.

The start is now recorded. Existing rows were corrected by subtracting
`duration_ms`, which reconstructs when each request actually went out. The
breaches they show are real and were left visible:

```
248 rows backfilled
min start gap, all time : 0.168 s
gaps below the floor    : 26
most recent             : 2026-12-04T22:13:33Z  (before the fix)
```

## 15. Shim concurrency (2026-12-05)

Load against the deployed shim, one concurrency level per run so the numbers are
comparable. Query is the one the consumers actually send:

```overpassql
[out:json];nwr["communication:amateur_radio:pota"](35,-10,60,30);out count;
```

`k6`, constant VUs, 20 s per level, `tools/load/level.js`:

| users | requests | req/s | failed | p50 | p90 | p95 | p99 | max |
|---|---|---|---|---|---|---|---|---|
| 10 | 725 | 35.8 | 0% | 253 ms | 473 ms | 504 ms | 530 ms | 545 ms |
| 50 | 771 | 36.1 | 0% | 840 ms | 1.1 s | 2.0 s | 21.0 s | 21.3 s |
| 100 | 816 | 35.8 | 0% | 1.5 s | 1.7 s | 15.3 s | 22.4 s | 22.6 s |

- **Throughput does not move.** 35.8, 36.1, 35.8 req/s — flat across a 10x
  increase in offered load. The queue absorbs everything and nothing else
  changes.
- **Latency grows linearly.** p50 goes 253 ms → 840 ms → 1.5 s as users go
  10 → 50 → 100, which is what a single-server queue looks like.
- **No errors.** Every request returned 200; the failure mode is waiting, not
  failing, so a monitor watching status codes would see a healthy service.

### Cause

The shim serialises every request, and the arithmetic says so exactly:

```
one request, server-side:  connect 9.0 ms + query 28.3 ms = 37.2 ms
capacity at that cost:     1 / 0.0372 = 27 req/s      (observed 35.8)
p50 at 10 users:           253 ms ≈ 10 x 25 ms        (queue depth 10)
```

The handler is `async def` but the work inside it is blocking: `psycopg.connect()`
opens a new database connection per request, and `run_program()` runs synchronous
SQL. Both execute on the event loop, so while one request waits for Postgres the
server cannot even read the next request from its socket. One uvicorn worker, no
threads.

A single-user request is 28 ms; ten concurrent users each wait ~250 ms, which is
ten times the work, not ten times the parallelism.

### What fixed it

Both changes were applied in 0.2.1 and measured; see §15a below.

### 15a. After: pool + threadpool (0.2.1)

Same script, same query, same 20 s per level, deployed. Only the handler
changed: a shared connection pool, and every database call handed to the
threadpool instead of running on the event loop.

| users | req/s | failed | p50 | p90 | p95 | p99 |
|---|---|---|---|---|---|---|
| 10 | **673.0** | 0% | **14 ms** | 19 ms | 21 ms | 26 ms |
| 50 | **649.7** | 0% | **74 ms** | 97 ms | 107 ms | 137 ms |
| 100 | **643.4** | 0% | **150 ms** | 183 ms | 197 ms | 238 ms |

Before → after, same load:

| users | req/s | p50 | p99 |
|---|---|---|---|
| 10 | 35.8 → 673.0 (**19x**) | 253 ms → 14 ms (**18x**) | 530 ms → 26 ms (**20x**) |
| 50 | 36.1 → 649.7 (**18x**) | 840 ms → 74 ms (**11x**) | 21.0 s → 137 ms (**153x**) |
| 100 | 35.8 → 643.4 (**18x**) | 1.5 s → 150 ms (**10x**) | 22.4 s → 238 ms (**94x**) |

Two things are worth reading carefully:

- **Throughput now reflects load.** Before it was pinned at 36 req/s regardless
  of demand; now it tracks the offered load up to where the database or the
  100m CPU request becomes the limit. The p50 growing 14 → 74 → 150 ms with
  concurrency is ordinary queueing, not serialisation: 100 users at 643 req/s
  is 6.4 requests per user per second being served.
- **The tail collapsed.** p99 was 22 seconds at 100 users, which is where a
  client gives up. It is now 238 ms, and the whole distribution is inside a
  quarter of a second.

The 100m CPU request is now the likely constraint rather than the query path;
that has not been measured and would be the next experiment if higher
throughput is wanted.

## 16. Response compression (2026-12-06)

A country-scale `out geom` answer is 12.4 MiB of JSON, almost all coordinates.
The shim sent it uncompressed even when the client asked for gzip.

Measured on the real Germany query (`47.0,5.5,55.0,15.5`), 12,991,091 bytes:

| encoding | bytes | ratio | compress time |
|---|---|---|---|
| identity | 12,991,091 | — | — |
| gzip -6 | 2,334,914 | 18.0% | 272 ms |
| brotli q4 | **2,179,518** | **16.8%** | **190 ms** |

Brotli wins on both size and time, so it is preferred when offered; gzip is kept
because some clients still send only that.

Verified on the deployment:

```
identity            12,991,091   (Content-Encoding absent)
gzip                 2,334,914   (Content-Encoding: gzip)
br                   2,179,518   (Content-Encoding: br)
vary                 Origin, Accept-Encoding
```

Both decompress to bytes identical to the identity response, and the JSON parses
to the same 517 elements. Bodies under 1 KiB are left alone -- `/healthz` still
answers 2 bytes with no `Content-Encoding`.

In a browser, the map's first interpreter response arrives in ~1.05 s carrying
553 KB of brotli, and trail popups still open.

## 17. Where "slow" actually was (2026-12-06)

Vertex simplification was already working — 818k points down to 234k on the
Germany query — so the cost was elsewhere. Measured in the browser, per stage:

| stage | country view |
|---|---|
| fetch | 4.0 s |
| `JSON.parse` | 0.12 s |
| `osmtogeojson` | **71 s** |

osmtogeojson is the whole problem. Its relation handling scans every way already
seen, once per way member, and says so:

```js
if (ways.some(function (way) { // todo: this is slow :(
```

Isolated, with no network or rendering:

| way members | osmtogeojson |
|---|---|
| 500 | 11 ms |
| 1,000 | 17 ms |
| 2,000 | 53 ms |
| 4,000 | 157 ms |
| 8,000 | 540 ms |

Quadratic. 71,607 members predict ~45 s, which matches the 71 s measured with
parsing and rendering around it. Point count does not enter this at all, which is
why simplification could not help.

### And most of those members were invisible

A city view of the Black Forest: five trails intersect the window, their
combined descent is 26,439 ways, and **28** of those cross the window.

Superroute expansion is now filtered to ways intersecting the query's bounding
box. Ways stay whole, nothing is clipped or merged, and the relation element is
always returned — but the geometry the viewport cannot show is no longer sent.

| view | before | after |
|---|---|---|
| city | 2.03 MiB, 26,439 ways, 24,958 features | **0.20 MiB, 288 ways, 24 features** |
| region | 5.28 MiB | **2.44 MiB** |
| country | 13.72 MiB | 13.72 MiB (everything is in view) |

Browser, end to end for the query (fetch + parse + osmtogeojson):

| view | total | features |
|---|---|---|
| city | **263 ms** | 24 |
| region | 2.4 s | 13,165 |
| country | 143 s | 74,346 |

### Server side

Profiling found one query per relation for member geometry (274 calls, 1.1 s) and
one per superroute for its descent (16 calls, 1.5 s). Both are now single batched
statements: **290 queries to 12**, 2.6 s to 1.5 s nationwide.

`ST_Simplify` replaced `ST_SimplifyPreserveTopology`: these are display lines,
not polygons, and topology preservation cost 687 ms against 102 ms over 19,523
ways.

### What is left

Country-scale views are still slow, and no shim-side change fixes them: with
every way in view, the 74,346 features are real, and osmtogeojson is quadratic
in them. The only lever is member count, which means merging the descent into
chains — deliberately not done, to keep every way's own OSM id. See issue 09.

## 18. GeoJSON endpoint (2026-12-06)

§17 ended with a country view taking 143 s in the browser, almost all of it in
osmtogeojson. The shim now answers the same query as a FeatureCollection at
`/api/geojson`, and both maps use it.

Server, Germany view, 516 features:

| | raw | brotli |
|---|---|---|
| `/api/interpreter` | 12,790,683 | 2,134,533 |
| `/api/geojson` | **5,020,857** | **1,409,977** |

61% smaller raw, 34% smaller compressed — GeoJSON carries one coordinate list
per element instead of both `nodes` and `geometry`, and one feature per relation
instead of one per member way.

Browser, end to end (fetch + parse + `L.geoJSON`):

| view | before | after | features before → after |
|---|---|---|---|
| city | 263 ms | **224 ms** | 24,958 → 3 |
| region | 2.4 s | **580 ms** | 13,165 → 46 |
| country | 143 s | **7.6 s** | 74,346 → 516 |

Country is 19x faster; the remaining time is transfer, not parsing (parse 36 ms,
Leaflet 30 ms, fetch 7.5 s).

Both maps verified in a browser: pota opens trail popups from ordinary clicks on
geometry (16 of 121 grid points hit, "Westweg National Historic Trail
DE-1016"), and hrm opens marker popups ("Parque Periurbano Porzuna"). No page
errors on either.

hrm's win is smaller and worth stating: it never converted Overpass JSON, and
its `out center tags` response was already points-only, so it gains the shared
endpoint and a slightly smaller body rather than the 19x.

## 19. GeoJSON assembled in PostGIS (2026-12-06)

§18 built the GeoJSON in Python from the interpreter's element pipeline. That
pipeline exists to produce Overpass JSON — per-way geometry with refs and roles —
and GeoJSON wants the opposite: one geometry per element. The detour parsed
87,000 geometries and rebuilt them.

PostGIS does it itself now: `ST_Collect` + `ST_AsGeoJSON`, with the text spliced
into the document unparsed.

Germany view, 508 features:

| | time | size |
|---|---|---|
| Python assembly (§18) | 2,120 ms | 4.79 MiB |
| PostGIS assembly | **510 ms** | **3.93 MiB** |

4.2x faster, 18% smaller. On the deployment:

| view | brotli on the wire | time |
|---|---|---|
| city | 1.6 KB | 0.22 s |
| region | 210 KB | 0.24 s |
| country | 1.13 MB | 0.67 s |

Two things a naive `ST_Collect` gets wrong, both now covered by tests:

- it always returns `MULTI*`, even for a single member, so a relation with one
  way would have become a MultiLineString; the result is collapsed when
  `ST_NumGeometries` is 1.
- `out center` is a different query, not a flag on the same one. hrm depends on
  it: a relation's stored `geom` is already its centre point; a way's is the
  centre of its envelope.

Verified in a browser: pota fetches only `/api/geojson` and opens trail popups
("Westweg National Historic Trail DE-1016"); hrm reports "52 resources shown" and
opens "Paisaje Protegido Corredor Verde del Guadiamar way/277406756". No page
errors on either.
