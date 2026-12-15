# overpass-nextgen

A filtered OpenStreetMap dataset: **only entities tagged
`communication:amateur_radio*`, plus every object they transitively reference**,
and nothing that stops being reachable from a root. Kept current from minutely
replication, in both directions — enrichment when dependencies are missing,
collection when a root is deleted or de-tagged.

Status: **in service at `https://overpass-next.ea7klk.es`**, namespace
`radio-overpass-next`. Minutely ingestion and enrichment are both on
(`WORKER_MODE=all`). The OSM API is no longer used (the OSM Foundation declined
read-only API use on 2026-12-14); the dependency source is the public Overpass
instance `https://overpass.openstreetmap.fr/api/interpreter` since 2026-12-15.
Lookups are one queued object per request, one dependency level deep, with
successful requests spaced randomly 1–4 minutes apart and failures retried at
15 s doubling with ±10 s jitter. The `overpass-next-planet` CronJob, PVC and PV
were removed on 2026-12-14.

Consumers are `potamap.ea7klk.es` and `hamradiomap.ea7klk.es`, both reading
`/api/geojson`, and `pota-api`'s OSM reference index. The previous Overpass
instance was retired on 2026-12-06.

The email to the OSMF Operations Working Group was sent, and the request was
declined. `docs/policy-compliance.md` records the refusal, the move to the
public Overpass instance on 2026-12-15, its terms and candidate comparison; the
planet-PBF fallback was built and removed on 2026-12-14
([`docs/planet-pbf-as-dependency-source.md`](docs/planet-pbf-as-dependency-source.md)).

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
│   4. RESOLVE missing ones          (Overpass)      │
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

The public API contract does not change. The resolver talks to a public
Overpass instance, not the OSM editing API; its instance choice and terms are in
`docs/policy-compliance.md` §9. The old OSM API request history remains visible
on the Usage (old) page.

## Why this shape

Four measurements decided it. All are in [`docs/measurements.md`](docs/measurements.md).

1. **The PBF cannot be a per-object lookup source.** A full scan of the 100 GB
   planet PBF is ~11–28 minutes. A planet-PBF fallback was built and removed on
   2026-12-14; the full planet is deleted.
2. **Overpass does the lookup.** The public read-only API is queried one object
   at a time, one dependency level per request. The OSM editing API was
   abandoned after the Foundation declined read-only use on 2026-12-14.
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
| usage dashboard | `/dashboard` — Overpass request volume, retries, outcomes, spacing; CSV export |
| usage (old) | `/usage-old` — historical OSM API request log |
| update log | `/updates` — diffs received per period, and what each one that touched the dataset changed |
| growth graph + compaction | `/database` — size over time from first population, zoomable; last nightly compaction |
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
| [`docs/policy-compliance.md`](docs/policy-compliance.md) | OSM service terms, the Overpass instance choice and terms, retry/spacing rules |
| [`docs/owg-email.md`](docs/owg-email.md) | email to the OSMF Operations Working Group — sent, declined |
| [`docs/planet-pbf-as-dependency-source.md`](docs/planet-pbf-as-dependency-source.md) | the planet PBF + osmium fallback, built and removed 2026-12-14 |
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

The resolver was later moved off the OSM API entirely to the public Overpass
instance at `overpass.openstreetmap.fr` (2026-12-15). Every request carries the
project `User-Agent`, `Referer` and contact address; one object per request; one
request in flight; successful requests 1–4 minutes apart; retries 15 s doubling
with ±10 s jitter. The instance choice, candidate comparison and terms are in
[`docs/policy-compliance.md`](docs/policy-compliance.md) §9, and the operating
rules in [`docs/operations.md`](docs/operations.md).

## Using Overpass Turbo

In Overpass Turbo, **Settings → Server** takes the base URL ending in `/api/`
— Turbo appends `interpreter` itself:

```
https://overpass-next.ea7klk.es/api/
```

Pasting the complete interpreter URL (`https://overpass-next.ea7klk.es/api/interpreter`)
also works: the shim answers the doubled spellings Turbo builds
(`/api/interpreterinterpreter`, `/api/interpreter/interpreter`) as aliases of
`/api/interpreter`, and CORS is open to `https://overpass-turbo.eu`.

A query for everything retained in the current map view:

```ql
[out:json][timeout:25];
nwr({{bbox}});
out geom;
```

`nwr` selects nodes, ways and relations; `out geom` returns the geometry so
Turbo draws it without a second lookup. The shim serves only retained
(radio-tagged) entities and their shown geometry — dependency objects are
hidden by design — and rejects a bbox larger than 50 million km².

## Not in scope

- General-purpose OSM query serving. This answers 11 tag keys for two consumers.
- History or attic data. Current state only.
- Rendering, tiles, geocoding.
