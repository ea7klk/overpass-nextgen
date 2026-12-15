"""Table alignment across every operator page.

The bug this guards against is small and was present on three pages at once:
numeric cells were right-aligned (`td.n`) but numeric *headers* had no rule of
their own, so they fell back to the `th,td` left alignment. Every column of
numbers had its title stranded at the far left of the column it labelled.

Asserting "the stylesheet contains th.n" would pass on a stylesheet that had
stopped being used, so these tests read the CSS a page actually ships and check
that both a header and its cells resolve to the same alignment.
"""
import re

import pytest

from tests.conftest import requires_db, shim_client
from overpass_nextgen.db import set_state
from overpass_nextgen.shim import pages
from overpass_nextgen.shim.dashboard import STYLE

pytestmark = requires_db


def rules(css: str) -> list[tuple[set[str], dict[str, str]]]:
    """Parse `selector,selector{prop:value;...}` into (selectors, declarations).

    Enough CSS for this stylesheet: flat rules, no at-rules, no media queries.
    Written rather than imported so a test failure names the rule that changed.
    """
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)   # comments are not selectors
    out = []
    for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
        selectors = {s.strip() for s in match.group(1).split(",") if s.strip()}
        declarations = {}
        for decl in match.group(2).split(";"):
            if ":" in decl:
                prop, _, value = decl.partition(":")
                declarations[prop.strip()] = value.strip()
        out.append((selectors, declarations))
    return out


def alignment(css: str, selector: str, prop: str = "text-align") -> str | None:
    """The value a browser would apply, honouring order among equal specificity."""
    value = None
    for selectors, declarations in rules(css):
        if selector in selectors and prop in declarations:
            value = declarations[prop]
    return value


def test_numeric_headers_align_with_numeric_cells():
    assert alignment(STYLE, "td.n") == "right", "numeric cells are not right-aligned"
    assert alignment(STYLE, "th.n") == "right", (
        "th.n has no alignment of its own, so numeric column titles fall back to "
        "the left-aligned `th,td` rule while their values are right-aligned"
    )
    assert alignment(STYLE, "th") == "left", (
        "the general th rule changed; re-check that th.n still wins")


def test_numeric_headers_use_tabular_figures():
    """Digits in a column line up, and so should the header sitting over them."""
    for selector in ("th.n", "td.n"):
        assert alignment(STYLE, selector, "font-variant-numeric") == "tabular-nums", selector


QUEUE = {
    "total": 2, "due_now": 1, "retrying": 1, "held_total": 0,
    "entries": [{"key": "relation:60", "version": 4, "first_seen": 7401100,
                 "attempts": 0, "next_try_at": "2026-01-01T00:00:00+00:00",
                 "last_error": None}],
    "held": [],
}

DATABASE = {
    "size_bytes": 1024, "size_pretty": "1.0 kB",
    "entities": {"node": 1, "way": 2, "relation": 3, "total": 6},
    "dependencies": {"node": 4, "way": 5, "relation": 6, "total": 15},
    "objects_total": 21,
    "tables": [{"name": "osm_way", "size_bytes": 512, "size_pretty": "0.5 kB"}],
    "sequence": 7401202, "timestamp": "2026-12-04T22:14:33+00:00",
}

UPDATES = {
    "periods": [{"label": "Last 24 hours", "updates": 1,
                 "with_new_entities": 0, "new_entities": 0}],
    "entries": [{"sequence": 1, "observed_at": "2026-01-01T00:00:00+00:00",
                 "new_entities": 1, "updated_entities": 0,
                 "updated_dependencies": 0, "dependencies_identified": 2,
                 "dependencies_present": 1, "dependencies_fetched": 1}],
    "page": 1, "pages": 1, "per_page": 25, "total": 1,
}


@pytest.mark.parametrize("name,rendered", [
    ("queue", lambda: pages.render_queue(QUEUE)),
    ("database", lambda: pages.render_database(DATABASE)),
    ("updates", lambda: pages.render_updates(UPDATES)),
])
def test_every_header_cell_is_aligned_against_its_column(name, rendered):
    """Structural check over rendered markup, for each page with numeric columns.

    Catches the reverse mistake too -- a header marked numeric above cells that
    are not, which would misalign the column the other way round.
    """
    def is_numeric(attrs: str) -> bool:
        """`class=n` exactly, not the `class=n` inside `class=note`."""
        return re.search(r'class=["\']?n["\']?(\s|$)', attrs) is not None

    html = rendered()
    checked = 0
    for table in re.findall(r"<table>.*?</table>", html, re.S):
        rows = re.findall(r"<tr>(.*?)</tr>", table, re.S)
        if len(rows) < 2:
            continue
        header = re.findall(r"<th([^>]*)>", rows[0])
        body = [re.findall(r"<td([^>]*)>", r) for r in rows[1:]]
        for index, attrs in enumerate(header):
            numeric_header = is_numeric(attrs)
            cells = [r[index] for r in body if index < len(r)]
            if not cells:
                continue
            checked += 1
            numeric_cells = all(is_numeric(c) for c in cells)
            assert numeric_header == numeric_cells, (
                f"{name}: column {index} header numeric={numeric_header} but "
                f"cells numeric={numeric_cells} in {rows[0][:80]!r}")
    assert checked, f"{name}: no table columns were checked -- the fixture is empty"


@pytest.fixture()
def client(conn):
    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    conn.commit()
    with shim_client() as c:
        yield c


@pytest.mark.parametrize("path", ["/dashboard", "/usage-old", "/updates", "/queue", "/database"])
def test_every_page_ships_the_alignment_rules(client, path):
    """One stylesheet serves all four pages; a page missing it would be unstyled."""
    body = client.get(path).text
    assert "th.n,td.n{text-align:right" in body.replace(" ", "").replace(";", ";"), path


def test_dashboard_subtitle_has_no_stray_character():
    """A stray `"` in a string literal rendered as a line of its own under the
    subtitle. Cosmetic, but it sat immediately below the rule the page uses to
    separate the heading from its table."""
    from overpass_nextgen.shim import dashboard as dash

    html = dash.render_overpass(
        {"total": {"requests": 0, "bytes": 0}, "last_24h": {}, "last_7d": {},
         "last_30d": {}, "first_request": None, "by_endpoint": {},
         "floor_seconds": 10.0, "gaps": {}},
        [], [])
    assert '</p>"' not in html
