"""The POTA map's popup lookup, held to osmtogeojson's real output shape.

potamap decides whether to bind a popup by reading the POTA tag off a feature.
For a relation it looked only in ``properties.relations[].tags`` -- but
osmtogeojson puts relation tags in ``relations[].reltags``. Nothing read
``reltags``, so for any feature whose park comes from a containing relation the
lookup returned nothing and no popup was bound.

That is why clicking a trail segment did nothing on pota.ea7klk.es: a superroute
is drawn as its member ways, and those members carry no tags of their own -- the
park's tags live on the relation above them.

These tests execute the patched functions with node against fixtures shaped
exactly as osmtogeojson emits them, rather than grepping for strings.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parent.parent / "fleet" / "potamap" / "app.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _run(fixture: dict, expression: str) -> str:
    """Evaluate an expression in a scope holding the app's lookup functions."""
    text = APP.read_text(encoding="utf-8")
    # the lookup functions depend on splitPotaReferences/normalizePotaReference
    helpers = text[text.index("function normalizePotaReference("):
                   text.index("function getPotaOfficialName(")]
    # If the helper is missing the file is unpatched; define it with the
    # original semantics (relation tags reached only through `tags`) so a
    # regression fails on behaviour rather than on a missing string.
    if "function relationTags(r) {" in text:
        lookup = text[text.index("function relationTags(r) {"):
                     text.index("function getPotaIdFromFeature(")]
    else:
        lookup = "function relationTags(r) { return (r && r.tags) || {}; }\n"
    start = text.index("function getPotaIdFromFeature(")
    end = text.index("return [...references];", text.index("function getPotaReferencesFromFeature("))
    end = text.index("}", end) + 1
    snippet = helpers + lookup + text[start:end]
    script = (
        snippet
        + "\nconst feature = " + json.dumps(fixture) + ";\n"
        + "console.log(JSON.stringify(" + expression + "));"
    )
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _segment(pota_id: str | None) -> dict:
    """A way member of a relation, as osmtogeojson emits it.

    The way has no tags of its own; the park is on the relation above it, in
    ``reltags``.
    """
    reltags = {}
    if pota_id:
        reltags = {"name": "Westweg", "communication:amateur_radio:pota": pota_id}
    return {
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": [[7.9, 47.8], [7.95, 47.85]]},
        "properties": {
            "type": "way", "id": 12345, "tags": {},
            "relations": [{"role": "", "rel": 62900, "reltags": reltags}],
        },
    }


def test_popup_lookup_reads_the_relation_tags():
    """Before the fix this returned null and no popup was bound."""
    fixture = _segment("DE-1016")
    assert _run(fixture, "getPotaIdFromFeature(feature)") == json.dumps("DE-1016")


def test_directly_tagged_feature_still_works():
    fixture = _segment(None)
    fixture["properties"]["tags"] = {"communication:amateur_radio:pota": "DE-0001"}
    assert _run(fixture, "getPotaIdFromFeature(feature)") == json.dumps("DE-0001")


def test_feature_with_no_park_returns_null():
    fixture = _segment(None)
    assert _run(fixture, "getPotaIdFromFeature(feature)") == "undefined"


def test_old_tags_shape_is_still_honoured():
    """Features derived from XML may carry relation tags under `tags`."""
    fixture = _segment(None)
    fixture["properties"]["relations"][0].pop("reltags")
    fixture["properties"]["relations"][0]["tags"] = {
        "communication:amateur_radio:pota": "DE-0002"}
    assert _run(fixture, "getPotaIdFromFeature(feature)") == json.dumps("DE-0002")


def test_reference_list_includes_relation_tags():
    fixture = _segment("DE-1016")
    assert _run(fixture, "getPotaReferencesFromFeature(feature)") == json.dumps(["DE-1016"])


def test_precompressed_copies_match_the_plain_files():
    """The image ships .gz siblings and nginx runs gzip_static.

    nginx prefers app.js.gz / index.html.gz for any client sending
    Accept-Encoding: gzip, which is every browser. Replacing only the plain file
    leaves the stale archive in place: the fix is deployed, the pod serves the
    new bytes on localhost, and the browser still gets the old code.
    """
    import gzip
    root = APP.parent
    for name in ("app.js", "index.html"):
        plain = (root / name).read_bytes()
        packed = (root / f"{name}.gz").read_bytes()
        assert gzip.decompress(packed) == plain, f"{name}.gz does not match {name}"


def test_deployment_mounts_the_precompressed_copies():
    """The mount list must cover every file nginx could pick."""
    deployment = (APP.parent / "deployment.yaml").read_text(encoding="utf-8")
    for name in ("app.js", "app.js.gz", "index.html", "index.html.gz"):
        assert f"subPath: {name}" in deployment, f"{name} is not mounted"


def test_map_uses_the_canvas_renderer_with_a_click_tolerance():
    """The SVG renderer has no hit tolerance, so a trail is unclickable.

    Measured on a Leaflet polyline with weight 4: SVG hits to 4px, canvas with
    tolerance 12 hits to 16px. The canvas renderer also replaces ~25,000 <path>
    nodes with one canvas.
    """
    text = APP.read_text(encoding="utf-8")
    assert "preferCanvas: true" in text
    assert "L.canvas({tolerance:" in text

    import re
    match = re.search(r"tolerance:\s*(\d+)", text)
    assert match and int(match.group(1)) >= 10, (
        "a tolerance below ~10px is barely larger than the stroke itself")


def test_script_tag_carries_a_cache_buster():
    """app.js is served with max-age=3600; a new query defeats a stale copy."""
    index = (APP.parent / "index.html").read_text(encoding="utf-8")
    assert "app.js?v=" in index, "without a version, browsers keep the old file for an hour"


def test_no_reference_to_the_old_overpass_instance():
    """Map data must come from the shim, including the code's own fallback.

    config.js supplies the URL. The fallback only applies when config.js is
    missing or unreadable -- and in that case silently querying the old
    instance would serve a different dataset instead of failing visibly.
    """
    for path in sorted(APP.parent.glob("*.js")) + [APP.parent / "index.html"]:
        if path.name.endswith(".gz"):
            continue
        text = path.read_text(encoding="utf-8")
        assert "api.spainip.es/v1/overpass" not in text, f"{path.name} still names the old Overpass"
        assert "overpass.ea7klk.es" not in text, f"{path.name} still names the old Overpass"

    assert "overpass-next.ea7klk.es" in APP.read_text(encoding="utf-8")
