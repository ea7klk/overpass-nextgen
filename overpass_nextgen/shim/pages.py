"""Operator pages: what is waiting to be fetched, and what is stored.

Same constraints as the usage page: no JavaScript, no external assets, and the
numbers stated in words as well as tabulated. These exist because "is anything
stuck?" and "how much is this costing me?" are questions you should be able to
answer by looking, not by opening psql.
"""

from __future__ import annotations

import html

from .dashboard import STYLE, fmt_bytes
from . import chart

NAV = (("Usage", "/dashboard"), ("Usage (old)", "/usage-old"),
       ("Updates", "/updates"), ("Queue", "/queue"),
       ("Database", "/database"))


def _shell(title: str, subtitle: str, body: list[str]) -> str:
    esc = html.escape
    links = " &middot; ".join(
        f'<a href="{href}">{esc(label)}</a>' for label, href in NAV
    )
    return "".join([
        "<!doctype html><html lang=en><head><meta charset=utf-8>",
        '<link rel="icon" href="/favicon.ico" sizes="any">',
        f"<title>{esc(title)}</title>",
        f"<style>{STYLE}</style></head><body>",
        f"<h1>{esc(title)}</h1>",
        f'<p class=sub>{subtitle}</p>',
        *body,
        f"<footer>{links}</footer>",
        "</body></html>",
    ])


def _stat(value: str, label: str) -> str:
    return f'<td><span class=big>{value}</span><br><span class=note>{label}</span>'


def render_queue(report: dict) -> str:
    esc = html.escape
    body: list[str] = []

    body.append("<h2>Outstanding</h2><table><tr>")
    body.append(_stat(str(report["total"]), "in the queue"))
    body.append(_stat(str(report["due_now"]), "due now"))
    body.append(_stat(str(report["retrying"]), "retrying"))
    body.append(_stat(str(report["held_total"]), "held"))
    body.append("</tr></table>")

    if report["total"] == 0 and report["held_total"] == 0:
        body.append('<p class=empty>The queue is empty. Every retained entity '
                    'currently in the database has had its dependencies resolved, '
                    'or none has needed resolving yet.</p>')
    else:
        body.append(
            "<p class=note>A queued object is one that something needs but the "
            "database does not hold, or does not hold completely. Each entry is "
            "one lookup against the public Overpass instance, one object per "
            "request. Successful requests are spaced randomly 60&ndash;240 "
            "seconds apart; a failed request retries after 15 s, doubling each "
            "time with &plusmn;10 s jitter (as early as 5 s). Only one request "
            "is ever in flight.</p>"
        )

    if report["entries"]:
        body.append("<h2>Queue</h2><table><tr><th>Object<th class=n>Version"
                    "<th class=n>Attempts<th>Next attempt<th class=n>Since"
                    "<th>Last error</tr>")
        for row in report["entries"]:
            error = esc(str(row["last_error"] or ""))
            body.append(
                f'<tr><td><code>{esc(row["key"])}</code>'
                f'<td class=n>{row["version"]}'
                f'<td class=n>{row["attempts"]}'
                f'<td>{esc(str(row["next_try_at"] or ""))}'
                f'<td class=n>{row["first_seen"]}'
                f'<td class=note>{error}</tr>'
            )
        body.append("</table>")

    if report["held"]:
        body.append("<h2>Held</h2>")
        body.append(
            "<p class=note>Entities whose lookup kept failing. They are retried "
            "with the queue but are listed separately because a growing held set "
            "means the upstream Overpass instance is refusing us, not that the data is "
            "missing.</p>"
        )
        body.append("<table><tr><th>Object<th class=n>Attempts<th class=n>Since"
                    "<th>Last error</tr>")
        for row in report["held"]:
            body.append(
                f'<tr><td><code>{esc(row["key"])}</code>'
                f'<td class=n>{row["attempts"]}'
                f'<td class=n>{row["since"]}'
                f'<td class=note>{esc(str(row["last_error"] or ""))}</tr>'
            )
        body.append("</table>")

    return _shell(
        "Enrichment queue",
        "Objects this service knows it still has to look up, because a retained "
        "entity refers to them and they were not in the database when it arrived.",
        body,
    )


def render_database(report: dict) -> str:
    esc = html.escape
    entities, dependencies = report["entities"], report["dependencies"]
    share = ""
    if report["objects_total"]:
        pct = 100 * dependencies["total"] / report["objects_total"]
        share = (f" Dependencies are {pct:.1f}% of the "
                 f"{report['objects_total']:,} objects stored.")

    body: list[str] = [
        "<h2>Size</h2>",
        f'<p><span class=big>{esc(report["size_pretty"])}</span> on disk.'
        f'{esc(share)}</p>',
    ]

    body.append(
        "<p class=note>An <strong>entity</strong> is a row carrying the filter "
        "tag &mdash; the thing the dataset exists to answer questions about. A "
        "<strong>dependency</strong> is a row present only because some entity "
        "refers to it: the nodes of a way, the members of a relation. Without "
        "them an entity cannot be drawn or answered, so they are counted "
        "separately rather than treated as noise.</p>"
    )

    body.append("<h2>Entities and dependencies</h2><table><tr><th>Kind"
                "<th class=n>Entities<th class=n>Dependencies</tr>")
    for kind in ("node", "way", "relation"):
        body.append(f'<tr><td>{esc(kind)}'
                    f'<td class=n>{entities[kind]:,}'
                    f'<td class=n>{dependencies[kind]:,}</tr>')
    body.append(f'<tr><td><strong>Total</strong>'
                f'<td class=n><strong>{entities["total"]:,}</strong>'
                f'<td class=n><strong>{dependencies["total"]:,}</strong></tr>')
    body.append("</table>")

    if report["tables"]:
        body.append("<h2>Where the space goes</h2><table><tr><th>Table"
                    "<th class=n>Size</tr>")
        for row in report["tables"]:
            body.append(f'<tr><td>{esc(row["name"])}'
                        f'<td class=n>{esc(row["size_pretty"])}</tr>')
        body.append("</table>")
        body.append("<p class=note>Table sizes include indexes and TOAST, so "
                    "they sum to more than the database total.</p>")

    maintenance = report.get("maintenance")
    body.append("<h2>Nightly compaction</h2>")
    if maintenance:
        when = _when(maintenance["ran_at"])
        if maintenance["ok"]:
            before = fmt_bytes(maintenance["size_before"] or 0)
            after = fmt_bytes(maintenance["size_after"] or 0)
            seconds = maintenance["duration_ms"] / 1000
            body.append(
                f'<p>Last <code>VACUUM (FULL, ANALYZE)</code>: '
                f'<strong>{esc(when)}</strong> &mdash; {esc(before)} &rarr; '
                f'{esc(after)} in {seconds:.0f} s. It runs nightly and reclaims '
                f'space left by deleted and updated objects.</p>'
            )
        else:
            body.append(
                f'<p class=warn>Last compaction at <strong>{esc(when)}</strong> '
                f'failed: {esc(maintenance.get("error") or "unknown error")}.</p>'
            )
    else:
        body.append(
            '<p class=note>No compaction has run yet. The nightly CronJob runs '
            '<code>VACUUM (FULL, ANALYZE)</code> and will report its result here.</p>'
        )

    growth = report.get("growth")
    if growth is not None:
        body.append("<h2>Growth</h2>")
        links = []
        for entry in growth["ranges"]:
            current = entry["key"] == growth["range"]
            links.append(
                f'<a href="/database?range={esc(entry["key"])}"'
                f'{" class=on" if current else ""}>{esc(entry["label"])}</a>')
        body.append('<p class=ranges>Range: ' + " &middot; ".join(links) + "</p>")
        body.append(chart.render(growth["samples"]))
        if growth["samples"]:
            first_size = growth["samples"][0]["size_bytes"]
            last_size = growth["samples"][-1]["size_bytes"]
            grew = last_size - first_size
            body.append(
                f'<p class=note>Over the whole period, from '
                f'<strong>{fmt_bytes(first_size)}</strong> on '
                f'{esc(growth["samples"][0]["sampled_at"][:16].replace("T", " "))} '
                f'to <strong>{fmt_bytes(last_size)}</strong> now '
                f'({grew:+,} bytes). This sentence describes the full series, not '
                f'the zoomed window. The first point is the measured bootstrap '
                f'load; the rest are recorded by the worker every few minutes '
                f'and by this page whenever it is viewed. Between two samples '
                f'the line is a straight join, not a measurement &mdash; before '
                f'the worker began sampling there are no points, so an early '
                f'slope is an average rather than a shape.</p>'
            )
        body.append(
            "<p class=note>The vertical axis rescales when you zoom, so the shape "
            "of a quiet week is visible without flattening the growth that "
            "surrounds it. Sizes come from <code>pg_database_size</code>, which "
            "includes indexes and TOAST.</p>"
        )

    if report["sequence"] is not None:
        body.append(
            f'<p class=note>As of replication sequence '
            f'<strong>{report["sequence"]:,}</strong>'
            + (f' ({esc(report["timestamp"])})' if report["timestamp"] else "")
            + ". The counts describe a moving target: minutely updates add and "
              "remove both entities and dependencies.</p>"
        )

    return _shell(
        "Database",
        "What the filtered OSM dataset occupies and what that space is spent on.",
        body,
    )


def _when(value: str | None) -> str:
    """ISO timestamp to something readable, keeping the zone visible.

    The column is timestamptz and the service runs in UTC, so the offset is
    rendered rather than dropped: two people reading this page in different
    timezones should not have to guess whose midnight a row belongs to.
    """
    if not value:
        return ""
    text = value.replace("T", " ")
    if text.endswith("+00:00"):
        return text[:19] + " UTC"
    return text[:19]


def render_updates(report: dict) -> str:
    esc = html.escape
    body: list[str] = []

    body.append("<h2>Updates received</h2>")
    body.append(
        "<p class=note>Every minutely replication diff the worker applied. "
        "<strong>With new radio entities</strong> counts the updates that "
        "introduced at least one object carrying the filter tag; the last column "
        "is how many such entities those updates added between them.</p>"
    )
    body.append("<table><tr><th>Period<th class=n>Updates"
                "<th class=n>With new radio entities"
                "<th class=n>New radio entities</tr>")
    for row in report["periods"]:
        body.append(
            f'<tr><td>{esc(row["label"])}'
            f'<td class=n>{row["updates"]:,}'
            f'<td class=n>{row["with_new_entities"]:,}'
            f'<td class=n>{row["new_entities"]:,}</tr>'
        )
    body.append("</table>")
    body.append(
        "<p class=note>Weeks start on Monday, and boundaries are computed in UTC. "
        "A period counts updates by the timestamp OSM published them, not by when "
        "this worker applied them, so catching up after an outage reports the "
        "past as the past.</p>"
    )

    body.append("<h2>Updates that changed stored data</h2>")
    body.append(
        "<p class=note>Listed: updates that added a radio-tagged entity, "
        "<em>or</em> that changed an entity or dependency already in the "
        "database. Both are applied &mdash; an edit to a row we already hold is "
        "written exactly like a new one &mdash; so both belong here. A diff "
        "touching only objects outside the dataset is counted above and not "
        "listed.</p>"
    )
    body.append(
        "<p class=note><strong>Dependencies identified</strong> are the distinct "
        "references of the entities in this update, excluding references that "
        "are themselves entities here &mdash; a tagged sibling is not a "
        "dependency. <strong>Already held</strong> were in the database at that "
        "moment. <strong>Fetched</strong> counts those retrieved from the "
        "public Overpass instance: the ones resolved during the update itself, "
        "plus the ones queued and credited as the resolver reaches them, so the "
        "number lags the update and can still be growing.</p>"
    )

    if not report["entries"]:
        if report["total"]:
            body.append(
                f'<p class=empty>Page {report["page"]} is past the end: '
                f'{report["total"]:,} updates match, across '
                f'{report["pages"]:,} page(s).</p>'
            )
        else:
            body.append(
                '<p class=empty>No update has yet added a radio-tagged entity or '
                "changed a stored object. The table above still counts every "
                "update received.</p>"
            )
    else:
        body.append("<table><tr><th class=n>Sequence<th>Date and time"
                    "<th class=n>New entities<th class=n>Dependencies identified"
                    "<th class=n>Already held<th class=n>Fetched</tr>")
        for row in report["entries"]:
            body.append(
                f'<tr><td class=n>{row["sequence"]:,}'
                f'<td class=w>{esc(_when(row["observed_at"]))}'
                f'<td class=n>{row["new_entities"]:,}'
                f'<td class=n>{row["dependencies_identified"]:,}'
                f'<td class=n>{row["dependencies_present"]:,}'
                f'<td class=n>{row["dependencies_fetched"]:,}</tr>'
            )
        body.append("</table>")

    page, pages = report["page"], report["pages"]
    if pages > 1:
        def link(target: int, label: str) -> str:
            # Labels are literals, not entities: escaping the text and then
            # writing `&laquo;` through it would print the entity instead of the
            # character.
            return f'<a href="/updates?page={target}">{esc(label)}</a>'

        parts = [f'Page {page:,} of {pages:,}']
        if page > 1:
            parts.append(link(1, "\u00ab newest"))
            parts.append(link(page - 1, "\u2039 newer"))
        if page < pages:
            parts.append(link(page + 1, "older \u203a"))
            parts.append(link(pages, "oldest \u00bb"))
        body.append(f'<p class=note>{" &middot; ".join(parts)}</p>')
    elif report["total"]:
        body.append(f'<p class=note>{report["total"]:,} matching update(s), '
                    f'all on this page.</p>')

    return _shell(
        "Updates",
        "What the minutely feed delivered, and which of it touched the dataset.",
        body,
    )
