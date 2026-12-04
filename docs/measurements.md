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

## 7. The local database is an excellent test oracle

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

## 11. PostGIS, measured on real data

Loaded 20,000 real ways and 324,000 real nodes from the filtered extract into
PostGIS 3.4:

```
build 20,000 way geometries                 833 ms
move 500 nodes -> 468 affected ways:
    reverse-index lookup                     72 ms
    recompute affected geometry             235 ms
gap detection over 332,712 edges            172 ms
orphan detection                            104 ms
serving query (bbox + centre, GIST)         2.4 ms
```

SQLite equivalent of the same dataset, for scale reference:

```
PBF (source)                   50.7 MB
SQLite nodes only             172.5 MB   3.40x
SQLite nodes+ways             263.6 MB   5.20x
OPL text                      608.2 MB
XML                         1,041.6 MB
```

**The partial-geometry trap**, measured:

```
unguarded ST_MakeLine with one of two nodes present:
  LINESTRING(11.3100484 48.2013781)   points=1     <- a valid, wrong geometry
guarded (HAVING count(*) = node_count):
  geom is null                                      <- a visible absence
```

A one-point linestring is invisible to consumers. A NULL is not.

## 12. Current cluster state

```
namespace      overpass-radio
node           spainip-k3s, 12 cpu, 62.7 GiB RAM
disk           /dev/md2 436 GB, 173 GB free
PVCs           planet 220Gi (94 GB used), filtered 25Gi,
               databases 100Gi (3.8 GB used), state 5Gi
active slot    blue, replicate_id 7399363
CronJob        overpass-radio-replication, SUSPENDED
```

The CronJob is suspended because it rebuilds the database every four hours
without the compression flag, which would undo the size reduction.
