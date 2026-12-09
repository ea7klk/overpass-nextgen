"""The growth graph: sampling, bucketing, the SVG, and the page it lands on.

Two properties matter here and neither is "the HTML contains a polyline".

* The graph must start when the database did. The first point is the bootstrap
  load, which is the only size nobody can recover later.
* Zooming must not be a lie. The chart is drawn on the server and redrawn in the
  browser, so the axis arithmetic exists twice; these tests pin the server's, and
  the script's is deliberately the same algorithm written plainly.
"""
import json
import re
import shutil
import subprocess

import pytest
from tests.conftest import requires_db, shim_client

from overpass_nextgen.inventory import _bucket, growth_report, record_sample
from overpass_nextgen.shim import chart
from overpass_nextgen.shim.dashboard import STYLE


def point(when: str, size: int = 1200, objects: int = 100):
    from datetime import datetime
    return {"sampled_at": when, "size_bytes": size, "objects": objects,
            "source": "worker"}


# --- axis arithmetic ------------------------------------------------------

@pytest.mark.parametrize("low,high", [(1192, 2271), (5, 5), (0, 10), (1180, 1200),
                                      (0, 6_000_000), (2266.2, 2271.4)])
def test_ticks_are_few_and_round(low, high):
    """Readable numbers, and not so many that the axis becomes a hatch.

    The flat case is the regression: a step below 1 used to derive its magnitude
    from the digit count of the step, which yields 0.001 for anything under ten,
    and drew 216 grid lines across a chart whose values had not moved.
    """
    ticks = chart._nice_ticks(low, high)
    assert 2 <= len(ticks) <= 8, ticks
    steps = {round(b - a, 6) for a, b in zip(ticks, ticks[1:])}
    assert len(steps) == 1, f"uneven ticks: {ticks}"
    step = steps.pop()
    mantissa = step / 10 ** __import__("math").floor(__import__("math").log10(step))
    assert round(mantissa, 3) in (1, 2, 2.5, 3, 5), f"unround step {step}"


def test_label_granularity_follows_the_span():
    assert chart._label_style(3600) == "%d %b %H:%M"
    assert chart._label_style(5 * 86400) == "%d %b"
    assert chart._label_style(400 * 86400) == "%b %Y"


# --- rendering ------------------------------------------------------------

def test_no_samples_says_so_rather_than_drawing_an_empty_box():
    html = chart.render([])
    assert "No samples yet" in html
    assert "<svg" not in html


def test_one_sample_is_a_point_and_says_why_there_is_no_line():
    html = chart.render([point("2026-12-04T13:12:41+00:00", 1_192 * 1024 * 1024)])
    assert "<circle" in html
    assert "One sample so far" in html
    assert "<polyline" not in html


def test_many_samples_draw_a_line_through_all_of_them():
    points = [point(f"2026-12-0{day}T12:00:00+00:00", 1200 + day * 100)
              for day in range(1, 6)]
    html = chart.render(points)
    coords = re.search(r'<polyline id=g-line points="([^"]+)"', html).group(1)
    assert len(coords.split()) == len(points)
    assert "One sample" not in html


def test_the_data_block_matches_the_drawn_line():
    """The browser redraws from this block; if it disagrees, zooming lies."""
    points = [point("2026-12-04T13:12:41+00:00", 1_192 * 1024 * 1024),
              point("2026-12-09T12:00:00+00:00", 2_271 * 1024 * 1024)]
    html = chart.render(points)
    block = re.search(r'<script type=application/json id=growth-data>(.*?)</script>',
                      html, re.S).group(1)
    data = json.loads(block)
    assert len(data["points"]) == 2
    assert data["points"][0][1] == pytest.approx(1192, abs=0.5)
    assert data["points"][1][1] == pytest.approx(2271, abs=0.5)
    # Milliseconds since the epoch, because that is what Date() takes.
    assert data["points"][0][0] == 1796389961000


def test_the_svg_describes_itself_for_a_screen_reader():
    html = chart.render([point("2026-12-04T13:12:41+00:00"), point("2026-12-09T12:00:00+00:00")])
    label = re.search(r'aria-label="([^"]+)"', html, re.S).group(1)
    assert "2026-12-04 13:12" in label and "2026-12-09 12:00" in label


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_zoom_script_parses():
    """It is inline and untested by the browser run in CI; a syntax error would
    leave the chart static and look like a design choice."""
    result = subprocess.run(["node", "--check", "-"], input=chart._SCRIPT,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


# --- bucketing ------------------------------------------------------------

def test_bucketing_caps_the_point_count_but_keeps_the_ends():
    points = [point(f"2026-12-{day:02d}T00:00:00+00:00", 1000 + day)
              for day in range(1, 31)]
    kept = _bucket(points, 10)
    assert len(kept) <= 10
    assert kept[0]["sampled_at"] == points[0]["sampled_at"]
    assert kept[-1]["sampled_at"] == points[-1]["sampled_at"]


def test_bucketing_never_drops_the_bootstrap_sample():
    """The first point is when the database was populated.

    This is the whole premise of the graph, and the first version of the
    thinning rule lost it: keeping the last sample of each slot left the oldest
    slot represented by its newest member. On a series this size that moved the
    left edge from the bootstrap to the first worker sample days later.
    """
    points = [point(f"2026-12-{day:02d}T00:00:00+00:00", 1000 + day)
              for day in range(1, 31)]
    for limit in (2, 3, 5, 10, 100):
        assert _bucket(points, limit)[0]["sampled_at"] == points[0]["sampled_at"], limit


def test_bucketing_keeps_the_newest_sample_in_each_slot():
    """Last, not mean: between samples the database only grew."""
    points = [point("2026-12-01T00:00:00+00:00", 1000),
              point("2026-12-01T00:10:00+00:00", 1010),
              point("2026-12-01T00:20:00+00:00", 1020),
              point("2026-12-01T00:30:00+00:00", 1030)]
    kept = _bucket(points, 4)
    assert [p["size_bytes"] for p in kept] == [1000, 1010, 1020, 1030]
    # Two slots cannot hold both ends and a middle; the ends win.
    assert [p["size_bytes"] for p in _bucket(points, 2)] == [1000, 1030]


def test_bucketing_into_three_keeps_one_middle_sample():
    points = [point(f"2026-12-01T0{hour}:00:00+00:00", 1000 + hour)
              for hour in range(6)]
    kept = _bucket(points, 3)
    assert len(kept) == 3
    assert kept[0]["size_bytes"] == 1000 and kept[-1]["size_bytes"] == 1005


def test_bucketing_leaves_a_short_series_alone():
    points = [point(f"2026-12-0{day}T00:00:00+00:00") for day in range(1, 5)]
    assert _bucket(points, 240) == points


# --- sampling -------------------------------------------------------------

@requires_db
def test_a_sample_records_size_and_objects(conn):
    assert record_sample(conn, "worker") is True
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT size_bytes, objects, source FROM database_sample")
        size, objects, source = cur.fetchone()
    assert size > 0 and objects >= 0 and source == "worker"


@requires_db
def test_the_throttle_refuses_a_second_sample(conn):
    """The worker asks on every pass; almost every pass must be told no."""
    assert record_sample(conn, "worker", min_interval_seconds=300) is True
    conn.commit()
    assert record_sample(conn, "worker", min_interval_seconds=300) is False
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM database_sample")
        assert cur.fetchone()[0] == 1


@requires_db
def test_without_a_throttle_each_call_records(conn):
    """Bootstrap wants exactly one sample and no suppression."""
    record_sample(conn, "bootstrap")
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM database_sample")
        assert cur.fetchone()[0] == 1


# --- the report -----------------------------------------------------------

def seed_samples(conn, rows):
    with conn.cursor() as cur:
        for when, size, objects in rows:
            cur.execute(
                """INSERT INTO database_sample (sampled_at, size_bytes, objects, source)
                   VALUES (%s, %s, %s, 'worker')""", (when, size, objects))
    conn.commit()


@requires_db
def test_the_report_starts_at_the_bootstrap_sample(conn):
    seed_samples(conn, [
        ("2026-12-04T13:12:41+00:00", 1_192 * 1024 * 1024, 5_426_462),
        ("2026-12-09T12:00:00+00:00", 2_271 * 1024 * 1024, 6_671_931),
    ])
    report = growth_report(conn)
    assert report["first"].startswith("2026-12-04T13:12:41")
    assert report["samples"][0]["objects"] == 5_426_462
    assert report["sampled"] == 2


@requires_db
def test_a_range_excludes_older_samples(conn):
    seed_samples(conn, [
        ("2026-11-01T00:00:00+00:00", 1000, 1),
        ("2026-12-09T12:00:00+00:00", 2000, 2),
    ])
    assert growth_report(conn, "7d")["sampled"] == 1
    assert growth_report(conn, "all")["sampled"] == 2


@requires_db
def test_an_unknown_range_falls_back_to_all(conn):
    seed_samples(conn, [("2026-12-09T12:00:00+00:00", 2000, 2)])
    assert growth_report(conn, "nonsense")["range"] == "all"


@requires_db
def test_an_empty_range_is_empty_not_an_error(conn):
    seed_samples(conn, [("2026-01-01T00:00:00+00:00", 1000, 1)])
    report = growth_report(conn, "24h")
    assert report["samples"] == []
    assert chart.render(report["samples"]).count("No samples yet") == 1


# --- the page -------------------------------------------------------------

@pytest.fixture()
def client(conn):
    from overpass_nextgen.db import set_state
    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    conn.commit()
    with shim_client() as c:
        yield c


def test_the_database_page_carries_the_graph(client, conn):
    seed_samples(conn, [
        ("2026-12-04T13:12:41+00:00", 1_192 * 1024 * 1024, 5_426_462),
        ("2026-12-09T12:00:00+00:00", 2_271 * 1024 * 1024, 6_671_931),
    ])
    body = client.get("/database").text
    assert "<svg id=growth" in body
    assert "2026-12-04 13:12" in body
    for label in ("All", "30 days", "7 days", "24 hours"):
        assert label in body


def test_the_page_offers_ranges_as_links_not_a_form(client):
    """Every other control on these pages is a link, and works without script."""
    body = client.get("/database").text
    for key in ("all", "30d", "7d", "24h"):
        assert f'href="/database?range={key}"' in body


def test_an_unknown_range_does_not_500(client):
    assert client.get("/database?range=../../etc").status_code == 200


def test_a_page_view_records_a_sample(client, conn):
    client.get("/database")
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM database_sample WHERE source='page'")
        assert cur.fetchone()[0] == 1


def test_growth_json_is_available(client, conn):
    seed_samples(conn, [("2026-12-09T12:00:00+00:00", 2_271 * 1024 * 1024, 6_671_931)])
    payload = client.get("/api/growth.json").json()
    assert payload["range"] == "all"
    assert len(payload["samples"]) == 1
    assert {r["key"] for r in payload["ranges"]} == {"all", "30d", "7d", "24h"}


# --- the two bugs a browser found and the tests above did not -------------

def test_svg_attributes_are_quoted():
    """`class=area/>` parses as class="area/" -- the slash is part of the value.

    Unquoted attribute values are legal HTML and end at whitespace, not at the
    self-closing mark. Every class in the chart therefore carried a trailing
    slash, matched no rule in the stylesheet, and the whole SVG rendered as a
    black block: default fill, no grid, no axis. Nothing in a test that only
    looks for <polyline> would notice.
    """
    html = chart.render([point("2026-12-04T13:12:41+00:00"),
                         point("2026-12-09T12:00:00+00:00")])
    # The defect is a slash absorbed into an unquoted value, so that is what is
    # checked. `<figure class=chart>` is legal and harmless: its value ends at
    # the `>`.
    assert not re.search(r'class=[^"\s>]*/', html), "slash absorbed into an unquoted class"
    for value in re.findall(r'class="([^"]*)"', html):
        assert not value.endswith("/"), f"slash absorbed into class: {value!r}"


def test_every_svg_class_has_a_rule_that_matches_it():
    """A class with no matching rule is invisible in the rendering and in review."""
    html = chart.render([point("2026-12-04T13:12:41+00:00"),
                         point("2026-12-09T12:00:00+00:00")])
    used = set()
    for value in re.findall(r'class="([^"]*)"', html):
        used.update(value.split())
    assert used, "the chart carries no classes at all"
    for name in used:
        assert f".chart .{name}" in STYLE or f".{name}" in STYLE, (
            f"class {name!r} is used in the SVG but no rule targets it")


def test_the_zoom_script_only_touches_elements_the_svg_contains():
    """The script addressed a group that the renderer had stopped emitting.

    That threw on the first drag, so zoom did nothing and the console carried
    the only evidence.
    """
    html = chart.render([point("2026-12-04T13:12:41+00:00"),
                         point("2026-12-09T12:00:00+00:00")])
    # Everything the script can see is the document minus the script itself.
    document = html.replace(chart._SCRIPT, "")
    ids = set(re.findall(r'id="?([a-z-]+)"?[ >]', document))
    assert ids, "nothing carries an id"
    for referenced in re.findall(r"getElementById\('([^']+)'\)", chart._SCRIPT):
        assert referenced in ids, (
            f"script uses #{referenced}, which the document does not contain: {sorted(ids)}")
