"""Run a program and render the result as Overpass does.

JSON is the format both deployed consumers request, XML is the Overpass default
and the one `wget`-and-look users expect, and CSV is what `[out:csv(...)]`
serves. All three are generated from the same Element list so they cannot drift.
"""

from __future__ import annotations

import html
import io
import json
from dataclasses import dataclass, field

from .evaluate import Element, Set, _empty, _merge, _recurse, _select, collect, counts
from .ql import Out, Program, QueryError, Recurse, Select, SetRef, Union

GENERATOR = "overpass-nextgen 1.0"
COPYRIGHT = ("The data included in this document is from www.openstreetmap.org. "
             "The data is made available under ODbL.")


def _step(conn, statement, current: Set, named: dict, default_bbox, out_sink) -> Set:
    if isinstance(statement, Select):
        current = _select(conn, statement, default_bbox)
    elif isinstance(statement, SetRef):
        current = named.get(statement.name, _empty())
    elif isinstance(statement, Recurse):
        current = _recurse(conn, current, statement.direction)
    elif isinstance(statement, Union):
        base = current
        acc = _empty()
        for branch in statement.branches:
            acc_branch = _step(conn, branch, base, named, default_bbox, out_sink)
            _merge(acc, acc_branch)
        current = acc
    elif isinstance(statement, Out):
        out_sink.append((statement, current))
        return current
    else:                                        # pragma: no cover - parser guards
        raise QueryError(f"cannot evaluate {type(statement).__name__}")
    if getattr(statement, "into", None):
        named[statement.into] = current
    return current


@dataclass
class Result:
    """What the out statements asked for: elements, or a count of the set."""
    elements: list[Element] = field(default_factory=list)
    count: bool = False
    modes: tuple[str, ...] = ("body",)
    counts: dict[str, int] = field(default_factory=dict)


def _viewport(program: Program) -> tuple[float, float, float, float] | None:
    """The area the query asked about, which is how zoom is inferred.

    Every bbox in the program is unioned: a union of selectors may overlap, and
    the largest box is the one that sets how much ground is on screen. Returns
    None when the query gave no bbox at all, in which case no zoom can be
    inferred and the coarsest sensible tolerance is used.
    """
    boxes: list[tuple] = []

    def walk(statements) -> None:
        for statement in statements:
            if isinstance(statement, Select) and statement.bbox:
                boxes.append(statement.bbox)
            elif isinstance(statement, Union):
                walk(statement.branches)

    walk(program.statements)
    if boxes:
        return (min(b[0] for b in boxes), min(b[1] for b in boxes),
                max(b[2] for b in boxes), max(b[3] for b in boxes))
    return program.bbox


def select_ids(conn, program: Program) -> tuple[tuple[str, ...], Set, tuple | None]:
    """Run the query's statements, returning (out modes, id set, viewport).

    Geometry is not touched. The GeoJSON path needs the ids and nothing else:
    PostGIS assembles the geometry itself (see geojson.py), which avoids the
    per-way round trip through Python that the interpreter path needs.
    """
    current: Set = _empty()
    named: dict[str, Set] = {}
    pending: list[tuple[Out, Set]] = []
    for statement in program.statements:
        current = _step(conn, statement, current, named, program.bbox, pending)

    modes: tuple[str, ...] = ()
    merged = _empty()
    for out, ids in pending:
        if "count" in out.modes:
            continue
        modes = out.modes
        _merge(merged, ids)
    return modes, merged, _viewport(program)


def run(conn, program: Program) -> Result:
    """Evaluate every statement; produce what the out statements emit."""
    current: Set = _empty()
    named: dict[str, Set] = {}
    pending: list[tuple[Out, Set]] = []
    for statement in program.statements:
        current = _step(conn, statement, current, named, program.bbox, pending)

    emitted: list[Element] = []
    seen: set[tuple[str, int]] = set()
    extent = _viewport(program)
    result = Result()
    for out, ids in pending:
        if "count" in out.modes:
            # Count the set itself: collect() applies the same filter, so its
            # length is the same number, but this avoids materialising rows.
            result.count = True
            result.counts = {f"{k}s": len(v) for k, v in ids.items()}
            result.counts["total"] = sum(result.counts[f"{k}s"] for k in ("node", "way", "relation"))
            continue
        result.modes = out.modes
        for e in collect(conn, ids, out.modes, out.limit, out.order, extent):
            key = (e.type, e.id)
            if key in seen:
                continue
            seen.add(key)
            emitted.append(e)
    result.elements = emitted
    return result


# --- JSON ----------------------------------------------------------------

def _json_element(e: Element, modes: tuple[str, ...]) -> dict:
    body: dict = {"type": e.type, "id": e.id}
    if e.lat is not None:
        body["lat"] = round(e.lat, 7)
    if e.lon is not None:
        body["lon"] = round(e.lon, 7)
    if "meta" in modes:
        body["version"] = e.version
    if e.nodes and "ids" not in modes:
        body["nodes"] = e.nodes
    if e.members and "ids" not in modes:
        body["members"] = e.members
    if e.tags:
        body["tags"] = e.tags
    if e.geometry is not None:
        body["geometry"] = [{"lat": round(la, 7), "lon": round(lo, 7)}
                            for la, lo in e.geometry]
    if e.center is not None:
        body["center"] = {"lat": round(e.center[0], 7), "lon": round(e.center[1], 7)}
    if e.bounds is not None:
        north, south, west, east = e.bounds[0], e.bounds[0], e.bounds[1], e.bounds[2]
        body["bounds"] = {"minlat": e.bounds[0], "minlon": e.bounds[1],
                          "maxlat": e.bounds[2], "maxlon": e.bounds[3]}
    return body


def to_json(elements: list[Element], timestamp: str | None,
            modes: tuple[str, ...] = ("body",)) -> dict:
    return {
        "version": 0.6,
        "generator": GENERATOR,
        "osm3s": {
            "timestamp_osm_base": timestamp or "",
            "copyright": COPYRIGHT,
        },
        "elements": [_json_element(e, modes) for e in elements],
    }


def count_json(c: dict[str, int], timestamp: str | None = None) -> dict:
    return {
        "version": 0.6,
        "generator": GENERATOR,
        "osm3s": {"timestamp_osm_base": timestamp or "", "copyright": COPYRIGHT},
        "elements": [{
            "type": "count",
            "id": 0,
            "tags": {k: str(v) for k, v in c.items()},
        }],
    }


# --- XML -----------------------------------------------------------------

def _attr(name: str, value) -> str:
    return f' {name}="{html.escape(str(value), quote=True)}"'


def _tags_xml(e: Element, modes: tuple[str, ...]) -> str:
    if not e.tags:
        return ""
    return "".join(f"<tag{_attr('k', k)}{_attr('v', v)}/>"
                   for k, v in e.tags.items())


def to_xml(elements: list[Element], timestamp: str | None,
           modes: tuple[str, ...] = ("body",)) -> str:
    buf = io.StringIO()
    buf.write('<?xml version="1.0" encoding="UTF-8"?>\n')
    buf.write(f'<osm version="0.6" generator="{html.escape(GENERATOR)}">\n')
    # Overpass puts the attribution in a <note> child rather than an attribute,
    # and clients that parse the document expect to find it there.
    buf.write(f"<note>{html.escape(COPYRIGHT)}</note>\n")
    if timestamp:
        buf.write(f'  <meta osm_base="{html.escape(timestamp)}"/>\n')
    for e in elements:
        if e.type == "node":
            attrs = _attr("id", e.id)
            if e.lat is not None:
                attrs += _attr("lat", f"{e.lat:.7f}") + _attr("lon", f"{e.lon:.7f}")
            if "meta" in modes and e.version is not None:
                attrs += _attr("version", e.version)
            tags = _tags_xml(e, modes)
            buf.write(f"  <node{attrs}" + (f">{tags}</node>" if tags else "/>") + "\n")
        elif e.type == "way":
            attrs = _attr("id", e.id)
            if "meta" in modes and e.version is not None:
                attrs += _attr("version", e.version)
            inner = "".join(f'<nd{_attr("ref", n)}/>' for n in e.nodes) + _tags_xml(e, modes)
            buf.write(f"  <way{attrs}" + (f">{inner}</way>" if inner else "/>") + "\n")
        else:
            attrs = _attr("id", e.id)
            if "meta" in modes and e.version is not None:
                attrs += _attr("version", e.version)
            inner = "".join(
                f'<member{_attr("type", m["type"])}{_attr("ref", m["ref"])}'
                f'{_attr("role", m["role"])}/>' for m in e.members)
            inner += _tags_xml(e, modes)
            buf.write(f"  <relation{attrs}" + (f">{inner}</relation>" if inner else "/>") + "\n")
    buf.write("</osm>\n")
    return buf.getvalue()


def count_xml(c: dict[str, int], timestamp: str | None = None) -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<osm version="0.6" generator="{html.escape(GENERATOR)}">\n'
            f'  <count id="0">\n'
            + "".join(f'    <tag k="{k}" v="{v}"/>\n' for k, v in c.items())
            + "  </count>\n</osm>\n")
