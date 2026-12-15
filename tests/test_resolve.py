"""Overpass resolver: one object per request, direct members only, logged."""
import socket

import pytest

from overpass_nextgen.resolve import (OverpassClient, OverpassError,
                                      build_query, parse_overpass)

NODE_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="Overpass API">
 <meta osm_base="2026-12-15T11:51:02Z"/>
 <node id="1" version="3" timestamp="2025-01-20T12:09:19Z" lat="50.0" lon="7.0">
  <tag k="a" v="b"/>
 </node>
</osm>"""

WAY_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6">
 <node id="1" version="1" lat="50.0" lon="7.0"/>
 <node id="2" version="1" lat="51.0" lon="8.0"/>
 <way id="10" version="5">
  <nd ref="1"/><nd ref="2"/>
  <tag k="highway" v="path"/>
 </way>
</osm>"""

REL_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6">
 <relation id="20" version="4">
  <member type="way" ref="10" role="outer"/>
  <member type="node" ref="1" role=""/>
 </relation>
</osm>"""

EMPTY_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6"><meta osm_base="2026-12-15T11:51:02Z"/></osm>"""


class FakeTransport(OverpassClient):
    def __init__(self, status=200, body=WAY_XML, headers=None, exc=None, **kw):
        self.status = status
        self.body = body
        self.response_headers = headers or {}
        self.exc = exc
        self.calls = []
        kw.setdefault("base_url", "https://overpass.openstreetmap.fr/api/interpreter")
        kw.setdefault("user_agent", "overpass-nextgen/test (+https://example.org; a@example.org)")
        kw.setdefault("referer", "https://example.org")
        kw.setdefault("contact", "a@example.org")
        super().__init__(**kw)

    def _transport(self, url, body, headers, timeout):
        self.calls.append({"url": url, "body": body, "headers": headers,
                           "timeout": timeout})
        if self.exc is not None:
            raise self.exc
        return self.status, self.response_headers, self.body


# --- queries: strictly one object, one level ------------------------------

def test_node_query_requests_only_that_node():
    q = build_query("node", 123, 25)
    assert q == "[out:xml][timeout:25];node(id:123);out meta;"
    assert ">>" not in q and ">;" not in q


def test_way_query_adds_direct_nodes_only():
    q = build_query("way", 10, 25)
    assert "way(id:10)->.w;" in q
    assert "node(w.w)" in q
    assert "node(" in q and "way(" not in q.split("->.w;", 1)[1]
    assert ">>" not in q and ">;" not in q


def test_relation_query_adds_direct_members_only():
    q = build_query("relation", 20, 25)
    assert "relation(id:20)->.r;" in q
    for clause in ("node(r.r)", "way(r.r)", "rel(r.r)"):
        assert clause in q
    assert q.count("id:") == 1, "one queued key per request"
    assert ">>" not in q and ">;" not in q


def test_build_query_rejects_unknown_kind():
    with pytest.raises(ValueError):
        build_query("banana", 1)


# --- parsing --------------------------------------------------------------

def test_parse_way_returns_way_and_its_nodes():
    objects = parse_overpass(WAY_XML)
    by_key = {o.key: o for o in objects}
    assert set(by_key) == {"node:1", "node:2", "way:10"}
    assert by_key["way:10"].version == 5
    assert by_key["way:10"].refs == ["node:1", "node:2"]
    assert by_key["node:1"].lat == 50.0 and by_key["node:1"].lon == 7.0
    assert by_key["way:10"].tags == {"highway": "path"}


def test_parse_relation_keeps_member_roles_and_refs():
    objects = parse_overpass(REL_XML)
    rel = objects[0]
    assert rel.key == "relation:20"
    assert rel.refs == ["way:10", "node:1"]


def test_parse_empty_response_is_an_empty_list():
    assert parse_overpass(EMPTY_XML) == []


def test_html_error_page_is_rejected():
    html = b"<html><body><p><strong>Error</strong>: runtime error</p></body></html>"
    with pytest.raises(OverpassError) as e:
        parse_overpass(html)
    assert e.value.outcome == "overpass_error"


def test_remark_is_a_failure_not_a_partial_answer():
    body = (b'<?xml version="1.0"?><osm version="0.6">'
            b'<remark> runtime error: Query timed out in "recurse" at line 2 </remark>'
            b'<node id="1" version="1" lat="1" lon="2"/></osm>')
    with pytest.raises(OverpassError) as e:
        parse_overpass(body)
    assert e.value.outcome == "timeout"


def test_malformed_xml_is_rejected():
    with pytest.raises(OverpassError):
        parse_overpass(b"not xml")


# --- client: request shape, headers, logging ------------------------------

def test_request_is_one_post_with_headers_and_contact():
    c = FakeTransport()
    reported = []
    c.on_request = reported.append
    objects = c.fetch_one("way", 10, target="way:10", attempt=1)
    assert [o.key for o in objects][-1] == "way:10"
    assert len(c.calls) == 1
    call = c.calls[0]
    assert call["url"].startswith("https://overpass.openstreetmap.fr/api/interpreter?")
    assert "contact=a%40example.org" in call["url"]
    assert "data=" in call["body"].decode()
    assert call["headers"]["User-Agent"].startswith("overpass-nextgen/")
    assert call["headers"]["Referer"] == "https://example.org"
    assert call["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert reported[0]["endpoint"] == "overpass.openstreetmap.fr"
    assert reported[0]["target"] == "way:10"
    assert reported[0]["attempt"] == 1
    assert reported[0]["status"] == 200
    assert reported[0]["outcome"] == "ok"
    assert reported[0]["nbytes"] == len(WAY_XML)


def test_empty_response_is_logged_as_empty():
    reported = []
    c = FakeTransport(body=EMPTY_XML, on_request=reported.append)
    assert c.fetch_one("node", 999, target="node:999") == []
    assert reported[0]["outcome"] == "empty"


def test_429_raises_with_retry_after_and_logs():
    reported = []
    c = FakeTransport(status=429, body=b"slow down",
                      headers={"Retry-After": "90"}, on_request=reported.append)
    with pytest.raises(OverpassError) as e:
        c.fetch_one("node", 1)
    assert e.value.status == 429 and e.value.outcome == "http_429"
    assert e.value.retry_after == 90.0
    assert reported[0]["outcome"] == "http_429"


def test_503_is_logged_as_http_5xx():
    reported = []
    c = FakeTransport(status=503, body=b"busy", on_request=reported.append)
    with pytest.raises(OverpassError) as e:
        c.fetch_one("node", 1)
    assert e.value.outcome == "http_5xx"
    assert reported[0]["outcome"] == "http_5xx"


def test_timeout_is_logged_as_timeout():
    reported = []
    c = FakeTransport(exc=socket.timeout("timed out"), on_request=reported.append)
    with pytest.raises(OverpassError) as e:
        c.fetch_one("node", 1)
    assert e.value.outcome == "timeout"
    assert reported[0]["outcome"] == "timeout"
    assert reported[0]["status"] == 0


def test_network_error_is_logged():
    reported = []
    c = FakeTransport(exc=OSError("connection reset"), on_request=reported.append)
    with pytest.raises(OverpassError) as e:
        c.fetch_one("node", 1)
    assert e.value.outcome == "network"
    assert reported[0]["outcome"] == "network"


def test_remark_after_200_is_logged_as_timeout():
    reported = []
    body = (b'<osm version="0.6"><remark>runtime error: Query timed out</remark></osm>')
    c = FakeTransport(body=body, on_request=reported.append)
    with pytest.raises(OverpassError) as e:
        c.fetch_one("way", 10)
    assert e.value.outcome == "timeout"
    assert reported[0]["outcome"] == "timeout"
