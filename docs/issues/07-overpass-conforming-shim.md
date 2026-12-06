# 07 — Overpass-conforming query shim

- Status: **done** — implemented, in service since 2026-12-06
- Blocked by: 01
- Blocks: 08
- Risk: **high** — it is the entire public contract; a mismatch blanks the map
- Size: large

## Why

Two consumers post Overpass QL. Both **have** been changed since this was
written: as of 2026-12-06 they read `/api/geojson`, which the shim answers as a
FeatureCollection, because converting Overpass JSON in the browser was the entire
cost of loading the map.

The shim still has to answer `/api/interpreter`, and still has to match
Overpass's JSON envelope exactly on it — `out count` is the last query that
depends on that shape, and `pota-api` reads `elements[]` directly.

## The actual surface

Traced from the deployed consumers, not from documentation. **Re-traced
2026-12-06**; the section below was written before the maps moved to GeoJSON and
was stale in three ways — `pota-api`'s query, `hamradiomap`'s use of
`/api/interpreter`, and the claim that nothing outside the traced grammar would
be needed.

`hamradiomap` sends two queries per view, to two endpoints:

```
POST /api/interpreter    [out:json][timeout:25];
                         (
                           nwr["communication:amateur_radio:pota"](s,w,n,e);
                           ...one line per selected key, 11 keys...
                         );
                         out count;

POST /api/geojson        ...the same union...
                         out center tags;
```

The count is a size guard: it decides whether the view is too large to fetch.
It stays on the interpreter because a count has no geometry, and `/api/geojson`
refuses it with 400 rather than return an empty collection that would read as
"no results". Everything the map draws comes from `/api/geojson`.

`potamap` sends one query to one endpoint:

```
GET /api/geojson    [out:json][timeout:60];
                    nwr["communication:amateur_radio:pota"](s,w,n,e);
                    out geom;
```

`pota-api` builds its OSM reference index from the tag alone, with no bbox and
no geometry — corrected here, it used to be documented as
`node(s,w,n,e); out 3;`, which is not what the deployed adapter sends:

```
POST /api/interpreter    [out:json][timeout:180];
                         nwr["communication:amateur_radio:pota"];
                         out tags;
```


### Grammar to support

```
query    := settings ";" group ";" out ";"
settings := "[" "out:json" "]" [ "[" "timeout:" N "]" ]
group    := [ "(" ] selector { ";" selector } [ ")" ]
selector := type [ "[" key "]" | "[" key "=" value "]" ] [ "(" bbox ")" ]
type     := node | way | relation | nwr
bbox     := south , west , north , east
out      := "out" [ "count" | "center" | "tags" | "body" | N ] { mod }
```

**Everything outside this must return an Overpass-shaped error, not an empty
result.** A shim that silently returns empty for input it does not understand
gets a reputation for being intermittently broken, and the real cause is never
found. Fail loudly.

## Response format

```json
{
  "version": 0.6,
  "generator": "overpass-nextgen 1.0",
  "osm3s": {
    "timestamp_osm_base": "<replication_state.timestamp>",
    "copyright": "The data included in this document is from www.openstreetmap.org. The data is made available under ODbL."
  },
  "elements": []
}
```

- `out count`: one element `{"type":"count","id":0,"tags":{"nodes":"N","ways":"N","relations":"N","total":"N"}}`. The values are **strings** — that is what Overpass does and what the consumer expects.
- `out center tags`, ways: `{"type":"way","id":..,"center":{"lat":..,"lon":..},"tags":{...},"bounds":{...}}`.
- `out center tags`, relations: same shape, centre from `osm_relation.geom`.
- nodes: `{"type":"node","id":..,"lat":..,"lon":..,"tags":{...}}`.
- `out N`: apply `LIMIT N` per type.

## SQL generation

Never interpolate. Parameterise:

```sql
SELECT id FROM osm_way
WHERE retained
  AND geom && ST_MakeEnvelope(%s,%s,%s,%s,4326)
  AND tags ? %s
LIMIT %s;
```

- `retained` is required for the partial index to be used (design §4).
- `geom IS NOT NULL` is implied by the GiST predicate, but add it explicitly for
  clarity and for the relations path.
- Value match: `tags->>%s = %s`.
- Union across selectors with `UNION ALL`, grouping by type for the count.

Reject a bbox whose area exceeds a configured maximum, server-side, with an
Overpass-style error rather than exhausting memory.

## Interfaces

- `GET /api/interpreter?data=...` and `POST /api/interpreter`
  (`application/x-www-form-urlencoded`).
- `GET /api/status` — short text, because tooling probes it.
- `GET /healthz` — for the readiness probe. Do **not** probe with
  `[out:json];node(1);out;` every 10 s like the current deployment does; that is
  8,640 pointless queries/day.

## Acceptance criteria

- The exact `hamradiomap` query for each of its 11 keys returns a JSON body whose
  `elements` is an array with the expected `type`/`id`/`center`/`tags`.
- `out count` returns the count element with string values matching Overpass.
- `node(s,w,n,e); out 3;` returns at most 3 elements.
- A malformed query returns HTTP 400 with a parse error, never an empty
  `elements` array.
- An unsupported construct (e.g. `way(around:100)`) returns a clear
  "unsupported" error naming the construct.
- A bbox over the area cap returns an error.
- Ways with `geom IS NULL` and nodes with `retained = false` never appear in a
  bbox result unless explicitly requested by id.
- Latency under 5 ms for the measured query shapes (measured: 0.03–0.43 ms).
- Real captured queries from both consumers are fixtures and pass.

## Verification

The commands below were `python3 -m unittest ...` until 2026-12-06, and none of
them ran a single test: the suite is pytest, so unittest collected nothing and
exited 5 (`NO TESTS RAN`). Some file names were wrong too. Corrected here.
Database tests skip themselves unless `TEST_DATABASE_URL` is set.

```
python3 -m pytest tests/test_shim_ql.py tests/test_shim_api.py -v
python3 -m pytest tests -q
```

Capture golden fixtures from the live Overpass **before** cutover:

```sh
curl -s -G https://overpass.ea7klk.es/api/interpreter --data-urlencode \
  'data=[out:json];nwr["communication:amateur_radio:pota"](50.9,7.0,51.0,7.3);out count;'
curl -s -G https://overpass.ea7klk.es/api/interpreter --data-urlencode \
  'data=[out:json];nwr["communication:amateur_radio:pota"](50.9,7.0,51.0,7.3);out center tags;'
```

Diff the shim's output against these. Note the live service currently returns
`"timestamp_osm_base": ""`; the shim should return a real value, which is an
improvement and not a compatibility risk.

## Work done

Built 2026-12-04, in service since 2026-12-06.

`ql.py` is a tokenizer and recursive-descent parser, not a list of matched
examples — the previous version rejected anything it had not been shown, which is
why it is described here as "large". `evaluate.py` turns the parse tree into set
operations over the schema, `serialise.py` emits the Overpass JSON and XML
envelopes, `api.py` is the HTTP surface, and `geojson.py` is the second rendering.

Verified by 113 tests across the shim: 20 in `tests/test_shim_api.py`, 26 in
`test_shim_ql.py`, 40 in `test_shim_eval.py`, 13 in `test_shim_geojson.py`, 10 in
`test_shim_compression.py` and 4 in `test_shim_concurrency.py`. Plus a load test
at 10, 50 and 100 concurrent users.

`docs/shim-compliance.md` records what is refused and why, and the measured
agreement with a real Overpass instance: 5 of 14 queries byte-for-byte and 14 of
14 explained. The claim that document makes is deliberately narrow — the shim
implements the language correctly **over the data it holds** — and this section
should not be read as claiming more than that.

### `/api/geojson`, added after this issue was written

Not in the original surface. It exists because the conversion both maps ran
client-side, `osmtogeojson`, is quadratic in relation member count: measured
113 s for a country view, against 143 ms to parse the same data as GeoJSON. The
endpoint returns one feature per element, assembled in PostGIS with `ST_Collect`
and `ST_AsGeoJSON`, with geometry simplified against the viewport.

It is held to the same standard: it answers the same `data` parameter, refuses
what it cannot answer with an explicit remark rather than an empty result, and
has its own tests including CORS and compression (brotli, with gzip fallback).

## Out of scope

- Full Overpass QL. Recursion, `around`, regex, set arithmetic: return an error
  naming the unsupported construct.
- Authentication, rate limiting, caching.

## Decisions taken

- **FastAPI/Starlette**, as recommended — same Python toolchain as the worker.
- **No `/api/status`.** It was not built. Health is `/healthz`, and the three
  observability pages are `/dashboard`, `/queue` and `/database`, each with a
  `*.json` sibling. Nothing in the cluster was found probing `/api/status`; if a
  consumer turns out to, it is a route rather than a redesign.
