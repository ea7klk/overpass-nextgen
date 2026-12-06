# Overpass QL compliance

The shim answers Overpass QL over the filtered dataset. This file records what
it implements, what it refuses, and the measured agreement with a real Overpass
instance — so "is it compliant?" has an answer that can be checked rather than
asserted.

## What is implemented

The query language is parsed properly (tokenizer + recursive descent, `ql.py`),
not pattern-matched. That distinction matters: the previous version matched a
list of examples and rejected everything else, including constructs the
deployed consumers would eventually need.

| Area | Supported |
|---|---|
| Settings | `[out:json]`, `[out:xml]`, `[timeout:]`, `[maxsize:]`, `[bbox:]` |
| Selectors | `node`, `way`, `rel`/`relation`, `nwr`, `nw`, `wr`, `nr` |
| Tag filters | `["k"]`, `["k"="v"]`, `["k"!="v"]`, `["k"~"re"]`, `["k"!~"re"]`, `[!"k"]`, `[~"kre"~"vre"]` |
| Spatial | `(s,w,n,e)`, `[bbox:s,w,n,e]`, `(around:r,lat,lon)`, `(poly:"...")` |
| Id | `(id)`, `(id1,id2,...)` |
| Sets | `->.name`, `.name` |
| Recursion | `>`, `<`, `>>`, `<<` |
| Statements | union `( ... )` with optional `->name` |
| Output | `out` with `ids`, `skel`, `body`, `tags`, `meta`, `count`, `center`, `geom`, optional `qt` and `N`, in JSON and XML |

Two details worth stating because they are easy to get wrong in the same way:

* `["k"]` means *this exact key*, not a key starting with `k`. A prefix match
  would silently answer a different question.
* `["k"!="v"]` matches objects where `k` is **absent** as well as those where it
  differs. That is Overpass's rule, not SQL's `<>`.

## What is refused, and why

Refused constructs raise a 400 naming the construct. They are never answered
with an empty result: an empty answer is indistinguishable from a true one, and
a client would report "intermittently broken" instead of "this query is not
supported".

| Refused | Reason |
|---|---|
| `area`, `is_in` | no area objects are stored |
| `[date:]`, `[diff:]`, `[adiff:]`, `timeline`, `retro` | the database stores current state only |
| `foreach`, `if`, `make`, `convert`, `lrs`, `eval`, `compare` | not implemented |
| `[out:csv(...)]` | field lists not implemented |

## Two gaps that are not about the language

**The dataset is filtered.** The database holds entities carrying
`communication:amateur_radio*` and the objects they reference — nothing else.
A query about restaurants cannot be answered, and a query like
`["communication:amateur_radio:pota"!="DE-0133"]` matches only the published
entities where a whole-planet Overpass would also match six million unrelated
dependency objects. No amount of parser work closes this; it is the shape of
the dataset. Selectors therefore filter on `retained`.

**`out meta` is partial.** The tables store `version` but not `timestamp`,
`changeset`, `uid` or `user`. A real Overpass emits all five. Adding them means a
schema change plus a backfill over 6.5 million rows, so it is a separate
decision rather than something to slip in here.

## `out geom`: the shape consumers actually parse

`out geom` inlines coordinates so a client can draw without a second pass:

* a way gets `bounds`, `geometry` (an array of `{lat, lon}`) and `nodes`;
* a relation gets `bounds` and a `members` list where **way members carry their
  own `geometry`** and node members carry `lat`/`lon`.

Both details matter more than they look. osmtogeojson reads geometry from the
members, not from the relation, so a relation emitted without member geometry is
dropped from the rendered map with no error anywhere. And `center` belongs to
`out center` only: emitting it under `out geom` makes osmtogeojson produce an
extra Point feature for every element, which looks like a working map with twice
the objects.

`bounds` is subtler than it looks. osmtogeojson draws a relation's bounding box
as a **polygon** whenever the relation has `bounds` and no member carrying
geometry. A superroute — a relation whose members are relations — has no member
geometry of its own, so it became a quadrilateral the size of its whole extent:
ten of them over Germany, the largest 7.8 degrees across.

So `out geom` emits bounds only when the relation has something to draw from. A
superroute then does not render, which is what the old Overpass did (it does not
hold superroutes at all) and is the same absent-over-wrong rule as the rest of
this project. `out center` is unaffected and still emits centre and bounds, so
the hamradiomap markers for those relations keep working — the two maps query
differently and need different things.

Member `role` is equally load-bearing. osmtogeojson assembles multipolygons from
`outer`/`inner`; with empty roles a park boundary becomes a pile of unordered
lines. The pipeline stored no roles at all until 0.2.3 — see below.

## `/api/geojson`: the same query as a FeatureCollection

Beside `/api/interpreter`, which keeps answering Overpass JSON. The GeoJSON
endpoint takes the same `data` parameter, on GET or POST, and returns:

```json
{"type": "FeatureCollection", "generator": ..., "timestamp": ...,
 "features": [{"type": "Feature",
               "geometry": {"type": "Point|LineString|MultiLineString", ...},
               "properties": {"type": "relation", "id": 62900, "tags": {...}}}]}
```

One feature per element: a relation's member ways are folded into a single
MultiLineString rather than emitted separately. The drawing is the same, and it
takes a country view from 74,346 features to 516.

Why it exists: the Overpass JSON shape is a document format, not a rendering
format. Converting it needs osmtogeojson, which is quadratic in relation member
count -- it scans every way already seen, once per member, and says so
(`// todo: this is slow :(`). Measured on the Germany view, 88,137 members:

| | |
|---|---|
| Overpass JSON → parse + osmtogeojson | 113,552 ms |
| GeoJSON → parse | **143 ms** |

Payload is 47–65% smaller too, because GeoJSON carries one coordinate list per
element instead of both `nodes` and `geometry`.

The document is assembled in PostGIS (`ST_Collect` + `ST_AsGeoJSON`) and spliced
into the response as text, never parsed in Python: 510 ms against 2,120 ms for
building it from the interpreter's element pipeline, and 18% smaller. Do not
"simplify" this by reusing `run()` — the pipeline produces per-way geometry with
refs and roles, which is exactly the shape GeoJSON does not want.

`out count` is refused with a 400 pointing at `/api/interpreter`: an empty
FeatureCollection would read as "no results" rather than "wrong endpoint".

## Measured agreement

`tools/conformance.py` runs a corpus against this shim and a real Overpass
instance and reports where they differ:

```sh
python tools/conformance.py --shim http://127.0.0.1:8099 \
                            --oracle https://overpass-api.de/api/interpreter
```

The oracle has to be a full-planet instance; this shim cannot be one. The run
below used the local instance that was retired on 2026-12-06, so re-running it
now compares against a different dataset as well as a different implementation:

Result at the time of writing: **5 of 14 queries byte-for-byte, 14 of 14
explained**. Every difference falls into one of four classes:

| Class | Queries | Explanation |
|---|---|---|
| Data drift | count by tag+bbox, regex, missing-tag, union | this instance serves 16 more relations than the reference (superroutes whose members it cannot measure) |
| Dataset boundary | not-equals | the reference also matches six million dependencies that are not part of the published dataset |
| Reference quirk | id list | the reference returns 400 for `node(1,262686)`; this shim answers it |
| Identity | XML, `out N` ordering | the generator string is ours, and Overpass does not specify an order for `out N` |

Not one remaining difference is a defect in the query language. The claim this
supports is narrow and worth stating exactly: **the shim implements the language
correctly over the data it holds**. It is not a drop-in replacement for a
full-planet Overpass, and it cannot be, because it does not hold a planet.

### A stricter check: what the consumer actually builds

The corpus above compares JSON shapes. For the POTA map the real check is the
GeoJSON that osmtogeojson produces from that JSON, because that is what gets
drawn. For the query potamap sends:

```
[out:json][timeout:60];
nwr["communication:amateur_radio:pota"](36.0,-9.5,43.8,3.4);out geom;

reference : 84 features — 33 LineString, 24 Polygon, 14 boundary Polygon,
            8 multipolygon Polygon, 4 multipolygon MultiPolygon, 1 boundary MultiPolygon
shim      : identical feature set, same ids, same geometry types
```

Getting there required fixing three things the JSON corpus never touched:
member geometry, member roles, and `center` leaking into `out geom`.
