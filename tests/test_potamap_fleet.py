"""The pota map instance: same image, different map data source."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FLEET = ROOT / "fleet" / "potamap"


def test_overpass_url_points_at_the_shim():
    text = (FLEET / "deployment.yaml").read_text(encoding="utf-8")
    assert "https://overpass-next.ea7klk.es/api/interpreter" in text
    assert "api.spainip.es/v1/overpass" not in text, (
        "the gateway proxies the old Overpass instance")


def test_pota_api_urls_are_left_to_the_image():
    """POTA catalogue/names/status/spots are the POTA API, not map data."""
    text = (FLEET / "deployment.yaml").read_text(encoding="utf-8")
    for name in ("POTA_CATALOGUE_URL", "POTA_NAMES_URL", "POTA_STATUS_URL", "POTA_SPOTS_URL"):
        assert name not in text, f"{name} should come from the image defaults"


def test_matomo_is_disabled():
    """Two hostnames into one site id would corrupt the existing figures."""
    text = (FLEET / "deployment.yaml").read_text(encoding="utf-8")
    assert "MATOMO_ENABLED" in text
    assert 'value: "false"' in text


def test_host_is_pota():
    ingress = (FLEET / "ingressroute.yaml").read_text(encoding="utf-8")
    assert "Host(`pota.ea7klk.es`)" in ingress


def test_image_is_pinned_by_digest():
    text = (FLEET / "deployment.yaml").read_text(encoding="utf-8")
    assert "@sha256:" in text, "a mutable tag would change behaviour on rebuild"
