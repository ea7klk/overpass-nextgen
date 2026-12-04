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


# --- closure completeness -------------------------------------------------
#
# /relation/N/full returns the root and its member relations, but not the
# member *ways* of those sub-relations. Writing that payload would register the
# sub-relation with its true member_count while only the present members were
# stored, so the relation looks short of itself forever -- and, worse, the
# upsert replaces member rows, so a sub-relation that arrived without members
# would have its members wiped.

REL_ROOT = b"""<?xml version="1.0"?><osm version="0.6">
<relation id="100" version="2">
  <member type="relation" ref="200" role=""/>
  <tag k="communication:amateur_radio:sota" v="A"/>
</relation>
<relation id="200" version="9">
  <member type="way" ref="10" role=""/>
  <member type="way" ref="11" role=""/>
</relation>
</osm>"""

REL_200_NO_MEMBERS = b"""<?xml version="1.0"?><osm version="0.6">
<relation id="200" version="9"/>
</osm>"""

WAYS_XML = b"""<?xml version="1.0"?><osm version="0.6">
<way id="10" version="3"><nd ref="1"/><nd ref="2"/></way>
<way id="11" version="4"><nd ref="2"/><nd ref="3"/></way>
</osm>"""

NODES_XML = b"""<?xml version="1.0"?><osm version="0.6">
<node id="1" version="1" lat="50.0" lon="7.0"/>
<node id="2" version="1" lat="50.1" lon="7.1"/>
<node id="3" version="1" lat="50.2" lon="7.2"/>
</osm>"""


def test_closure_fetches_sub_relation_member_ways():
    """A member relation's ways are not in the root's /full payload."""
    from overpass_nextgen.resolve import closure
    c = FakeClient([("relation/100/full", REL_ROOT), ("ways?", WAYS_XML),
                    ("nodes?", NODES_XML)])
    objs = closure(c, "relation", 100)
    # one call per kind per round, not one per object
    assert c.calls == ["relation/100/full", "ways?ways=10,11", "nodes?nodes=1,2,3"]
    assert {o.object_id for o in objs if o.kind == "way"} == {10, 11}
    assert {o.object_id for o in objs if o.kind == "relation"} == {100, 200}
    assert len([o for o in objs if o.kind == "node"]) == 3


def test_closure_keeps_the_complete_version_of_a_sub_relation():
    """A sub-relation already returned complete is never re-fetched empty."""
    from overpass_nextgen.resolve import closure
    c = FakeClient([("relation/100/full", REL_ROOT), ("ways?", WAYS_XML),
                    ("nodes?", NODES_XML)])
    objs = closure(c, "relation", 100)
    sub = [o for o in objs if o.kind == "relation" and o.object_id == 200][0]
    assert len(sub.refs) == 2, "the complete version must survive"
    assert "relations?relations=200" not in c.calls, "no reason to ask again"


def test_closure_is_a_fixed_point_for_nested_relations():
    from overpass_nextgen.resolve import closure
    c = FakeClient([("relation/100/full", REL_ROOT),
                    ("relations?", b'<?xml version="1.0"?><osm version="0.6">'
                                   b'<relation id="300" version="1">'
                                   b'<member type="node" ref="1"/></relation></osm>'),
                    ("ways?", WAYS_XML), ("nodes?", NODES_XML)])
    objs = closure(c, "relation", 100)
    assert any(o.kind == "node" for o in objs)
    # bounded: no endpoint fetched twice for the same ids
    assert len(c.calls) == len(set(c.calls))
