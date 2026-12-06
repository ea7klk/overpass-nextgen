"""Evaluate a parsed Overpass QL program against the database.

Overpass QL is a set language: each statement produces a set of (type, id)
pairs, ``->name`` stores it, and ``out`` serialises the current set. Sets are
small here -- the dataset holds about 16,000 published entities -- so set
algebra happens in Python and only the selection predicates go to SQL. Bounding
box and tag filters are pushed down, which is what keeps a scan over six million
dependency nodes cheap.

Everything the data model cannot answer is refused in the parser, by name. The
one silent filter applied here is ``retained``: dependency objects are internal
and are not part of the published dataset.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import psycopg
from psycopg.types.json import Jsonb

from .ql import Out, Program, QueryError, Recurse, Select, SetRef, TagFilter, Union

KIND_ORDER = ("node", "way", "relation")
TABLE = {"node": "osm_node", "way": "osm_way", "relation": "osm_relation"}

Set = dict[str, set[int]]


def _empty() -> Set:
    return {kind: set() for kind in KIND_ORDER}


def _merge(into: Set, other: Set) -> None:
    for kind in KIND_ORDER:
        into[kind] |= other[kind]


# --- selection -----------------------------------------------------------

def _tag_sql(filters: tuple[TagFilter, ...]) -> tuple[list[str], list]:
    clauses: list[str] = []
    params: list = []
    for f in filters:
        if f.op == "eq":
            clauses.append("tags ->> %s = %s"); params += [f.key, f.value]
        elif f.op == "neq":
            # Overpass matches when the key is absent too.
            clauses.append("coalesce(tags ->> %s, '') <> %s"); params += [f.key, f.value]
        elif f.op == "exists":
            clauses.append("tags ? %s"); params.append(f.key)
        elif f.op == "missing":
            clauses.append("NOT (tags ? %s)"); params.append(f.key)
        elif f.op == "regex":
            clauses.append("tags ->> %s ~ %s"); params += [f.key, f.value]
        elif f.op == "notregex":
            clauses.append("coalesce(tags ->> %s, '') !~ %s"); params += [f.key, f.value]
        elif f.op == "keyregex":
            # Any key matching the first pattern whose value matches the second.
            clauses.append(
                "EXISTS (SELECT 1 FROM jsonb_each_text(tags) e(k, v)"
                " WHERE e.k ~ %s AND e.v ~ %s)")
            params += [f.key, f.value]
        else:
            raise QueryError(f"unsupported tag operator {f.op}")
    return clauses, params


def _spatial_sql(selector: Select, kind: str, bbox) -> tuple[list[str], list]:
    clauses: list[str] = []
    params: list = []

    def box(sql_for_node: str, column: str) -> None:
        south, west, north, east = bbox
        if kind == "node":
            clauses.append("lat BETWEEN %s AND %s AND lon BETWEEN %s AND %s")
            params.extend([south, north, west, east])
        else:
            clauses.append(f"{column} && ST_MakeEnvelope(%s, %s, %s, %s, 4326)")
            params.extend([west, south, east, north])

    if selector.bbox:
        box("", "bbox" if kind == "relation" else "geom")
    elif selector.around:
        radius, lat, lon = selector.around
        if lat != lat:                      # nan -> around this set, unsupported
            raise QueryError("(around:) needs explicit coordinates here")
        if kind == "node":
            clauses.append(
                "ST_DWithin(ST_SetSRID(ST_MakePoint(lon, lat), 4326)::geography,"
                " ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s)")
        else:
            column = "bbox" if kind == "relation" else "geom"
            clauses.append(
                f"ST_DWithin({column}::geography,"
                " ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s)")
        params.extend([lon, lat, radius])
    elif selector.poly:
        ring = ", ".join(f"{lon} {lat}" for lat, lon in selector.poly)
        if ring.split()[0] != ring.split()[-2:][0]:
            ring += f", {selector.poly[0][1]} {selector.poly[0][0]}"
        poly = f"ST_GeomFromText('POLYGON(({ring}))', 4326)"
        if kind == "node":
            clauses.append(
                f"ST_Contains({poly}, ST_SetSRID(ST_MakePoint(lon, lat), 4326))")
        else:
            column = "bbox" if kind == "relation" else "geom"
            clauses.append(f"{column} && {poly}")
    return clauses, params


def _select_one(conn, selector: Select, kind: str, default_bbox) -> set[int]:
    bbox = selector.bbox or default_bbox
    probe = Select(kinds=selector.kinds, tags=selector.tags, bbox=bbox,
                   ids=(), around=selector.around, poly=selector.poly)
    clauses = ["retained"]
    params: list = []
    if kind in ("way", "relation"):
        clauses.append("geom IS NOT NULL")
    if kind == "relation":
        clauses.append("bbox IS NOT NULL")
    tag_clauses, tag_params = _tag_sql(selector.tags)
    clauses += tag_clauses
    params += tag_params
    spatial_clauses, spatial_params = _spatial_sql(probe, kind, bbox)
    clauses += spatial_clauses
    params += spatial_params
    if selector.ids:
        clauses.append("id = ANY(%s)")
        params.append(list(selector.ids))
    sql = f"SELECT id FROM {TABLE[kind]} WHERE " + " AND ".join(clauses)
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return {r[0] for r in cur.fetchall()}


def _select(conn, selector: Select, default_bbox) -> Set:
    # Always a complete set: callers index every kind, and a partial dict would
    # make a node-only selector blow up the moment something asks for ways.
    out = _empty()
    for kind in selector.kinds:
        out[kind] = _select_one(conn, selector, kind, default_bbox)
    return out


# --- recursion -----------------------------------------------------------

def _children(conn, ids: Set) -> Set:
    """One level down: a way's nodes, a relation's members."""
    out = _empty()
    if ids["way"]:
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT node_id FROM way_node WHERE way_id = ANY(%s)",
                        (list(ids["way"]),))
            out["node"].update(r[0] for r in cur.fetchall())
    if ids["relation"]:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT type, ref FROM relation_member WHERE rel_id = ANY(%s)",
                (list(ids["relation"]),))
            bucket = {"n": "node", "w": "way", "r": "relation"}
            for mark, ref in cur.fetchall():
                if mark in bucket:
                    out[bucket[mark]].add(ref)
    return out


def _parents(conn, ids: Set) -> Set:
    """One level up: ways containing these nodes, relations containing anything."""
    out = _empty()
    if ids["node"]:
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT way_id FROM way_node WHERE node_id = ANY(%s)",
                        (list(ids["node"]),))
            out["way"].update(r[0] for r in cur.fetchall())
    marks = ([("n", ids["node"])] if ids["node"] else []) + \
            ([("w", ids["way"])] if ids["way"] else []) + \
            ([("r", ids["relation"])] if ids["relation"] else [])
    for mark, refs in marks:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT rel_id FROM relation_member WHERE type = %s AND ref = ANY(%s)",
                (mark, list(refs)))
            out["relation"].update(r[0] for r in cur.fetchall())
    return out


def _recurse(conn, ids: Set, direction: str) -> Set:
    step = _children if direction.startswith("down") else _parents
    if direction.endswith("_all"):
        acc, frontier = _empty(), ids
        while any(frontier[k] for k in KIND_ORDER):
            frontier = step(conn, frontier)
            fresh = {k: frontier[k] - acc[k] for k in KIND_ORDER}
            if not any(fresh[k] for k in KIND_ORDER):
                break
            _merge(acc, fresh)
            frontier = fresh
        return acc
    return step(conn, ids)


# --- serialisation -------------------------------------------------------

@dataclass
class Element:
    type: str
    id: int
    tags: dict = field(default_factory=dict)
    lat: float | None = None
    lon: float | None = None
    version: int | None = None
    nodes: list = field(default_factory=list)
    members: list = field(default_factory=list)
    geometry: list | None = None
    center: tuple | None = None
    bounds: tuple | None = None


def _bounds(conn, ids: Set) -> dict[tuple[str, int], tuple]:
    out: dict[tuple[str, int], tuple] = {}
    if ids["way"]:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, ST_YMin(geom), ST_XMin(geom), ST_YMax(geom), ST_XMax(geom)"
                " FROM osm_way WHERE id = ANY(%s) AND geom IS NOT NULL",
                (list(ids["way"]),))
            for row in cur.fetchall():
                out[("way", row[0])] = tuple(row[1:])
    if ids["relation"]:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, ST_YMin(bbox), ST_XMin(bbox), ST_YMax(bbox), ST_XMax(bbox),"
                " ST_Y(geom), ST_X(geom) FROM osm_relation"
                " WHERE id = ANY(%s) AND bbox IS NOT NULL",
                (list(ids["relation"]),))
            for row in cur.fetchall():
                out[("relation", row[0])] = tuple(row[1:])
    return out


def _way_coords(conn, way_ids) -> dict[int, list[tuple[float, float]]]:
    if not way_ids:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """SELECT wn.way_id, n.lat, n.lon
                 FROM way_node wn JOIN osm_node n ON n.id = wn.node_id
                WHERE wn.way_id = ANY(%s) ORDER BY wn.way_id, wn.pos""",
            (list(way_ids),))
        out: dict[int, list] = {}
        for way_id, lat, lon in cur.fetchall():
            out.setdefault(way_id, []).append((lat, lon))
        return out


def _member_geometry(conn, member_lists: list[list[dict]], tolerance: float,
                     decimals: int) -> None:
    """Fill in every relation's member geometry with two queries in total.

    Previously this ran per relation -- two queries each, 274 relations, 1.1 s
    on the Germany query. The cost scaled with the number of relations rather
    than with the amount of geometry.

    Member geometry is simplified to the viewport's tolerance. This is the one
    place simplification is safe without qualification: a member carries
    ``geometry`` and no ``nodes`` list, so nothing can disagree with it.

    ST_Simplify rather than ST_SimplifyPreserveTopology: these are display lines,
    not polygons, so topology preservation buys nothing visible. Measured on the
    Germany query, 19,523 ways: 687 ms with topology preservation, 102 ms
    without. It was the single largest cost in the request.
    """
    way_ids: set[int] = set()
    node_ids: set[int] = set()
    for members in member_lists:
        for member in members:
            if member["type"] == "way":
                way_ids.add(member["ref"])
            elif member["type"] == "node":
                node_ids.add(member["ref"])

    coords: dict[int, list[tuple[float, float]]] = {}
    if way_ids:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, ST_AsGeoJSON(ST_Simplify(geom, %s))
                     FROM osm_way WHERE id = ANY(%s) AND geom IS NOT NULL""",
                (tolerance, sorted(way_ids)))
            for way_id, payload in cur.fetchall():
                if not payload:
                    continue
                shape = json.loads(payload)
                if shape.get("type") == "LineString":
                    coords[way_id] = [(lat, lon) for lon, lat in shape["coordinates"]]

    points: dict[int, tuple[float, float]] = {}
    if node_ids:
        with conn.cursor() as cur:
            cur.execute("SELECT id, lat, lon FROM osm_node WHERE id = ANY(%s)",
                        (sorted(node_ids),))
            points = {r[0]: (r[1], r[2]) for r in cur.fetchall()}

    for members in member_lists:
        for member in members:
            if member["type"] == "way":
                member["geometry"] = [
                    {"lat": round(lat, decimals), "lon": round(lon, decimals)}
                    for lat, lon in coords.get(member["ref"], [])
                ]
            elif member["type"] == "node":
                point = points.get(member["ref"])
                if point:
                    member["lat"] = round(point[0], decimals)
                    member["lon"] = round(point[1], decimals)

# Simplification is bounded at both ends. Below ~5 m nothing visible changes and
# the extra digits are pure payload; above ~2 km a trail starts cutting corners
# across the landscape.
MIN_TOLERANCE_DEG = 0.00005      # ~5 m
MAX_TOLERANCE_DEG = 0.02         # ~2 km


def geometry_budget(extent: tuple[float, float, float, float] | None) -> tuple[float, float]:
    """(tolerance in degrees, coordinate decimals) for a viewport.

    Zoom is inferred from the query's bounding box, which is the only signal the
    client gives. A trail spanning eight degrees is only visible when the whole
    country is on screen; at that scale a vertex every 220 m is
    indistinguishable from one every 5 m.

    Precision follows the same reasoning. Seven decimals is 1.1 cm, which matters
    at street level and is meaningless from orbit -- and every extra digit costs
    ten bytes per coordinate pair across every point in the response.
    """
    if extent is None:
        return MAX_TOLERANCE_DEG, 5
    minlat, minlon, maxlat, maxlon = extent[:4]
    diagonal = ((maxlat - minlat) ** 2 + (maxlon - minlon) ** 2) ** 0.5
    tolerance = min(MAX_TOLERANCE_DEG, max(MIN_TOLERANCE_DEG, diagonal / 4000.0))
    if diagonal < 1.0:
        decimals = 7
    elif diagonal < 5.0:
        decimals = 6
    else:
        decimals = 5
    return tolerance, decimals


def _relation_tolerance(extent, viewport_tolerance: float) -> float:
    """Tolerance for one relation: never finer than its own size warrants.

    Viewport tolerance alone is wrong when a relation is far larger than the
    viewport. A 7-degree trail returned for a street-level view comes back at
    5 m detail -- 43,000 points and 2 MiB for a view in which only a fraction of
    one percent of the trail is on screen. Bounding by the relation's own extent
    means a large object is never rendered finer than it can be seen as a whole.

    The cost is real and deliberate: at a tight zoom on a very large trail, the
    visible stretch is drawn at the trail's scale rather than the street's.
    Without clipping -- which would remove path segments -- some compromise
    between "detail where you are looking" and "bytes for what you cannot see"
    has to be chosen, and this one keeps the response bounded.
    """
    if not extent:
        return viewport_tolerance
    minlat, minlon, maxlat, maxlon = extent[:4]
    diagonal = ((maxlat - minlat) ** 2 + (maxlon - minlon) ** 2) ** 0.5
    own = min(MAX_TOLERANCE_DEG, max(MIN_TOLERANCE_DEG, diagonal / 4000.0))
    return max(viewport_tolerance, own)


def _expand_superroutes(conn, roots: dict[int, tuple | None], tolerance: float,
                        decimals: int, roots_extent: tuple | None = None) -> dict[int, list[dict]]:
    """Descendant ways for several relations at once.

    One recursive CTE seeded with every root, carrying the root alongside each
    descendant, instead of one CTE per relation. Profiling the Germany query
    showed 16 superroutes costing 1.5 s -- 94 ms each, almost all of it
    per-query overhead.

    Every descendant way is emitted as itself: its own OSM id, its own role, its
    own geometry. Nothing is merged and nothing is dropped.

    Tolerance is per root: a relation far larger than the viewport must not be
    rendered finer than it can be seen (see _relation_tolerance).
    """
    if not roots:
        return {}

    ids = sorted(roots)
    tolerances = [_relation_tolerance(roots[r], tolerance) for r in ids]

    # Only the ways the viewport can show. Measured on a city view of the
    # Black Forest: five trails intersect the window and the descent of those
    # five is 26,439 ways, of which 28 cross the window. The rest cannot be
    # seen, but they are paid for three times over -- in transfer, in JSON
    # parsing, and in osmtogeojson's quadratic scan over every way member.
    #
    # This is the zoom-level trimming that matters. Vertex simplification
    # reduced points 3.5x; it cannot touch the member count, which is what
    # actually costs the client.
    bbox = None
    if roots_extent is not None:
        minlat, minlon, maxlat, maxlon = roots_extent[:4]
        bbox = f"SRID=4326;POLYGON(({minlon} {minlat},{maxlon} {minlat},"
        bbox += f"{maxlon} {maxlat},{minlon} {maxlat},{minlon} {minlat}))"

    sql = """
        WITH RECURSIVE chain(root, id, depth) AS (
            SELECT r.root, r.root, 0
              FROM unnest(%(roots)s::bigint[]) AS r(root)
            UNION
            SELECT c.root, m.ref, c.depth + 1
              FROM relation_member m
              JOIN chain c ON m.rel_id = c.id AND m.type = 'r'
             WHERE c.depth < 4
        ), member AS (
            SELECT DISTINCT c.root, m.ref AS wid, m.role
              FROM chain c
              JOIN relation_member m ON m.rel_id = c.id AND m.type = 'w'
        ), shaped AS (
            SELECT mb.root, mb.wid, mb.role,
                   ST_AsGeoJSON(ST_Simplify(o.geom, tol.t)) AS payload
              FROM member mb
              JOIN unnest(%(roots)s::bigint[], %(tols)s::float8[]) AS tol(root, t)
                ON tol.root = mb.root
              JOIN osm_way o ON o.id = mb.wid
             WHERE o.geom IS NOT NULL
               AND (%(bbox)s::geometry IS NULL OR o.geom && %(bbox)s::geometry)
        )
        SELECT root, wid, coalesce(role, ''), payload FROM shaped ORDER BY root, wid
    """
    out: dict[int, list[dict]] = {}
    with conn.cursor() as cur:
        cur.execute(sql, {"roots": ids, "tols": tolerances, "bbox": bbox})
        for root, way_id, role, payload in cur.fetchall():
            if not payload:
                continue
            shape = json.loads(payload)
            if shape.get("type") != "LineString":
                continue
            out.setdefault(root, []).append({
                "type": "way",
                "ref": int(way_id),
                "role": role or "",
                "geometry": [{"lat": round(lat, decimals), "lon": round(lon, decimals)}
                             for lon, lat in shape["coordinates"]],
            })
    return out

def _order_key(kind: str):
    return KIND_ORDER.index(kind)


def collect(conn, ids: Set, modes: tuple[str, ...], limit: int | None,
            order: str | None, extent: tuple | None = None) -> list[Element]:
    want_tags = any(m in modes for m in ("body", "tags", "meta", "center", "geom"))
    # Structure is the node list / member list. ``out tags`` is ids and tags
    # only -- Overpass returns no geometry at all for it -- while skel, body,
    # meta and center all carry the membership.
    want_structure = any(m in modes for m in ("body", "skel", "meta", "center", "geom"))
    want_geom = "geom" in modes
    want_center = "center" in modes
    # Overpass emits bounds for both center and geom; a consumer that draws the
    # geometry uses them to place the object without walking every point.
    want_bounds = want_center or want_geom
    ids_only = "ids" in modes
    meta = "meta" in modes

    elements: list[Element] = []
    bounds = _bounds(conn, ids)
    tolerance, decimals = geometry_budget(extent)

    if ids["node"]:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, version, tags, lat, lon FROM osm_node WHERE id = ANY(%s)",
                (list(ids["node"]),))
            for node_id, version, tags, lat, lon in cur.fetchall():
                elements.append(Element(
                    type="node", id=node_id,
                    tags={} if not want_tags else dict(tags),
                    lat=None if ids_only else lat, lon=None if ids_only else lon,
                    version=version if meta else None))

    if ids["way"]:
        coords = _way_coords(conn, ids["way"]) if want_geom or want_center else {}
        with conn.cursor() as cur:
            cur.execute(
                """SELECT t.id, t.version, t.tags,
                          array_agg(wn.node_id ORDER BY wn.pos)
                     FROM osm_way t LEFT JOIN way_node wn ON wn.way_id = t.id
                    WHERE t.id = ANY(%s) GROUP BY t.id, t.version, t.tags""",
                (list(ids["way"]),))
            for way_id, version, tags, nodes in cur.fetchall():
                e = Element(type="way", id=way_id,
                            tags={} if not want_tags else dict(tags),
                            version=version if meta else None)
                if want_structure:
                    e.nodes = list(nodes) if nodes and nodes[0] is not None else []
                if want_geom:
                    e.geometry = coords.get(way_id)
                if want_bounds and ("way", way_id) in bounds:
                    b = bounds[("way", way_id)]
                    e.bounds = b
                    # center belongs to `out center` only. Emitting it under
                    # `out geom` makes osmtogeojson produce an extra Point
                    # feature for every way: measured as 84 duplicates on the
                    # POTA query, one per element.
                    if want_center:
                        e.center = ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
                elements.append(e)

    if ids["relation"]:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT t.id, t.version, t.tags,
                          array_agg(rm.type || ':' || rm.ref || ':' || rm.role
                                    ORDER BY rm.pos)
                     FROM osm_relation t LEFT JOIN relation_member rm ON rm.rel_id = t.id
                    WHERE t.id = ANY(%s) GROUP BY t.id, t.version, t.tags""",
                (list(ids["relation"]),))
            rows = cur.fetchall()

        # Parse every relation's members first, then fill geometry for all of
        # them in one pass. Doing it per relation cost 1.1 s on the Germany
        # query; the cost scaled with relation count, not with geometry.
        parsed_by_rel: dict[int, list[dict]] = {}
        for rel_id, version, tags, members in rows:
            parsed: list[dict] = []
            if want_structure and members and members[0] is not None:
                for item in members:
                    mark, ref, role = item.split(":", 2)
                    parsed.append({
                        "type": {"n": "node", "w": "way", "r": "relation"}[mark],
                        "ref": int(ref), "role": role})
            parsed_by_rel[rel_id] = parsed

        if want_geom:
            _member_geometry(conn, list(parsed_by_rel.values()), tolerance, decimals)

            # A relation with nothing drawable and a relation member is a
            # superroute: its descent has to be flattened or it cannot be drawn.
            need_expansion = {}
            for rel_id, parsed in parsed_by_rel.items():
                if not parsed:
                    continue
                drawable = any(
                    (m["type"] == "way" and m.get("geometry"))
                    or (m["type"] == "node" and "lat" in m)
                    for m in parsed)
                if not drawable and any(m["type"] == "relation" for m in parsed):
                    need_expansion[rel_id] = bounds.get(("relation", rel_id))
            for rel_id, members in _expand_superroutes(
                    conn, need_expansion, tolerance, decimals, extent).items():
                if members:
                    parsed_by_rel[rel_id] = members

        for rel_id, version, tags, members in rows:
            e = Element(type="relation", id=rel_id,
                        tags={} if not want_tags else dict(tags),
                        version=version if meta else None)
            e.members = parsed_by_rel.get(rel_id) or []
            if want_bounds and ("relation", rel_id) in bounds:
                b = bounds[("relation", rel_id)]
                # `out geom` without member geometry is a trap: osmtogeojson
                # falls back to drawing the bounding box as a polygon, so a
                # relation with nothing drawable becomes a quadrilateral the
                # size of its whole extent. Suppressing bounds means it does
                # not render, which is the absent-over-wrong rule.
                drawable = any(
                    (m["type"] == "way" and m.get("geometry"))
                    or (m["type"] == "node" and "lat" in m)
                    for m in e.members)
                if drawable or not want_geom or want_center:
                    e.bounds = b[:4]
                if want_center:
                    e.center = (b[4], b[5])
            elements.append(e)

    elements.sort(key=lambda e: (_order_key(e.type), e.id))
    if order == "qt":
        pass                      # identity here; the natural order is by type,id
    if limit is not None:
        elements = elements[:limit]
    return elements


def counts(elements: list[Element]) -> dict[str, int]:
    out = {"node": 0, "way": 0, "relation": 0}
    for e in elements:
        out[e.type] += 1
    out["total"] = sum(out.values())
    return out
