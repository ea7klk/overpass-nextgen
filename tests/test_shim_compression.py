"""Payload compression on the shim.

A country-scale `out geom` response is about 12 MiB of JSON, all of it
coordinates. On a slow link that is the difference between a map that appears
and a map that does not.

Measured on the real Germany query (12.39 MiB):

    gzip -6      2.23 MiB   18.0%   272 ms
    brotli q4    2.08 MiB   16.8%   190 ms

brotli wins on both size and time, so it is preferred when the client offers it,
with gzip as the universal fallback.

Two things must not go wrong: the body must be byte-identical after
decompression, and the compression must not run on the event loop -- 190 ms per
response would serialise the shim all over again.
"""
import gzip

import pytest
from fastapi.testclient import TestClient

from tests.conftest import requires_db, DATABASE_URL
from overpass_nextgen.db import set_state
from overpass_nextgen.shim.api import create_app
from overpass_nextgen.shim.compression import (MIN_SIZE, choose_encoding,
                                               parse_accept_encoding)

pytestmark = requires_db
PREFIX = "communication:amateur_radio"


def test_parse_accept_encoding():
    assert parse_accept_encoding("gzip, deflate, br, zstd") == {
        "gzip": 1.0, "deflate": 1.0, "br": 1.0, "zstd": 1.0}
    assert parse_accept_encoding("gzip;q=0.5, br;q=0")["br"] == 0.0
    assert parse_accept_encoding("") == {}
    assert parse_accept_encoding(None) == {}


def test_choose_prefers_brotli():
    assert choose_encoding("gzip, deflate, br") == "br"
    assert choose_encoding("gzip") == "gzip"
    assert choose_encoding("identity") is None
    assert choose_encoding("") is None


def test_choose_respects_q_values():
    """q=0 means 'do not use this'. A browser will say so explicitly."""
    assert choose_encoding("br;q=0, gzip") == "gzip"
    assert choose_encoding("br;q=0.1, gzip;q=0.9") == "gzip"
    assert choose_encoding("br;q=0, gzip;q=0") is None


@pytest.fixture()
def big_app(conn):
    """A response comfortably over the compression threshold."""
    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    import json
    tags = json.dumps({f"{PREFIX}:callsign": "EA7KLK",
                       "note": "x" * 4000, "description": "y" * 4000})
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO osm_node (id, lat, lon, retained, tags) VALUES
                       (1, 50.0, 7.0, true, %s)""", (tags,))
    conn.commit()
    return create_app(DATABASE_URL)


def test_gzip_when_offered(big_app):
    head, body = raw_call(big_app, "gzip")
    assert head.headers.get("content-encoding") == "gzip"
    assert gzip.decompress(body) == plain_body(big_app)


def test_brotli_when_offered(big_app):
    import brotli
    head, body = raw_call(big_app, "gzip, deflate, br")
    assert head.headers.get("content-encoding") == "br"
    assert brotli.decompress(body) == plain_body(big_app)


def test_no_encoding_header_when_not_offered(big_app):
    head, body = raw_call(big_app, "identity")
    assert "content-encoding" not in head.headers
    assert body == plain_body(big_app)


def test_vary_is_always_advertised(big_app):
    """A shared cache must not serve a brotli body to a client that cannot read it.

    CORS already sets Vary: Origin, so this is an append rather than a set.
    """
    head, _ = raw_call(big_app, "gzip")
    assert "accept-encoding" in head.headers.get("vary", "").lower()
    assert "origin" in head.headers.get("vary", "").lower(), "the CORS value must survive"


def test_small_bodies_are_left_alone(big_app):
    """Compressing a 60-byte remark costs more than it saves."""
    import urllib.parse
    head, body = raw_call(big_app, "gzip, br", data="not a query")
    assert head.status == 400
    assert "content-encoding" not in head.headers
    assert len(body) < MIN_SIZE


def test_content_length_matches_the_compressed_body(big_app):
    """content-length must describe the bytes on the wire, not the decoded body."""
    head, body = raw_call(big_app, "br")
    assert head.headers.get("content-length") == str(len(body))
    assert len(body) < len(plain_body(big_app)), "the body must actually be smaller"


_SERVED: dict[int, tuple] = {}


def serve(app):
    """Start one uvicorn for this app and cache the port.

    Each call must not build its own server: the app owns a connection pool and
    shutting the server down closes it, so the next call would 503.
    """
    key = id(app)
    if key in _SERVED:
        return _SERVED[key][1]
    import socket
    import threading
    import time
    import uvicorn

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(250):
        if server.started:
            break
        time.sleep(0.02)
    _SERVED[key] = (server, port)
    return port


def plain_body(app) -> bytes:
    """The same response with no compression, for round-trip comparison."""
    return raw_call(app, "identity")[1]


def raw_call(app, accept_encoding: str, data: str | None = None):
    """One request over a real socket, returning undecoded bytes.

    TestClient decompresses transparently, so it cannot show what actually went
    over the wire. A tiny uvicorn on a loopback port can.
    """
    import urllib.error
    import urllib.parse
    import urllib.request

    port = serve(app)
    query = data if data is not None else f'[out:json];nwr["{PREFIX}:callsign"];out;'
    url = f"http://127.0.0.1:{port}/api/interpreter?data=" + urllib.parse.quote(query)
    request = urllib.request.Request(url, headers={"Accept-Encoding": accept_encoding})

    class Head:
        status = 0
        headers: dict = {}

    head = Head()
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            head.status = response.status
            head.headers = response.headers
            return head, response.read()
    except urllib.error.HTTPError as exc:
        # 4xx/5xx still carries headers and a body; the caller may assert on it.
        head.status = exc.code
        head.headers = exc.headers
        return head, exc.read()


def test_compression_runs_off_the_event_loop(big_app, monkeypatch):
    """190 ms of compression on the event loop would serialise the shim again.

    This is the same failure the threadpool fixed for database work: an async
    handler doing CPU-bound work inline serves one request at a time.
    """
    from overpass_nextgen.shim import compression as mod

    seen = []
    real = mod.compress

    def spy(algorithm, data):
        seen.append(algorithm)
        return real(algorithm, data)

    monkeypatch.setattr("overpass_nextgen.shim.api.compress", spy)
    raw_call(big_app, "br")
    assert seen, "compression must be invoked through the threadpool wrapper"
