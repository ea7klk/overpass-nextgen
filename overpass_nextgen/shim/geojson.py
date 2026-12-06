"""GeoJSON output, assembled in PostGIS.

Two reasons this does not reuse the interpreter's element pipeline:

**Speed.** That pipeline exists to produce Overpass JSON: per-way geometry with
real refs and roles. A geometry list per element is not what GeoJSON needs, and
round-tripping 87,000 geometries through Python -- parse each with json.loads,
rebuild each as dicts, re-serialise the lot -- measured at 2.1 s on the Germany
view. PostGIS can collect and serialise them itself: 0.47 s for the same
document.

**Fit.** GeoJSON wants one geometry per feature. A relation's member ways are
parts of one shape, not separate results, so ST_Collect produces the
MultiLineString directly instead of Python folding a list afterwards.

    interpreter path   run() 1588ms + to_geojson 367ms + dumps 165ms = 2120ms
    PostGIS path       SQL 460ms + splice 12ms                        =  472ms

The splice is string concatenation: the geometry arrives as JSON text and is
placed into the document untouched. Nothing parses it.
"""

from __future__ import annotations

import json

GENERATOR = "overpass-nextgen 1.0"

# Relations whose descent is followed to find drawable ways. Matches the
# interpreter's limit, so both endpoints expose the same closure.
MAX_DEPTH = 4

# Geometry tolerance and coordinate precision for the viewport, in degrees.
# Mirrors geometry_budget() in evaluate.py; kept as SQL parameters so PostGIS
# does the simplification rather than Python.
PARAMS = ("s", "w", "n", "e", "tol", "dec")

RELATION_SQL = """
WITH RECURSIVE roots AS (
    SELECT r.id, r.tags
      FROM osm_relation r
     WHERE r.retained AND r.id = ANY(%(rel_ids)s)
), -- a relation is drawn from its own way members unless it has none, in
   -- which case it is a superroute and its descent is flattened
own AS (
    SELECT r.id AS root, m.ref AS wid
      FROM roots r JOIN relation_member m ON m.rel_id = r.id AND m.type = 'w'
), needs_descent AS (
    SELECT r.id AS root FROM roots r
     WHERE NOT EXISTS (
         SELECT 1 FROM relation_member m JOIN osm_way o ON o.id = m.ref
          WHERE m.rel_id = r.id AND m.type = 'w' AND o.geom IS NOT NULL)
       AND EXISTS (SELECT 1 FROM relation_member m WHERE m.rel_id = r.id AND m.type = 'r')
), chain(root, id, depth) AS (
    SELECT root, root, 0 FROM needs_descent
    UNION
    SELECT c.root, m.ref, c.depth + 1
      FROM relation_member m JOIN chain c ON m.rel_id = c.id AND m.type = 'r'
     WHERE c.depth < %(depth)s
), descended AS (
    SELECT DISTINCT c.root, m.ref AS wid
      FROM chain c JOIN relation_member m ON m.rel_id = c.id AND m.type = 'w'
), drawable AS (
    SELECT root, wid FROM own UNION SELECT root, wid FROM descended
), shaped AS (
    SELECT d.root, ST_Collect(ST_Simplify(o.geom, %(tol)s)) AS g
      FROM drawable d JOIN osm_way o ON o.id = d.wid
     WHERE o.geom IS NOT NULL
       AND o.geom && ST_MakeEnvelope(%(w)s, %(s)s, %(e)s, %(n)s, 4326)
     GROUP BY d.root
)
SELECT 'relation'::text AS kind, r.id, r.tags,
       -- ST_Collect always returns MULTI*, even for one part. A single member
       -- should be a LineString, as it was before.
       ST_AsGeoJSON(
           CASE WHEN ST_NumGeometries(s.g) = 1 THEN ST_GeometryN(s.g, 1) ELSE s.g END,
           %(dec)s) AS geometry,
       ST_YMin(ST_Envelope(s.g)) AS minlat, ST_XMin(ST_Envelope(s.g)) AS minlon,
       ST_YMax(ST_Envelope(s.g)) AS maxlat, ST_XMax(ST_Envelope(s.g)) AS maxlon
  FROM roots r JOIN shaped s ON s.root = r.id
"""

# `out center` for a relation: the stored geom is already the centre point
RELATION_CENTER_SQL = """
SELECT 'relation'::text, r.id, r.tags, ST_AsGeoJSON(r.geom, %(dec)s),
       ST_YMin(r.bbox), ST_XMin(r.bbox), ST_YMax(r.bbox), ST_XMax(r.bbox)
  FROM osm_relation r
 WHERE r.id = ANY(%(rel_ids)s) AND r.geom IS NOT NULL AND r.bbox IS NOT NULL
"""

WAY_SQL = """
SELECT 'way'::text, w.id, w.tags,
       ST_AsGeoJSON(ST_Simplify(w.geom, %(tol)s), %(dec)s),
       ST_YMin(ST_Envelope(w.geom)), ST_XMin(ST_Envelope(w.geom)),
       ST_YMax(ST_Envelope(w.geom)), ST_XMax(ST_Envelope(w.geom))
  FROM osm_way w
 WHERE w.id = ANY(%(way_ids)s) AND w.geom IS NOT NULL
   AND w.geom && ST_MakeEnvelope(%(w)s, %(s)s, %(e)s, %(n)s, 4326)
"""

WAY_CENTER_SQL = """
SELECT 'way'::text, w.id, w.tags,
       ST_AsGeoJSON(ST_Centroid(ST_Envelope(w.geom)), %(dec)s),
       ST_YMin(ST_Envelope(w.geom)), ST_XMin(ST_Envelope(w.geom)),
       ST_YMax(ST_Envelope(w.geom)), ST_XMax(ST_Envelope(w.geom))
  FROM osm_way w
 WHERE w.id = ANY(%(way_ids)s) AND w.geom IS NOT NULL
"""

NODE_SQL = """
SELECT 'node'::text, n.id, n.tags,
       ST_AsGeoJSON(ST_SetSRID(ST_MakePoint(n.lon, n.lat), 4326), %(dec)s),
       n.lat, n.lon, n.lat, n.lon
  FROM osm_node n
 WHERE n.id = ANY(%(node_ids)s)
   AND n.lon BETWEEN %(w)s AND %(e)s AND n.lat BETWEEN %(s)s AND %(n)s
"""


def _params(extent, rel_ids, way_ids, node_ids) -> dict:
    from .evaluate import geometry_budget

    tolerance, decimals = geometry_budget(extent)
    south, west, north, east = extent if extent else (-90.0, -180.0, 90.0, 180.0)
    return {
        "s": south, "w": west, "n": north, "e": east,
        "tol": tolerance, "dec": decimals, "depth": MAX_DEPTH,
        "rel_ids": sorted(rel_ids) or [0],
        "way_ids": sorted(way_ids) or [0],
        "node_ids": sorted(node_ids) or [0],
    }


def _feature(kind: str, object_id: int, tags, geometry: str,
             bounds) -> str:
    """One feature, with the geometry spliced in verbatim.

    ``geometry`` is already valid GeoJSON text from PostGIS. Parsing it would
    undo the point of doing this in the database.
    """
    props: dict = {"type": kind, "id": object_id, "tags": tags or {}}
    if bounds and bounds[0] is not None:
        props["bounds"] = {
            "minlat": round(float(bounds[0]), 7), "minlon": round(float(bounds[1]), 7),
            "maxlat": round(float(bounds[2]), 7), "maxlon": round(float(bounds[3]), 7),
        }
    return ('{"type":"Feature","properties":'
            + json.dumps(props, separators=(",", ":"))
            + ',"geometry":' + geometry + "}")


def _row(kind, object_id, tags, geometry, *bounds) -> str | None:
    if not geometry:
        return None
    return _feature(kind, object_id, tags, geometry, bounds)


def build(conn, ids, modes: tuple[str, ...], extent, timestamp: str | None = None) -> bytes:
    """A FeatureCollection for the given id set, geometry built in PostGIS."""
    want_geom = "geom" in modes or "body" in modes or "skel" in modes
    want_center = "center" in modes
    if not want_geom and not want_center:
        # `out tags` / `out ids` carry no geometry; nothing to draw.
        want_geom = True

    params = _params(extent, ids.get("relation", ()), ids.get("way", ()),
                     ids.get("node", ()))
    parts: list[str] = []

    with conn.cursor() as cur:
        if ids.get("relation"):
            cur.execute(RELATION_SQL if want_geom else RELATION_CENTER_SQL, params)
            for row in cur.fetchall():
                feature = _row(*row)
                if feature:
                    parts.append(feature)

        if ids.get("way"):
            cur.execute(WAY_SQL if want_geom else WAY_CENTER_SQL, params)
            for row in cur.fetchall():
                feature = _row(*row)
                if feature:
                    parts.append(feature)

        if ids.get("node"):
            cur.execute(NODE_SQL, params)
            for row in cur.fetchall():
                feature = _row(*row)
                if feature:
                    parts.append(feature)

    body = (
        '{"type":"FeatureCollection"'
        + ',"generator":' + json.dumps(GENERATOR)
        + ',"timestamp":' + json.dumps(timestamp or "")
        + ',"features":[' + ",".join(parts) + "]}"
    )
    return body.encode()
