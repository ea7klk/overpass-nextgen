# 09 — Superroutes must draw as paths, not as their bounding box

- Status: implemented (0.2.6)
- Tracked as: GitHub issue **#10** — its body describes a `ST_LineMerge` fix that
  was **not** adopted; see "The fix" below
- Blocked by: 07
- Risk: medium — a wrong fix here is visible on every map
- Size: small

## What was reported

On `pota.ea7klk.es`, Germany shows several very large quadrilaterals. The same
query on `potamap.ea7klk.es` (old Overpass) does not.

> The `pota.` host was retired on 2026-12-06. It was a temporary second instance
> deployed only to reproduce this; the report is kept as it was written. The fix
> below shipped in 0.2.6 and applies to any deployment of the shim.

## Why it happens

The offending shapes are **superroutes**: relations whose members are other
relations, carrying `type=superroute`. They are hiking trails — the Westweg, the
E1, the European long-distance paths. This dataset holds 57 of them because it
keeps the dependency closure; the old dataset holds none, having stopped at the
first relation.

*2026-12-06: the live dataset holds **20** relations tagged `type=superroute`,
17 of them retained — `rel["type"="superroute"];out count;` against the shim. The
57 was measured against the bootstrap extract, and the count has moved as roots
were added, demoted and collected. The argument does not depend on the number,
but the number is no longer 57.*

Overpass's `out geom` inlines coordinates for **node and way members only**. A
superroute has neither, so its members carry no geometry. `osmtogeojson` then
does this (`node_modules/osmtogeojson/index.js:200`):

```js
var has_full_geometry = rel.members.some(function (member) {
  return member.type == "node" && member.lat ||
         member.type == "way"  && member.geometry && member.geometry.length > 0
});
if (rel.center) centerGeometry(rel);
if (has_full_geometry) fullGeometryRelation(rel);
else if (rel.bounds)   boundsGeometry(rel);     // draws the bbox as a polygon
```

No drawable member, but `bounds` present, so it draws the bounding box as a
four-corner polygon. That is the quadrilateral: the Westweg's is 3.7° × 7.2°.

`73f1a2e` suppressed `bounds` in that case, so the shapes disappeared. That
stopped the wrong thing being drawn but left the trails invisible, which is not
what a trail map should do.

## Why the obvious fix does not work

Flattening a superroute to its descendant ways is correct but far too large.
Measured on the real data:

| superroute | descendant ways | points |
| --- | --- | --- |
| 36367 *European long distance path E1 - part Germany* | 11,363 | 89,533 |
| 1981030 | 9,215 | 73,705 |
| 3734988 | 8,476 | 64,679 |

*Corrected 2026-12-06: 36367 was labelled "Westweg" here. It is the E1 through
Germany; the Westweg is 62900, which appears further down. Both were checked
against the live shim — `rel(36367);out tags;` and `rel(62900);out tags;`.*

At roughly 40 bytes per point that is 3.6 MB for one relation and well over
10 MB for the Germany query — on a map that redraws as you pan. Member count is
the other half of the problem: 11,363 `way` members means 11,363 geometries for
the browser to build.

## The fix

Every descendant way is emitted as itself — its own OSM id, its own role, its own
geometry. Nothing is merged and nothing is dropped, so the response stays a
faithful account of the relation.

Two levers reduce the payload, and neither removes an element or a path.

**Simplify by zoom.** The query's bounding box is the only signal a client gives
about zoom. Tolerance is `diagonal / 4000`, clamped to 5 m – 2 km; coordinate
precision follows the same scale (7 decimals at street level, 5 at country
level). A trail spanning eight degrees is only visible with the whole country on
screen, where a vertex every 200 m is indistinguishable from one every 5 m.

**Simplify relation members, not just the expansion.** Most of this dataset's
payload is not the superroutes — it is the member geometry of ordinary
relations. On the Germany query those are 614,000 points raw and 55,000 at
country zoom. Member geometry is the one place simplification is safe without
qualification: a member carries `geometry` and no `nodes` list, so nothing can
disagree with it. Way *elements* keep exact geometry, because they do carry a
`nodes` array that would no longer match.

**Bound each relation by its own size.** Viewport tolerance alone is wrong when
a relation is far larger than the viewport: a 7-degree trail returned for a
street-level view came back at 5 m detail — 43,000 points and 2 MiB for a view
showing a fraction of one percent of it. Each relation's tolerance is the
coarser of the viewport's and its own extent's.

## Measured

Germany (`47.0,5.5,55.0,15.5`), `out geom`, through osmtogeojson:

| | bytes | points | features |
| --- | --- | --- | --- |
| real Overpass (no superroutes) | 35.57 MiB | 681,447 | 13,423 |
| shim 0.2.5 (superroutes hidden) | 24.66 MiB | 681,212 | 13,423 |
| shim 0.2.6 (superroutes drawn) | **12.38 MiB** | **233,948** | 74,454 |

By zoom, shim 0.2.6:

| viewport | bytes | elements |
| --- | --- | --- |
| country | 12.38 MiB | 517 |
| region | 5.28 MiB | 48 |
| city | 2.51 MiB | 8 |
| street | 1.57 MiB | 3 |

The Westweg (62900) now arrives as 1,969 way members with geometry, 3,999
points, no bounding box. Zero bounding-box-shaped polygons remain anywhere in
the Germany response.

## Work done

Shipped in 0.2.6 as described above, and still in service under 1.0.x. The
implementation is `overpass_nextgen/shim/geojson.py` (superroute descent, per-
relation tolerance) and `evaluate.py` (`_member_geometry`, which simplifies the
member geometry that dominates a country view).

This brief is the one place the *rejected* approach is recorded: merging was
considered — `ST_LineMerge` into connected chains — and turned down, because it
invents geometry that does not exist upstream and needs synthetic member ids.
GitHub issue #10 still describes that approach in its original body; it was
corrected on 2026-12-06 and closed.

Verified by the measurements above, by `tests/test_shim_geojson.py` (13 tests),
and against the live shim: 20 relations tagged `type=superroute`, 17 retained,
zero bounding-box polygons in the Germany response.

## The cost, stated plainly

osmtogeojson emits **one feature per member way**. Not merging means the trails
arrive as 73,672 untagged two-point LineStrings rather than as a few long
polylines: 74,454 features where 0.2.5 produced 13,423.

Nothing is wrong with what is drawn — the segments form the trail — but it is
~5.5x the features for Leaflet to hold, and each averages exactly two points.

Merging would remove this: `ST_LineMerge` over the Westweg's descendants gives 89
chains instead of 11,363 ways. That is the lever to pull if panning becomes
sluggish. It was declined in favour of keeping real OSM ids and per-way
identity, so it is recorded here as the known remedy rather than applied.

## Acceptance

- Germany POTA query: superroutes appear as `MultiLineString`, not `Polygon`.
- No feature in the response is a bounding-box rectangle.
- Response for the Germany query stays under a few hundred KB.
- `out center tags` for a superroute still returns centre and bounds.
- `out body` still returns the true member list.
