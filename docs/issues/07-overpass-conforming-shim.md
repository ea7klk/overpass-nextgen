# 07 — Overpass-conforming query shim

- Status: proposed
- Blocked by: 01
- Blocks: 08
- Risk: **high** — it is the entire public contract; a mismatch blanks the map
- Size: large

## Why

Two consumers post Overpass QL to `/api/interpreter`. Neither will be changed.
The shim must answer them from PostGIS, matching Overpass's JSON envelope
exactly — `hamradiomap` asserts `Array.isArray(data.elements)` and parses a count
out of an `elements[0].tags`.

## The actual surface

Traced from the deployed consumers, not from documentation.

`hamradiomap` (`hamradiomap-settings` configmap) sends:

```
[out:json][timeout:25];
(
  nwr["communication:amateur_radio:pota"](south,west,north,east);
  ...one line per selected key, 11 keys...
);
out count;          then          out center tags;
```

`pota-api` (Fusio adapter) sends `node(s,w,n,e); out 3;`.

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

```
python3 -m unittest tests.test_shim_parser tests.test_shim_api -v
python3 -m unittest discover -s tests -v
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

## Out of scope

- Full Overpass QL. Recursion, `around`, regex, set arithmetic: return an error
  naming the unsupported construct.
- Authentication, rate limiting, caching.

## Open decisions

- Framework. Recommend FastAPI/Starlette — Python, same toolchain as the worker.
- Whether to keep `/api/status`. Recommend minimal, but keep it: existing tooling
  may probe it.
