"""The favicon: served, referenced, and the one recorded in provenance.

The icon is a third-party file, so the test that matters most is the checksum in
`PROVENANCE.txt` matching the bytes on disk. A favicon that is silently swapped
is exactly the kind of thing nobody notices, and here the swap would also change
whose trademark the service is displaying.
"""
import hashlib
import re
import struct
from pathlib import Path

import pytest
from tests.conftest import requires_db, shim_client

STATIC = Path(__file__).resolve().parent.parent / "overpass_nextgen" / "shim" / "static"
ICON = STATIC / "favicon.ico"
PROVENANCE = STATIC / "PROVENANCE.txt"


def test_the_icon_is_a_real_ico():
    data = ICON.read_bytes()
    reserved, kind, count = struct.unpack("<HHH", data[:6])
    assert (reserved, kind) == (0, 1)
    assert count >= 1
    sizes = set()
    for index in range(count):
        width, height = struct.unpack("<BB", data[6 + index * 16:8 + index * 16])
        sizes.add((width or 256, height or 256))
    # Browsers pick from these; one size only would look wrong in a tab strip
    # on a high-density display.
    assert {(16, 16), (32, 32)} <= sizes, sizes


def test_provenance_records_the_bytes_actually_shipped():
    recorded = re.search(r"sha256\s+([0-9a-f]{64})", PROVENANCE.read_text())
    assert recorded, "PROVENANCE.txt does not record a sha256"
    actual = hashlib.sha256(ICON.read_bytes()).hexdigest()
    assert actual == recorded.group(1), (
        "the icon changed without updating PROVENANCE.txt; it is a third-party "
        "mark and its origin has to stay recorded")


def test_provenance_states_where_it_came_from():
    text = PROVENANCE.read_text()
    assert "https://www.openstreetmap.org/favicon.ico" in text
    assert "trademark" in text.lower()


@pytest.fixture()
def client(conn):
    from overpass_nextgen.db import set_state
    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    conn.commit()
    with shim_client() as c:
        yield c


def test_the_icon_is_served(client):
    r = client.get("/favicon.ico")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/x-icon"
    assert r.content == ICON.read_bytes()


def test_the_icon_is_cached(client):
    """Browsers ask for this on every navigation; it never changes mid-release."""
    assert "max-age" in client.get("/favicon.ico").headers.get("cache-control", "")


@pytest.mark.parametrize("path", ["/dashboard", "/updates", "/queue", "/database"])
def test_every_page_declares_the_icon(client, path):
    body = client.get(path).text
    assert '<link rel="icon" href="/favicon.ico"' in body, path


def test_the_icon_route_is_not_in_the_api_schema():
    """It is page furniture, not part of the query surface."""
    from overpass_nextgen.shim.api import create_app
    app = create_app("postgresql://unused/unused")
    try:
        schema = app.openapi()
    finally:
        # Same reason as conftest.shim_client: create_app opens a pool, and an
        # app that is never shut down never closes it.
        app.state.pool.close()
    assert not any("favicon" in route for route in schema.get("paths", {}))
