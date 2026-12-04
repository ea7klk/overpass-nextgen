"""Translate a parsed query into parameterised SQL.

Never interpolate user input. Every value is a bound parameter; only identifiers
we chose ourselves appear in the SQL text.

Two filters are applied unconditionally:

* ``retained`` -- dependency objects are not part of the published dataset, and
  a bbox scan is only cheap because the partial index is predicated on it;
* ``geom IS NOT NULL`` for ways and relations -- a way whose closure could not
  be resolved is held with NULL geometry and must be invisible rather than
  wrong.
"""

from __future__ import annotations

from dataclasses import dataclass

from .parser import Query, Selector

TABLE = {"node": "osm_node", "way": "osm_way", "relation": "osm_relation"}
KIND_ORDER = ("node", "way", "relation")


@dataclass(frozen=True)
class Statement:
    kind: str
    sql: str
    params: tuple


def _selector_clause(selector: Selector, kind: str) -> tuple[str, list]:
    """Clause for one selector evaluated against table ``kind``.

    ``kind`` is the *effective* table, not the selector's own token: a ``nwr``
    selector is expanded into three separate queries, and each needs the
    predicates of its own table (``osm_node`` has no ``geom``).
    """
    clauses = ["retained"]
    params: list = []
    if kind in ("way", "relation"):
        clauses.append("geom IS NOT NULL")
    if kind == "relation":
        clauses.append("bbox IS NOT NULL")
    if selector.bbox:
        south, west, north, east = selector.bbox
        if kind == "node":
            clauses.append("lat BETWEEN %s AND %s AND lon BETWEEN %s AND %s")
            params.extend([south, north, west, east])
        else:
            # Overpass selects a relation when any of its members intersects the
            # bbox, not when its centre does. Filtering on the centre silently
            # drops relations that straddle the edge -- measured against the
            # production instance, which returns five where a centre filter
            # returns one.
            column = "bbox" if kind == "relation" else "geom"
            clauses.append(f"{column} && ST_MakeEnvelope(%s, %s, %s, %s, 4326)")
            params.extend([west, south, east, north])
    if selector.key:
        if selector.value is None:
            clauses.append("tags ? %s")
            params.append(selector.key)
        else:
            clauses.append("tags ->> %s = %s")
            params.extend([selector.key, selector.value])
    return " AND ".join(clauses), params


def _kinds(query: Query) -> list[str]:
    kinds: set[str] = set()
    for selector in query.selectors:
        if selector.kind == "nwr":
            kinds.update(KIND_ORDER)
        else:
            kinds.add(selector.kind)
    return [k for k in KIND_ORDER if k in kinds]


def _ids_by_kind(query: Query) -> list[tuple[str, str, list]]:
    """One (kind, id-selecting SQL, params) per object type in the query."""
    out = []
    for kind in _kinds(query):
        parts, params = [], []
        for selector in query.selectors:
            if selector.kind not in (kind, "nwr"):
                continue
            clause, clause_params = _selector_clause(selector, kind)
            parts.append(f"SELECT id FROM {TABLE[kind]} WHERE {clause}")
            params.extend(clause_params)
        if parts:
            out.append((kind, " UNION ".join(parts), params))
    return out


def build_count(query: Query) -> list[Statement]:
    return [
        Statement(kind=kind, sql=f"SELECT count(*) FROM ({sql}) s", params=tuple(params))
        for kind, sql, params in _ids_by_kind(query)
    ]


def build_ids(query: Query) -> list[Statement]:
    return [
        Statement(kind=kind, sql=sql, params=tuple(params))
        for kind, sql, params in _ids_by_kind(query)
    ]


CENTRE_COLUMNS = (
    "ST_Y(ST_Centroid(t.geom)) AS lat, ST_X(ST_Centroid(t.geom)) AS lon, "
    "ST_YMin(ST_Envelope(t.geom)) AS minlat, ST_XMin(ST_Envelope(t.geom)) AS minlon, "
    "ST_YMax(ST_Envelope(t.geom)) AS maxlat, ST_XMax(ST_Envelope(t.geom)) AS maxlon"
)


def build_elements(query: Query) -> list[Statement]:
    """Rows carrying what ``out``/``out center tags`` needs."""
    statements = []
    for kind, sql, params in _ids_by_kind(query):
        if kind == "node":
            statements.append(
                Statement(
                    kind=kind,
                    sql=f"SELECT id, tags, lat, lon, NULL::float8 AS minlat,"
                        f" NULL::float8 AS minlon, NULL::float8 AS maxlat,"
                        f" NULL::float8 AS maxlon FROM osm_node WHERE id IN ({sql})",
                    params=tuple(params),
                )
            )
        else:
            statements.append(
                Statement(
                    kind=kind,
                    sql=f"SELECT t.id, t.tags, {CENTRE_COLUMNS}"
                        f" FROM {TABLE[kind]} t WHERE t.id IN ({sql})",
                    params=tuple(params),
                )
            )
    return statements
