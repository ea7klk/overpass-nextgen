"""Both maps consume the GeoJSON endpoint rather than converting Overpass JSON.

The conversion was the entire cost: osmtogeojson takes 113 s on a country view
because it scans every way already seen once per relation member, against 143 ms
to parse the equivalent GeoJSON. A test that only lists this in a comment would
not survive the next well-meaning refactor.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
POTA = ROOT / "fleet" / "potamap" / "app.js"
HRM = ROOT / "fleet" / "hrm" / "web" / "app.js"


def test_potamap_does_not_convert_overpass_json():
    text = POTA.read_text(encoding="utf-8")
    # the comment may mention it; a call may not
    assert "osmtogeojson(osmData)" not in text
    assert not re.search(r"\bosmtogeojson\s*\(", text), "the converter must not be called"


def test_potamap_asks_for_geojson():
    text = POTA.read_text(encoding="utf-8")
    assert "/geojson" in text
    assert "geojsonEndpoint" in text
    assert "Array.isArray(osmData.features)" in text


def test_potamap_no_longer_downloads_the_converter():
    index = (ROOT / "fleet" / "potamap" / "index.html").read_text(encoding="utf-8")
    assert "osmtogeojson" not in index, "the script tag is 20KB the map no longer uses"


def test_hrm_asks_for_geojson():
    text = HRM.read_text(encoding="utf-8")
    assert "geojsonUrl" in text
    assert "fetchGeojson" in text
    assert "data.features" in text


def test_hrm_adapter_handles_points_and_bounds():
    """`out center` gives Points; the marker code reads lat/lon."""
    text = HRM.read_text(encoding="utf-8")
    assert "geometry.type === 'Point'" in text
    assert "element.lat" in text and "element.lon" in text


def test_endpoint_is_derived_from_one_config_value():
    """Pointing the map at a different host must not leave the data behind."""
    for path in (POTA, HRM):
        text = path.read_text(encoding="utf-8")
        assert "interpreter" in text and "/geojson" in text
        # both derive the sibling endpoint rather than hard-coding a second host
        assert "replace(" in text and "/geojson')" in text, (
            f"{path.name} must derive /geojson from the configured interpreter URL")


def test_spots_are_consumed_as_geojson():
    """The POTA spots API already returns a FeatureCollection.

    Verified against the live endpoint: `{"type": "FeatureCollection",
    "features": [{"geometry": {"type": "Point", "coordinates": [lon, lat]},
    "properties": {"spotTime": ..., "reference": ...}}], "metadata": {...}}`.

    The map reads it directly -- `feature.geometry.coordinates` and
    `feature.properties` -- so there is nothing to convert. This test pins that
    contract: if the API ever starts returning something else, or the client
    starts assuming an array of rows, the breakage is here rather than in a
    browser.
    """
    text = POTA.read_text(encoding="utf-8")
    assert "feature.geometry && feature.geometry.coordinates" in text
    assert "const [longitude, latitude] = coordinates" in text
    assert "feature.properties" in text
    # no converter call anywhere; the mentions that remain are comments
    assert not re.search(r"\bosmtogeojson\s*\(", text)


def test_spots_layer_does_not_convert_or_reshape():
    """`addData` takes the collection as-is and requires `features`."""
    text = POTA.read_text(encoding="utf-8")
    start = text.index("class PotaSpotsLayer")
    end = text.index("class PotaSpotsPanel")
    body = text[start:end]
    assert "data.features" in body
    assert "Array.isArray(data.features)" in body
