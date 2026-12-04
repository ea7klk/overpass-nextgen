"""The Overpass QL subset the deployed consumers actually use."""
import pytest
from overpass_nextgen.shim.parser import parse, QueryError, Query

def test_hamradiomap_shape():
    q = '[out:json][timeout:25];\n(\n  nwr["communication:amateur_radio:pota"](50.9,7.0,51.0,7.3);\n);\nout count;'
    parsed = parse(q)
    assert parsed.output == "count"
    assert len(parsed.selectors) == 1
    s = parsed.selectors[0]
    assert s.kind == "nwr" and s.key == "communication:amateur_radio:pota"
    assert s.bbox == (50.9, 7.0, 51.0, 7.3)

def test_multiple_selectors_union():
    q = '''[out:json][timeout:25];
    (
      nwr["communication:amateur_radio:pota"](1,2,3,4);
      nwr["communication:amateur_radio:sota"](1,2,3,4);
    );
    out center tags;'''
    parsed = parse(q)
    assert len(parsed.selectors) == 2
    assert parsed.output == "center tags"

def test_single_selector_without_union_parens():
    q = '[out:json];node(50.9,7.0,51.0,7.3);out 3;'
    parsed = parse(q)
    assert parsed.selectors[0].kind == "node"
    assert parsed.output == ""          # no projection qualifier, just a limit
    assert parsed.limit == 3

def test_key_value_match():
    q = '[out:json];nwr["communication:amateur_radio:pota"="DE-0133"](1,2,3,4);out;'
    s = parse(q).selectors[0]
    assert s.key == "communication:amateur_radio:pota"
    assert s.value == "DE-0133"

def test_out_body():
    assert parse('[out:json];node(1,2,3,4);out body;').output == "body"

def test_out_plain():
    assert parse('[out:json];node(1,2,3,4);out;').output == ""

def test_rejects_unknown_construct_loudly():
    with pytest.raises(QueryError, match="around"):
        parse('[out:json];way(around:100,1,2);out;')

def test_rejects_recursion():
    with pytest.raises(QueryError):
        parse('[out:json];way(1,2,3,4);>;out;')

def test_rejects_empty_query():
    with pytest.raises(QueryError):
        parse('')

def test_rejects_missing_out():
    with pytest.raises(QueryError, match="out"):
        parse('[out:json];node(1,2,3,4);')

def test_rejects_bad_bbox():
    with pytest.raises(QueryError, match="bbox"):
        parse('[out:json];node(1,2,3);out;')

def test_rejects_non_json_output():
    with pytest.raises(QueryError):
        parse('[out:xml];node(1,2,3,4);out;')

def test_timeout_is_optional():
    assert parse('[out:json];node(1,2,3,4);out;').timeout is None
    assert parse('[out:json][timeout:60];node(1,2,3,4);out;').timeout == 60

def test_whitespace_and_newlines_tolerated():
    q = '[out:json]\n[\ntimeout : 25 ];\n(\n\nnwr["a:b"](1,2,3,4)\n);\nout count;'
    assert parse(q).output == "count"

def test_query_is_immutable():
    q = parse('[out:json];node(1,2,3,4);out;')
    with pytest.raises(Exception):
        q.output = "count"
