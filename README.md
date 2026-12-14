# overpass-nextgen

A filtered OpenStreetMap dataset: **only entities tagged
`communication:amateur_radio*`, plus every object they transitively reference**,
and nothing that stops being reachable from a root. Kept current from minutely
replication, in both directions — enrichment when dependencies are missing,
collection when a root is deleted or de-tagged.

Status: **in service at `https://overpass-next.ea7klk.es`**, namespace
`radio-overpass-next`. Minutely ingestion is on (`WORKER_ENABLED=1`). The OSM
Foundation declined the read-only API request on 2026-12-14, so the worker runs
`WORKER_MODE=ingest` and never calls `api.openstreetmap.org`; a reference its
diff does not carry waits in `enrichment_queue` until the
`overpass-next-planet` CronJob answers it from a local full planet PBF with
`osmium` (batched, every 6 h, only when the queue is due).

Consumers are `potamap.ea7klk.es` and `hamradiomap.ea7klk.es`, both reading
`/api/geojson`, and `pota-api`'s OSM reference index. The previous Overpass
instance was retired on 2026-12-06.

The email to the OSMF Operations Working Group was sent, and the request was
declined. `docs/policy-compliance.md` records it, and
[`docs/planet-pbf-as-dependency-source.md`](docs/planet-pbf-as-dependency-source.md)
assesses the fallback.

## The problem in one paragraph

A minutely OSM diff is a delta. When a tagged way is edited, the diff carries the
way with its complete `nd` list — but the nodes it points at are only present if
they also changed in that same minute. Objects last touched in 2015 are not
there. So every arriving tagged object has to be *tested* for missing
dependencies and, when found, *enriched* from somewhere. The mirror case matters
just as much: when a root is deleted or loses its tag, the dependencies only it
needed must go, while any still referenced by another root must stay.

Doing both without external Overpass (unreliable under load), without a second
copy of the planet, and without silently serving broken geometry is the whole of
this design.

## Shape of the solution

```
planet.osm.org minute/            one feed, ~65 MB/day
        │
        ▼
┌────────────────────────────────────────────────────┐
│ enrich worker                                      │
│   1. fetch diff                                    │
│   2. extract refs of every radio-tagged object     │
│   3. TEST    which refs are missing  (SQL, 0.1 ms) │
│   4. RESOLVE missing ones when due  (planet PBF)   │
│   5. WRITE deps then root, one transaction         │
│   6. verify completeness, advance cursor           │
└────────────────────────────────────────────────────┘
        │
        ▼
  PostGIS, filtered schema — 1.19 GB measured
        │
        ▼
  Overpass-conforming shim  ──►  hamradiomap, pota-api
  (/api/interpreter, unchanged)
```

No external Overpass. The public API contract does not change. A full planet
copy now lives on its own claim as the dependency source, refreshed in batches
by the `overpass-next-planet` CronJob (API refused, 2026-12-14).

## Why this shape

Four measurements decided it. All are in [`docs/measurements.md`](docs/measurements.md).

1. **The PBF cannot be a per-object lookup source.** A full scan of the 100 GB
   planet PBF is ~11–28 minutes. Fine for a batched enrichment job, useless for
   "I need node 22073115 right now". When the API was refused, the batched job
   is what was built: `osmium getid -r` answers the whole queue in one scan.
2. **The OSM API could, while it was allowed.** `GET
   /api/0.6/nodes?nodes=id1,...` returns up to ~725 objects per call in one
   round trip at ~110 ms. Measured — and withdrawn on 2026-12-14.
3. **External Overpass cannot be relied on.** `overpass-api.de` returned
   HTTP 502 "at capacity, all query workers busy" repeatedly, and its own error
   page tells automated users to go elsewhere.
4. **The filtered schema is small.** The whole dataset loaded into PostGIS is
   **1.19 GB** — 3.2× smaller than the compressed Overpass database, with bbox
   queries at 0.025 ms. Measured at full scale, not estimated.

## The completeness rule

The single most important invariant, learned the hard way: **never store partial
geometry.**

When a way's nodes are only partly known, `ST_MakeLine` does not fail — it
returns a valid one-point line in the wrong place. Overpass's `update_from_dir`
similarly accepts a way whose nodes are absent. Either way the result renders on
the map with no indication that it is wrong.

So a retained object is only ever **served** when every reference resolved.
If enrichment fails the object is held, not written, and the cursor waits.

PostGIS makes this structural rather than conventional: a CHECK constraint
rejects a way whose geometry point count does not match its reference count.
See [`docs/design.md`](docs/design.md) §5.

## Deployment

Fleet manages this through workspace `ea7klk`, path `fleet/radio-overpass-next`.

| component | what it is |
| --- | --- |
| `overpass-next-postgis` | StatefulSet, PostGIS 16/3.4, `retained-local-path` PVC |
| `overpass-next-shim` | 1 replica, `/api/interpreter` at `overpass-next.ea7klk.es` |
| usage dashboard | `/dashboard` — OSM API request volume, with CSV export |
| update log | `/updates` — diffs received per period, and what each one that touched the dataset changed |
| growth graph | `/database` — size over time from first population, zoomable |
| `overpass-next-worker` | 1 replica, idling until `WORKER_ENABLED=1` |

The database password is a SealedSecret; `database_config` names it as
`env:DATABASE_URL`, so no credential is in a ConfigMap.

Bootstrap ran from the filtered extract at sequence **7399363**: 6,401,623
nodes, 170,855 ways, 7,638 relations, 1.5 GB, all retained-way geometry
complete. `fleet/radio-overpass-next/bootstrap-job.yaml` is deliberately not in
the kustomization — it is a one-shot applied by name.

### Verified against the live instance

Same bbox, same query, both instances:

```
count, wide bbox      887 total   (identical)
out center tags       5 of 5 production relations present in the new instance,
                      plus one that production omits and whose extent
                      (50.56-51.07 N, 6.52-7.20 E) genuinely overlaps the bbox
```

Two bugs were found by that comparison rather than by tests: relations were
filtered by centre instead of extent, and the bootstrap loader buffered all
5.4M objects and was OOM-killed.

## Documents

| File | Contents |
| --- | --- |
| [`docs/design.md`](docs/design.md) | architecture, correctness argument, failure modes |
| [`docs/measurements.md`](docs/measurements.md) | every empirical number, with how it was obtained |
| [`docs/operations.md`](docs/operations.md) | bootstrap, routine operation, runbook |
| [`docs/policy-compliance.md`](docs/policy-compliance.md) | OSM service terms, the OWG refusal, and the 10-second rule |
| [`docs/owg-email.md`](docs/owg-email.md) | email to the OSMF Operations Working Group — sent, declined |
| [`docs/planet-pbf-as-dependency-source.md`](docs/planet-pbf-as-dependency-source.md) | the planet PBF + osmium dependency source, built 2026-12-14 |
| [`docs/issues/`](docs/issues/) | work breakdown |

## Bootstrap premise

The database was populated from a planet snapshot:

```
file        /srv/overpass-radio/planet/planet.osm.pbf    (deleted 2026-12-06)
size        100,357,531,085 bytes (94 GiB)
sequence    7399363
timestamp   2026-12-03T14:58:39Z
history     no
generator   pyosmium-up-to-date/4.3.1
```

That file is gone, deleted with the old Overpass namespace. Bootstrap is now the
**recovery** path rather than a step already taken: it begins by downloading an
extract, then replaying the diffs since it. In service the database is 2.3 GB and
tracks upstream minute by minute.

A snapshot only needs to fit on the node's disk, not within the PVC's requested
size — `local-path` volumes are host directories and the claim is not a quota.
`docs/operations.md` has the procedure.

## Policy

OSM's usage policy says the editing API is "not for read-only purposes or
projects". The project asked the OSMF Operations Working Group for guidance, and
**the request was declined** (2026-12-14).

The API resolver is therefore off. The worker runs `WORKER_MODE=ingest`:
minutely diffs are applied, and no request goes to `api.openstreetmap.org`.
Dependencies are resolved from a local planet PBF by the `overpass-next-planet`
CronJob, the bulk path the policy points heavy users to. What the position was
while the question was open is in
[`docs/policy-compliance.md`](docs/policy-compliance.md); what was built is in
[`docs/planet-pbf-as-dependency-source.md`](docs/planet-pbf-as-dependency-source.md)
and [`docs/operations.md`](docs/operations.md).

## Not in scope

- General-purpose OSM query serving. This answers 11 tag keys for two consumers.
- History or attic data. Current state only.
- Rendering, tiles, geocoding.
