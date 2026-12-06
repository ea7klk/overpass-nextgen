#!/usr/bin/env python3
"""Compare this shim's answers with a real Overpass instance.

"Compliant" is not a property a parser has on its own; it is a claim about
agreement with a reference implementation. This runs a corpus of queries against
both and reports where they differ.

    python tools/conformance.py --shim http://127.0.0.1:8099 \
                                --oracle https://overpass-api.de/api/interpreter

Exit status is the number of queries that did not agree. A query both refuse is
not a disagreement; a query one refuses and the other answers is.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
import urllib.request

# Queries are restricted to the published dataset: the shim holds only
# amateur-radio entities and their dependencies, so a query about restaurants
# would differ for a reason that is about data, not about language.
CORPUS: list[tuple[str, str]] = [
    ("single node by id", '[out:json];node(262686);out;'),
    ("id list", '[out:json];node(1,262686);out ids;'),
    ("way by id, tags only", '[out:json];way(24674344);out tags;'),
    ("relation by id", '[out:json];relation(62900);out ids;'),
    ("count by tag and bbox",
     '[out:json];nwr["communication:amateur_radio:pota"](35,-10,60,30);out count;'),
    ("count by key only",
     '[out:json];nwr["communication:amateur_radio"](50.9,7.0,51.0,7.3);out count;'),
    ("equals filter",
     '[out:json];nwr["communication:amateur_radio:pota"="DE-0133"](35,-10,60,30);out count;'),
    ("not-equals filter",
     '[out:json];nwr["communication:amateur_radio:pota"!="DE-0133"](35,-10,60,30);out count;'),
    ("regex filter",
     '[out:json];nwr["communication:amateur_radio:pota"~"^DE-"](35,-10,60,30);out count;'),
    ("missing-tag filter",
     '[out:json];nwr["communication:amateur_radio:pota"][!"pota:ref"](35,-10,60,30);out count;'),
    ("union of two selectors",
     '[out:json];(nwr["communication:amateur_radio:pota"](35,-10,60,30);'
     'nwr["communication:amateur_radio:sota"](35,-10,60,30););out count;'),
    ("recursion down",
     '[out:json];relation(62900);out ids;>;out ids;'),
    ("out body with limit",
     '[out:json];nwr["communication:amateur_radio:pota"](50.9,7.0,51.0,7.3);out body 5;'),
    ("xml output", '[out:xml];node(262686);out;'),
]


def ask(base: str, query: str, timeout: int = 90):
    url = base.rstrip("/") + "/api/interpreter"
    data = urllib.parse.urlencode({"data": query}).encode()
    request = urllib.request.Request(
        url, data=data,
        headers={"User-Agent": "overpass-nextgen-conformance/1.0",
                 "Referer": "https://github.com/ea7klk/overpass-nextgen"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:                       # network, timeout
        return 0, f"{type(exc).__name__}: {exc}"


def shape(body: str):
    """Normalise a response to something comparable."""
    text = body.strip()
    if text.startswith("<"):
        return ("xml", text)
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        return ("unparsed", text[:200])
    if "remark" in doc:
        return ("remark", doc["remark"])
    elements = doc.get("elements") or []
    if elements and elements[0].get("type") == "count":
        return ("count", {k: str(v) for k, v in elements[0].get("tags", {}).items()})
    return ("elements", sorted((e.get("type"), e.get("id")) for e in elements))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--shim", required=True)
    parser.add_argument("--oracle", required=True)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    failures = 0
    for label, query in CORPUS:
        ours_status, ours_body = ask(args.shim, query)
        theirs_status, theirs_body = ask(args.oracle, query)
        ours, theirs = shape(ours_body), shape(theirs_body)

        both_refused = ours_status >= 400 and theirs_status >= 400
        agree = ours == theirs or both_refused
        mark = "ok  " if agree else "DIFF"
        if not agree:
            failures += 1
        print(f"{mark} {label}")
        if not agree or args.verbose:
            print(f"       query  {query}")
            print(f"       shim   {ours_status} {_summary(ours)}")
            print(f"       oracle {theirs_status} {_summary(theirs)}")
    print(f"\n{len(CORPUS) - failures}/{len(CORPUS)} agree")
    return failures


def _summary(shape_result) -> str:
    kind, value = shape_result
    if kind in ("elements", "count"):
        return f"{kind}: {value if kind == 'count' else value[:8]}"
    return f"{kind}: {str(value)[:160]}"


if __name__ == "__main__":
    sys.exit(main())
