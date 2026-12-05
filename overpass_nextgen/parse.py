"""Parse an OSM diff into objects with complete reference lists.

A diff is a delta, but a ``modify`` always carries the object's full ``nd`` /
``member`` list. That is what makes enrichment tractable: we always know the
complete set of references a root needs, even when the referenced objects
themselves are absent from the diff and from our database.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

from lxml import etree as ET

KINDS = ("node", "way", "relation")
GROUPS = ("create", "modify", "delete")


class DiffParseError(RuntimeError):
    """The diff could not be parsed. The cursor must not advance."""


@dataclass(frozen=True)
class DiffObject:
    kind: str
    object_id: int
    version: int
    action: str
    tags: dict[str, str]
    refs: list[str]
    element: bytes
    lat: float | None = None
    lon: float | None = None

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.object_id}"

    def has_prefix(self, prefix: str) -> bool:
        return any(k.startswith(prefix) for k in self.tags)


def _refs(element: ET._Element) -> list[str]:
    if element.tag == "way":
        return [f"node:{nd.get('ref')}" for nd in element if nd.tag == "nd" and nd.get("ref")]
    if element.tag == "relation":
        out = []
        for m in element:
            if m.tag == "member" and m.get("type") in KINDS and m.get("ref"):
                out.append(f"{m.get('type')}:{m.get('ref')}")
        return out
    return []


def relation_members(element: ET._Element) -> list[tuple[str, int, str]]:
    """(type, ref, role) for a relation element, in order.

    The role is part of a relation member and consumers depend on it:
    osmtogeojson assembles multipolygons from ``outer``/``inner``, and without
    roles a boundary becomes a pile of unordered lines. ``refs`` deliberately
    carries only type and ref, because it is used as an existence key; the role
    is carried here instead.
    """
    out: list[tuple[str, int, str]] = []
    for member in element:
        if member.tag != "member":
            continue
        kind, ref = member.get("type"), member.get("ref")
        if kind not in KINDS or not ref:
            continue
        out.append((kind, int(ref), member.get("role") or ""))
    return out


def _tags(element: ET._Element) -> dict[str, str]:
    return {
        t.get("k", ""): t.get("v", "")
        for t in element
        if t.tag == "tag" and t.get("k")
    }


def parse_diff(path: Path | str) -> list[DiffObject]:
    """Parse an ``osmChange`` file. Raises DiffParseError on malformed input."""
    path = Path(path)
    objects: list[DiffObject] = []
    try:
        with path.open("rb") as handle:
            for event, element in ET.iterparse(
                handle,
                events=("end",),
                tag=KINDS,
                huge_tree=True,
                resolve_entities=False,
                load_dtd=False,
                no_network=True,
            ):
                parent = element.getparent()
                action = parent.tag if parent is not None and parent.tag in GROUPS else "modify"
                try:
                    object_id = int(element.get("id"))
                    version = int(element.get("version") or 0)
                except (TypeError, ValueError) as exc:
                    raise DiffParseError(
                        f"{path}: element with unusable id/version"
                    ) from exc
                lat = element.get("lat")
                lon = element.get("lon")
                objects.append(
                    DiffObject(
                        kind=element.tag,
                        object_id=object_id,
                        version=version,
                        action=action,
                        tags=_tags(element),
                        refs=_refs(element),
                        element=ET.tostring(element, encoding="utf-8"),
                        lat=float(lat) if lat is not None else None,
                        lon=float(lon) if lon is not None else None,
                    )
                )
                element.clear()
                while parent is not None and element.getprevious() is not None:
                    del parent[0]
    except ET.XMLSyntaxError as exc:
        raise DiffParseError(f"{path}: malformed XML: {exc}") from exc
    return objects


def roots(objects: Iterable[DiffObject], prefix: str) -> list[DiffObject]:
    """Objects that are roots: a tag *key* starts with the prefix, and not deleted."""
    return [o for o in objects if o.action != "delete" and o.has_prefix(prefix)]


def deletes(objects: Iterable[DiffObject]) -> list[DiffObject]:
    return [o for o in objects if o.action == "delete"]


def demotions(
    objects: Iterable[DiffObject], prefix: str, known_roots: set[str]
) -> Iterator[DiffObject]:
    """Objects that were roots and arrive without a matching tag.

    This is a *modify*, not a delete: the object still exists and may still be a
    dependency of another root. The caller sets ``retained := false`` and lets
    collection decide whether it survives.
    """
    for obj in objects:
        if obj.action == "delete":
            continue
        if obj.key in known_roots and not obj.has_prefix(prefix):
            yield obj
