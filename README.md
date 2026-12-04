# overpass-nextgen

A filtered OpenStreetMap dataset: **only entities tagged
`communication:amateur_radio*`, plus every object they transitively reference**,
kept current from minutely replication.

Status: **design. No code yet.**

## The problem in one paragraph

A minutely OSM diff is a delta. When a tagged way is edited, the diff carries the
way with its complete `nd` list — but the nodes it points at are only present if
they also changed in that same minute. Objects last touched in 2015 are not
there. So every arriving tagged object has to be *tested* for missing
dependencies and, when found, *enriched* from somewhere. Doing that without
external Overpass (unreliable under load), without a second copy of the planet,
and without silently serving broken geometry is the whole of this design.

## Shape of the solution

```
planet.osm.org minute/            one feed, ~65 MB/day
        │
        ▼
┌───────────────────────────────────────────────────┐
│ enrich worker                                     │
│   1. fetch diff                                   │
│   2. extract refs of every radio-tagged object    │
│   3. TEST  which refs are missing   (local, cheap)│
│   4. RESOLVE the missing ones       (OSM API)     │
│   5. emit one OSC: deps first, then the object    │
│   6. apply via update_from_dir                    │
│   7. advance cursor                               │
└───────────────────────────────────────────────────┘
        │
        ▼
  Overpass DB (lz4 map compression, ~3.8 GB)
        │
        ▼
  existing /api/interpreter  ──►  hamradiomap, pota-api
```

No shim. No PostGIS rewrite. No second planet copy after bootstrap. The public
API contract does not change.

## Why this shape

Four measurements decided it. All are in [`docs/measurements.md`](docs/measurements.md).

1. **The PBF cannot be a lookup source.** A full scan of the 100 GB planet PBF
   is ~11–28 minutes. Fine for bootstrap, useless for "I need node 22073115 right
   now".
2. **The OSM API can.** `GET /api/0.6/nodes?nodes=id1,...` returns up to ~725
   objects per call in one round trip at ~110 ms. Measured.
3. **External Overpass cannot be relied on.** `overpass-api.de` returned
   HTTP 502 "at capacity, all query workers busy" repeatedly, and its own error
   page tells automated users to go elsewhere.
4. **The database is cheap once compressed.** 30 GB → 3.8 GB with
   `--map-compression-method=lz4`, verified in production, with identical query
   results. `update_from_dir` keeps working on a compressed database.

## The three-state completeness rule

The single most important invariant, learned the hard way: **never store partial
geometry.**

When a way's nodes are only partly known, `ST_MakeLine` does not fail — it
returns a valid one-point line in the wrong place. Overpass's `update_from_dir`
similarly accepts a way whose nodes are absent. Either way the result renders on
the map with no indication that it is wrong.

So an object is only ever stored in one of two states:

- **complete** — every reference resolved, geometry authoritative;
- **absent** — not stored at all.

There is no "present but incomplete". If enrichment fails, the object is queued
and retried; the cursor waits. See [`docs/design.md`](docs/design.md) §4.

## Documents

| File | Contents |
| --- | --- |
| [`docs/design.md`](docs/design.md) | architecture, correctness argument, failure modes |
| [`docs/measurements.md`](docs/measurements.md) | every empirical number, with how it was obtained |
| [`docs/operations.md`](docs/operations.md) | bootstrap, routine operation, runbook |
| [`docs/issues/`](docs/issues/) | work breakdown |

## Bootstrap premise

An existing planet PBF is available for the initial population:

```
file        /srv/overpass-radio/planet/planet.osm.pbf
size        100,357,531,085 bytes (94 GiB)
sequence    7399363
timestamp   2026-12-03T14:58:39Z
history     no
generator   pyosmium-up-to-date/4.3.1
```

Upstream at the time of writing was sequence 7400591, so bootstrap means
replaying **1,228 minute diffs** (~20 h) on top of the snapshot. That is
expected and is measured in `docs/operations.md`.

## Not in scope

- General-purpose OSM query serving. This answers 11 tag keys for two consumers.
- History or attic data. Current state only.
- Rendering, tiles, geocoding.
