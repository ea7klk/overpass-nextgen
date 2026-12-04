"""Resolver: batching, headers, limiter, and the policy invariants."""
import pytest
from overpass_nextgen.limiter import SpacedLimiter
from overpass_nextgen.resolve import (ApiClient, RefNotFound, ResolveError,
                                      group_refs, resolve_refs)
from overpass_nextgen.parse import DiffObject

NODE_XML = b"""<?xml version="1.0"?><osm version="0.6">
<node id="1" version="3" lat="50.0" lon="7.0"><tag k="a" v="b"/></node>
<node id="2" version="1" lat="51.0" lon="8.0"/>
</osm>"""

WAY_XML = b"""<?xml version="1.0"?><osm version="0.6">
<way id="10" version="5"><nd ref="1"/><nd ref="2"/></way>
</osm>"""


class FakeClient(ApiClient):
    def __init__(self, responses, **kw):
        self.responses = responses
        self.calls = []
        self.headers = []
        kw.setdefault("base_url", "https://api.example.org/api/0.6")
        kw.setdefault("user_agent", "overpass-nextgen/test")
        kw.setdefault("referer", "https://example.org")
        kw.setdefault("limiter", SpacedLimiter(10.0, clock=lambda: 0.0, sleep=lambda s: None))
        super().__init__(**kw)

    def _transport(self, url):
        path = url.split("/api/0.6/", 1)[-1]
        self.calls.append(path)
        for prefix, payload in self.responses:
            if path.startswith(prefix):
                return payload
        raise ResolveError(f"no fixture for {path}")


def test_group_refs_splits_by_kind():
    assert group_refs(["node:1", "node:2", "way:3", "relation:4", "junk"]) == {
        "node": [1, 2], "way": [3], "relation": [4]
    }

def test_batch_call_uses_plural_endpoint():
    c = FakeClient([("nodes?", NODE_XML)])
    out = resolve_refs(c, ["node:1", "node:2"])
    assert c.calls == ["nodes?nodes=1,2"]
    assert [o.object_id for o in out] == [1, 2]

def test_batch_respects_batch_size():
    c = FakeClient([("nodes?", NODE_XML)], batch_size=1)
    resolve_refs(c, ["node:1", "node:2"])
    assert c.calls == ["nodes?nodes=1", "nodes?nodes=2"]

def test_parsed_objects_carry_refs_and_tags():
    c = FakeClient([("ways?", WAY_XML)])
    out = resolve_refs(c, ["way:10"])
    assert out[0].refs == ["node:1", "node:2"]
    assert out[0].version == 5

def test_full_closure_endpoint():
    c = FakeClient([("relation/7/full", NODE_XML)])
    assert c.full("relation", 7)

def test_404_raises_refnotfound():
    class C(FakeClient):
        def _transport(self, url):
            raise RefNotFound("gone")
    with pytest.raises(RefNotFound):
        resolve_refs(C([]), ["node:9"])

def test_limiter_is_consulted_for_every_request():
    acquired = []
    class Recording(SpacedLimiter):
        def acquire(self):
            acquired.append(1)
            return 0.0
    c = FakeClient([("nodes?", NODE_XML), ("ways?", WAY_XML)],
                   limiter=Recording(10.0, clock=lambda: 0.0, sleep=lambda s: None))
    resolve_refs(c, ["node:1", "way:10"])
    assert len(acquired) == 2

def test_source_contains_no_overpass_url():
    """Guard against a future 'temporary' fallback to public Overpass."""
    import pathlib
    text = pathlib.Path("overpass_nextgen/resolve.py").read_text()
    code = "\n".join(l for l in text.splitlines() if not l.strip().startswith("#"))
    assert "overpass-api.de" not in code
    assert "overpass.private" not in code

def test_headers_include_user_agent_and_referer():
    import inspect
    source = inspect.getsource(ApiClient._transport)
    assert "User-Agent" in source and "Referer" in source


# --- /full exists only for ways and relations ----------------------------
#
# A node has no closure, so `node/{id}/full` is a 404. The resolver treats a
# 404 as "deleted upstream" and backs off, so every node that ever needed
# enrichment would have been permanently unresolvable -- quietly, and at one
# request an hour forever.
#
# Confirmed against the live API: node/262686 -> 200, node/262686/full -> 404.

def test_full_fetches_a_plain_node():
    c = FakeClient([("node/262686", NODE_XML.replace(b'id="1"', b'id="262686"'))])
    c.full("node", 262686)
    assert c.calls == ["node/262686"], "nodes must not use /full"


def test_full_still_expands_ways_and_relations():
    rel = b'<?xml version="1.0"?><osm version="0.6"><relation id="20" version="1">' \
          b'<member type="way" ref="10" role=""/></relation></osm>'
    c = FakeClient([("way/10/full", WAY_XML)])
    c.full("way", 10)
    assert c.calls == ["way/10/full"]

    c2 = FakeClient([("relation/20/full", rel)])
    c2.full("relation", 20)
    assert c2.calls == ["relation/20/full"]
