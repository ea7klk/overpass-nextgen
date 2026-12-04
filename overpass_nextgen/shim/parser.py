"""A deliberately narrow Overpass QL parser.

Two consumers exist and neither will be changed, so the supported grammar is
exactly what they emit:

    [out:json][timeout:N];
    ( nwr["key"](s,w,n,e); ... );
    out count | center tags | body | N;

Anything else raises QueryError. A shim that answers unrecognised input with an
empty result set is worse than one that fails: consumers report "intermittently
broken", the real cause is never found, and silent empties look like real
answers. Fail loudly, name the construct, and let the caller see it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

KINDS = ("node", "way", "relation", "nwr")


class QueryError(ValueError):
    """The query is not supported. Never answer these with an empty result."""


@dataclass(frozen=True)
class Selector:
    kind: str
    key: str | None
    value: str | None
    bbox: tuple[float, float, float, float] | None


@dataclass(frozen=True)
class Query:
    selectors: tuple[Selector, ...]
    output: str
    limit: int | None
    timeout: int | None


_SETTINGS = re.compile(r"\[\s*out\s*:\s*(\w+)\s*\]|\[\s*timeout\s*:\s*(\d+)\s*\]")
_OUT = re.compile(r"^\s*out\b(.*)$", re.S | re.I)
_SELECTOR = re.compile(
    r"""^\s*(node|way|relation|nwr)\s*
        (?:\[\s*"([^"]+)"\s*(?:=\s*"([^"]*)"\s*)?\])?
        (?:\(\s*([^)]*)\))?\s*$""",
    re.X | re.I,
)

UNSUPPORTED = {
    "around": "around: radius filters",
    ">": "recursion (>)",
    "<": "recursion (<)",
    "~": "regular expression matching",
    "if:": "conditional filters",
    "newer": "newer: filters",
    "user:": "user: filters",
}


def _check_unsupported(text: str) -> None:
    for token, description in UNSUPPORTED.items():
        if token in text:
            raise QueryError(f"unsupported construct: {description}")


def _bbox(raw: str) -> tuple[float, float, float, float]:
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        raise QueryError(f"bbox must have 4 comma-separated numbers, got {raw!r}")
    try:
        values = tuple(float(p) for p in parts)
    except ValueError as exc:
        raise QueryError(f"bbox is not numeric: {raw!r}") from exc
    south, west, north, east = values
    if south > north:
        raise QueryError(f"bbox south > north: {raw!r}")
    return values  # type: ignore[return-value]


def parse(text: str) -> Query:
    if not isinstance(text, str) or not text.strip():
        raise QueryError("empty query")
    _check_unsupported(text)

    out_format = None
    timeout = None
    for out_match, timeout_match in _SETTINGS.findall(text):
        if out_match:
            out_format = out_match.lower()
        if timeout_match:
            timeout = int(timeout_match)
    if out_format is None:
        raise QueryError("missing [out:json] setting")
    if out_format != "json":
        raise QueryError(f"only [out:json] is supported, got [out:{out_format}]")
    body = _SETTINGS.sub("", text).strip()

    out_index = re.search(r"\bout\b", body, re.I)
    if out_index is None:
        raise QueryError("missing 'out' statement")
    head = body[: out_index.start()]
    tail = body[out_index.start():]

    out_match = _OUT.match(tail)
    assert out_match is not None
    remainder = out_match.group(1).strip().rstrip(";").strip().lower()
    limit = None
    if remainder.isdigit():
        limit = int(remainder)
        output = ""
    elif remainder in ("count", "body", "tags", "center", "center tags", "tags center"):
        output = "center tags" if remainder in ("center tags", "tags center") else remainder
    elif remainder == "":
        output = ""
    else:
        raise QueryError(f"unsupported out form: out {remainder}")

    # Removing the settings block leaves the separator behind, e.g.
    # "[out:json];(...);out;" -> ";(...);out;". Strip both ends.
    head = head.strip().strip(";").strip()
    if head.startswith("(") and head.rstrip().endswith(")"):
        head = head.strip()[1:-1]
    statements = [s for s in head.split(";") if s.strip()]
    if not statements:
        raise QueryError("no selectors")

    selectors = []
    for statement in statements:
        match = _SELECTOR.match(statement)
        if match is None:
            raise QueryError(f"unsupported selector: {statement.strip()!r}")
        kind, key, value, bbox_raw = match.groups()
        # A selector may omit the tag filter entirely -- pota-api sends
        # `node(s,w,n,e); out 3;`. That is answerable: retained objects in the
        # bbox, which is a strict subset of what Overpass would return.
        bbox = _bbox(bbox_raw) if bbox_raw else None
        selectors.append(Selector(kind=kind.lower(), key=key, value=value, bbox=bbox))
    return Query(selectors=tuple(selectors), output=output, limit=limit, timeout=timeout)
