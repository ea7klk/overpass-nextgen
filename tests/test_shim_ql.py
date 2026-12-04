"""Overpass QL parsing: the deployed shapes, and the language around them.

The old parser matched a list of examples. These tests describe the language:
every case here is a construct Overpass accepts, and the assertion is about the
AST it should produce, not about a particular string happening to work.
"""
import pytest

from overpass_nextgen.shim.ql import (Out, QueryError, Recurse, Select, SetRef,
                                     TagFilter, Union, parse)


# --- the deployed consumers ----------------------------------------------

def test_hamradiomap_shape():
    q = ('[out:json][timeout:25];\n(\n'
         '  nwr["communication:amateur_radio:pota"](50.9,7.0,51.0,7.3);\n'
         ');\nout count;')
    program = parse(q)
    assert program.out_format == "json"
    assert program.timeout == 25
    union = program.statements[0]
    assert isinstance(union, Union) and len(union.branches) == 1
    select = union.branches[0]
    assert select.kinds == ("node", "way", "relation")
    assert select.tags == (TagFilter(key="communication:amateur_radio:pota", op="exists"),)
    assert select.bbox == (50.9, 7.0, 51.0, 7.3)
    assert isinstance(program.statements[1], Out)
    assert program.statements[1].modes == ("count",)


def test_union_of_two_keys():
    q = ('[out:json][timeout:25];\n(\n'
         ' nwr["communication:amateur_radio:pota"](1,2,3,4);\n'
         ' nwr["communication:amateur_radio:sota"](1,2,3,4);\n);\nout center tags;')
    program = parse(q)
    union = program.statements[0]
    assert len(union.branches) == 2
    assert program.statements[1].modes == ("center", "tags")


def test_single_selector_without_union_parens():
    program = parse('[out:json];node(50.9,7.0,51.0,7.3);out 3;')
    assert isinstance(program.statements[0], Select)
    assert program.statements[1].limit == 3


def test_bare_key_and_value_are_accepted():
    """Overpass does not require quotes around simple keys and values."""
    select = parse('[out:json];node[amenity=pub];out;').statements[0]
    assert select.tags == (TagFilter(key="amenity", op="eq", value="pub"),)


# --- filters --------------------------------------------------------------

def test_tag_operators():
    select = parse('[out:json];nwr["a"!="b"]["c"~"^x"]["d"!~"y"][!"e"][~"k.*"~"v.*"];out;').statements[0]
    assert [f.op for f in select.tags] == ["neq", "regex", "notregex", "missing", "keyregex"]


def test_id_selector():
    select = parse('[out:json];relation(62900);out;').statements[0]
    assert select.ids == (62900,)
    assert select.bbox is None


def test_id_list_selector():
    select = parse('[out:json];node(1,2,3);out;').statements[0]
    assert select.ids == (1, 2, 3)


def test_four_numbers_are_a_bbox_not_ids():
    select = parse('[out:json];node(1,2,3,4);out;').statements[0]
    assert select.bbox == (1.0, 2.0, 3.0, 4.0)
    assert select.ids == ()


def test_around_filter():
    select = parse('[out:json];nwr(around:500,51.0,-0.6);out;').statements[0]
    assert select.around == (500.0, 51.0, -0.6)


def test_poly_filter():
    select = parse('[out:json];node(poly:"51 -0.6 51 -0.5 51.1 -0.5");out;').statements[0]
    assert select.poly[0] == (51.0, -0.6)
    assert len(select.poly) == 3


def test_global_bbox_setting():
    program = parse('[out:json][bbox:50.9,7.0,51.0,7.3];node["a"];out;')
    assert program.bbox == (50.9, 7.0, 51.0, 7.3)


# --- statements -----------------------------------------------------------

def test_named_set_and_reference():
    program = parse('[out:json];node["a"]->.x;.x out;')
    assert program.statements[0].into == "x"
    assert isinstance(program.statements[1], SetRef)
    assert program.statements[1].name == "x"


def test_recursion_forms():
    for token, direction in ((">", "down"), ("<", "up"), (">>", "down_all"), ("<<", "up_all")):
        program = parse(f'[out:json];way(1);{token};out;')
        assert isinstance(program.statements[1], Recurse)
        assert program.statements[1].direction == direction


def test_full_recurse_idiom():
    """`out body; >; out skel qt;` is the standard way to fetch a closure."""
    program = parse('[out:json];rel(62900);out body;>;out skel qt;')
    assert [type(s).__name__ for s in program.statements] == ["Select", "Out", "Recurse", "Out"]
    assert program.statements[3].order == "qt"
    assert program.statements[3].modes == ("skel",)


# --- out ------------------------------------------------------------------

def test_out_modes():
    for mode in ("ids", "skel", "body", "tags", "meta", "center", "geom"):
        assert parse(f'[out:json];node(1);out {mode};').statements[1].modes == (mode,)


def test_out_default_is_body():
    assert parse('[out:json];node(1);out;').statements[1].modes == ("body",)


def test_out_limit_after_mode():
    assert parse('[out:json];node(1);out body 7;').statements[1].limit == 7


def test_out_qt():
    assert parse('[out:json];node(1);out body qt;').statements[1].order == "qt"


# --- formats --------------------------------------------------------------

def test_xml_is_the_overpass_default():
    assert parse('node(1);out;').out_format == "xml"


def test_json_and_xml_are_accepted():
    assert parse('[out:json];node(1);out;').out_format == "json"
    assert parse('[out:xml];node(1);out;').out_format == "xml"


def test_csv_is_refused_by_name():
    with pytest.raises(QueryError, match="csv"):
        parse('[out:csv(::id)];node(1);out;')


# --- refusals -------------------------------------------------------------

def test_empty_query():
    with pytest.raises(QueryError):
        parse('')


@pytest.mark.parametrize("text,needle", [
    ('[out:json];area(3600);out;', "area"),
    ('[out:json][date:"2020-01-01T00:00:00Z"];node(1);out;', "date"),
    ('[out:json];node(1);foreach->.x(out;);', "foreach"),
    ('[out:json];node(1);if(count(nodes) > 0) { out; }', "if"),
    ('[out:json];node(1);out;\n', None),          # trailing whitespace is fine
])
def test_refusals_name_the_construct(text, needle):
    if needle is None:
        parse(text)
        return
    with pytest.raises(QueryError, match=needle):
        parse(text)


def test_history_settings_are_refused_because_there_is_no_history():
    for setting in ('[date:"2020-01-01T00:00:00Z"]', '[diff:"2020-01-01T00:00:00Z"]'):
        with pytest.raises(QueryError, match="history|historical"):
            parse(f'[out:json]{setting};node(1);out;')


def test_unterminated_string_is_an_error():
    with pytest.raises(QueryError, match="unterminated"):
        parse('[out:json];node["a];out;')


def test_missing_out_is_allowed():
    """`node(1);` is a valid query; Overpass simply returns nothing."""
    program = parse('[out:json];node(1);')
    assert program.statements
