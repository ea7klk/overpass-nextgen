"""Operator pages: what is waiting to be fetched, and what is stored.

Same constraints as the usage page: no JavaScript, no external assets, and the
numbers stated in words as well as tabulated. These exist because "is anything
stuck?" and "how much is this costing me?" are questions you should be able to
answer by looking, not by opening psql.
"""

from __future__ import annotations

import html

from .dashboard import STYLE, fmt_bytes

NAV = (("Usage", "/dashboard"), ("Queue", "/queue"), ("Database", "/database"))


def _shell(title: str, subtitle: str, body: list[str]) -> str:
    esc = html.escape
    links = " &middot; ".join(
        f'<a href="{href}">{esc(label)}</a>' for label, href in NAV
    )
    return "".join([
        "<!doctype html><html lang=en><head><meta charset=utf-8>",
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
            "one lookup against the OSM API, spaced at least ten seconds apart, "
            "so a long queue drains slowly by design.</p>"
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
            "means the upstream API is refusing us, not that the data is "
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
