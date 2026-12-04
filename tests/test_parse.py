from pathlib import Path
import pytest
from overpass_nextgen.parse import parse_diff, roots, demotions, deletes, DiffObject

FIX = Path(__file__).parent / "fixtures"
PREFIX = "communication:amateur_radio"

def test_parses_all_groups():
    objs = parse_diff(FIX / "radio-way.osc")
    by_key = {(o.kind, o.object_id): o for o in objs}
    assert ("way", 100) in by_key
    assert ("way", 200) in by_key
    assert ("node", 9) in by_key
    assert ("node", 10) in by_key

def test_actions():
    objs = {(o.kind, o.object_id): o for o in parse_diff(FIX / "radio-way.osc")}
    assert objs[("way", 100)].action == "modify"
    assert objs[("node", 9)].action == "create"
    assert objs[("node", 10)].action == "delete"

def test_refs_are_complete_and_ordered():
    objs = {(o.kind, o.object_id): o for o in parse_diff(FIX / "radio-way.osc")}
    assert objs[("way", 100)].refs == ["node:1", "node:2", "node:3"]

def test_node_has_no_refs():
    objs = {(o.kind, o.object_id): o for o in parse_diff(FIX / "radio-way.osc")}
    assert objs[("node", 9)].refs == []

def test_tags_parsed():
    objs = {(o.kind, o.object_id): o for o in parse_diff(FIX / "radio-way.osc")}
    assert objs[("way", 100)].tags["communication:amateur_radio:pota"] == "DE-0133"

def test_roots_selects_on_tag_key_prefix():
    objs = parse_diff(FIX / "radio-way.osc")
    keys = {(o.kind, o.object_id) for o in roots(objs, PREFIX)}
    assert keys == {("way", 100), ("node", 9)}

def test_root_with_two_matching_keys_appears_once():
    objs = parse_diff(FIX / "radio-way.osc")
    found = [o for o in roots(objs, PREFIX) if (o.kind, o.object_id) == ("node", 9)]
    assert len(found) == 1

def test_untagged_way_is_not_a_root():
    objs = parse_diff(FIX / "radio-way.osc")
    assert not any((o.kind, o.object_id) == ("way", 200) for o in roots(objs, PREFIX))

def test_delete_is_not_a_root():
    objs = parse_diff(FIX / "radio-way.osc")
    assert not any((o.kind, o.object_id) == ("node", 10) for o in roots(objs, PREFIX))

def test_deletes_extracted():
    objs = parse_diff(FIX / "radio-way.osc")
    assert [(o.kind, o.object_id) for o in deletes(objs)] == [("node", 10)]

def test_demotion_detected_when_tag_removed():
    """A way that WAS a root but arrives without the tag is a demotion."""
    objs = parse_diff(FIX / "demotion.osc")
    known = {"way:300"}
    dem = list(demotions(objs, PREFIX, known))
    assert [(o.kind, o.object_id) for o in dem] == [("way", 300)]

def test_demotion_not_reported_when_still_tagged():
    objs = parse_diff(FIX / "radio-way.osc")
    known = {"way:100"}
    dem = list(demotions(objs, PREFIX, known))
    assert dem == []

def test_relation_members_parsed():
    xml = """<?xml version='1.0' encoding='UTF-8'?>
    <osmChange version="0.6"><modify>
      <relation id="7" version="2" timestamp="2026-01-01T00:00:00Z">
        <member type="way" ref="11" role="outer"/>
        <member type="node" ref="12" role=""/>
        <member type="relation" ref="13" role="sub"/>
        <tag k="communication:amateur_radio:pota" v="X"/>
      </relation>
    </modify></osmChange>"""
    p = Path("/tmp/rel.osc"); p.write_text(xml)
    objs = parse_diff(p)
    assert objs[0].refs == ["way:11", "node:12", "relation:13"]

def test_malformed_xml_raises_with_sequence():
    p = Path("/tmp/bad.osc"); p.write_text("<osmChange><modify>")
    with pytest.raises(Exception):
        parse_diff(p)

def test_diff_object_is_frozen():
    o = DiffObject(kind="node", object_id=1, version=1, action="modify",
                   tags={}, refs=[], element=b"")
    with pytest.raises(Exception):
        o.kind = "way"
