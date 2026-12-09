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


def test_every_header_cell_is_aligned_against_its_column():
    """Structural check over rendered markup: no `th class=n` beside `td` cells.

    Catches the reverse mistake too -- a header marked numeric above cells that
    are not, which would misalign the column the other way round.
    """
    rendered = pages.render_updates({
        "periods": [{"label": "Last 24 hours", "updates": 1,
                     "with_new_entities": 0, "new_entities": 0}],
        "entries": [{"sequence": 1, "observed_at": "2026-01-01T00:00:00+00:00",
                     "new_entities": 1, "updated_entities": 0,
                     "updated_dependencies": 0, "dependencies_identified": 2,
                     "dependencies_present": 1, "dependencies_fetched": 1}],
        "page": 1, "pages": 1, "per_page": 25, "total": 1,
    })
    for table in re.findall(r"<table>.*?</table>", rendered, re.S):
        rows = re.findall(r"<tr>(.*?)</tr>", table, re.S)
        if len(rows) < 2:
            continue
        header = re.findall(r"<th([^>]*)>", rows[0])
        body = [re.findall(r"<td([^>]*)>", r) for r in rows[1:]]
        for index, attrs in enumerate(header):
            numeric_header = "class=n" in attrs
            cells = [r[index] for r in body if index < len(r)]
            if not cells:
                continue
            numeric_cells = all("class=n" in c for c in cells)
            assert numeric_header == numeric_cells, (
                f"column {index}: header numeric={numeric_header} but cells "
                f"numeric={numeric_cells} in table {rows[0][:80]!r}")


@pytest.fixture()
def client(conn):
    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    conn.commit()
    with shim_client() as c:
        yield c


@pytest.mark.parametrize("path", ["/dashboard", "/updates", "/queue", "/database"])
def test_every_page_ships_the_alignment_rules(client, path):
    """One stylesheet serves all four pages; a page missing it would be unstyled."""
    body = client.get(path).text
    assert "th.n,td.n{text-align:right" in body.replace(" ", "").replace(";", ";"), path
