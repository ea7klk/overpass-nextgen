"""GeoJSON output for the shim.

Why an endpoint of its own: the Overpass JSON shape is a document format, not a
rendering format. A client that draws it has to convert first, and the library
both deployed maps use (osmtogeojson) is quadratic in relation member count --
it scans every way already seen, once per member:

    if (ways.some(function (way) { // todo: this is slow :(

Measured on the Germany query, 88,137 way members: 113 s in osmtogeojson. The
same data as GeoJSON parses in 143 ms. That is the whole reason this exists.

Shape, chosen so both consumers can drop it straight into Leaflet:

    {"type": "FeatureCollection", "generator": ..., "timestamp": ...,
     "features": [
        {"type": "Feature",
         "geometry": {"type": "Point"|"LineString"|"MultiLineString",
                      "coordinates": [...]},
         "properties": {"type": "relation", "id": 62900,
                        "tags": {...}, "bounds": {...}}}]}

One feature per element. A relation's member ways are folded into a single
MultiLineString rather than emitted as one feature each: the drawing is the
same, and it takes the country view from 74,346 features to 516 -- which is also
what makes it cheap to hand to Leaflet.
"""

from __future__ import annotations

import json

GENERATOR = "overpass-nextgen 1.0"


def _point(lon: float, lat: float) -> dict:
    return {"type": "Point", "coordinates": [round(lon, 7), round(lat, 7)]}


def _line(points) -> list[list[float]]:
    """[[lon, lat], ...] from the element's (lat, lon) tuples or dicts."""
    out = []
    for p in points:
        if isinstance(p, dict):
            out.append([round(p["lon"], 7), round(p["lat"], 7)])
        else:
            out.append([round(p[1], 7), round(p[0], 7)])
    return out


def _bounds_dict(b) -> dict | None:
    if not b or len(b) < 4:
        return None
    return {"minlat": round(b[0], 7), "minlon": round(b[1], 7),
            "maxlat": round(b[2], 7), "maxlon": round(b[3], 7)}


def _geometry(element, want_geom: bool, want_center: bool) -> dict | None:
    if element.type == "node":
        if element.lat is None or element.lon is None:
            return None
        return _point(element.lon, element.lat)

    if element.type == "way":
        if want_geom and element.geometry:
            return {"type": "LineString", "coordinates": _line(element.geometry)}
        if element.center is not None:
            lat, lon = element.center
            return _point(lon, lat)
        return None

    # relation: fold the members' geometry into one shape
    if want_geom:
        parts = [m["geometry"] for m in element.members
                 if m["type"] == "way" and m.get("geometry")]
        if parts:
            lines = [_line(p) for p in parts]
            if len(lines) == 1:
                return {"type": "LineString", "coordinates": lines[0]}
            return {"type": "MultiLineString", "coordinates": lines}
    if element.center is not None:
        lat, lon = element.center
        return _point(lon, lat)
    return None


def to_geojson(elements, modes: tuple[str, ...] = ("geom",),
               timestamp: str | None = None) -> dict:
    want_geom = "geom" in modes or "body" in modes or "skel" in modes
    want_center = "center" in modes

    features = []
    for element in elements:
        geometry = _geometry(element, want_geom, want_center)
        if geometry is None:
            continue
        props: dict = {"type": element.type, "id": element.id}
        if element.tags:
            props["tags"] = dict(element.tags)
        bounds = _bounds_dict(element.bounds)
        if bounds:
            props["bounds"] = bounds
        features.append({"type": "Feature", "geometry": geometry, "properties": props})

    return {
        "type": "FeatureCollection",
        "generator": GENERATOR,
        "timestamp": timestamp or "",
        "features": features,
    }


def dumps(collection: dict) -> bytes:
    """Serialise compactly: the default separators cost ~15% on this payload."""
    return json.dumps(collection, separators=(",", ":")).encode()
