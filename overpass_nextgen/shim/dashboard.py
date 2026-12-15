"""Usage pages.

``render_overpass`` is the current page: every outbound request to the public
Overpass instance, one object per request, with the retry and successful-request
spacing rules. ``render_old`` is the historical OSM API page, kept because the
request log is the record the OWG conversation was about. Both are plain HTML:
no JavaScript, no external assets, numbers stated in words as well as drawn.
"""

from __future__ import annotations

import html

STYLE = """
body{font:15px/1.5 system-ui,sans-serif;max-width:52rem;margin:2rem auto;padding:0 1rem;color:#123}
h1{font-size:1.4rem;margin-bottom:.2rem}
h2{font-size:1.05rem;margin-top:2rem;border-bottom:1px solid #dde;padding-bottom:.2rem}
.sub{color:#567;margin-top:0}
table{border-collapse:collapse;width:100%;margin-top:.5rem}
th,td{text-align:left;padding:.3rem .5rem;border-bottom:1px solid #eef}
th{font-weight:600;color:#345}
/* Numeric columns align right in the body *and* in the header. Only td.n had a
   rule, so a `th.n` fell back to the `th,td` left alignment and every numeric
   column's title sat over the far edge of its values. `tabular-nums` belongs on
   both for the same reason: a header is a word, a column is a set of digits. */
th.n,td.n{text-align:right;font-variant-numeric:tabular-nums}
th,td{vertical-align:bottom}
td.w{white-space:nowrap}
.big{font-size:2rem;font-weight:600}
.good{color:#1a7f37}.warn{color:#9a6700}.note{color:#57606a;font-size:0.9em}
.bar{background:#4a7;height:.7rem;display:block;min-width:2px}
.empty{padding:1rem;background:#f6f8fa;border-radius:4px}
footer{margin-top:3rem;color:#789;font-size:.85rem}
a{color:#0645ad}
.chart{margin:1rem 0}
.chart svg{width:100%;height:auto;display:block;touch-action:none;cursor:crosshair}
.chart .g{stroke:#e8edf2;stroke-width:1}
.chart .line{fill:none;stroke:#2a6f97;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.chart .area{fill:#2a6f97;opacity:.12;stroke:none}
.chart .ax,.chart .ay{font-size:11px;fill:#57606a;font-variant-numeric:tabular-nums}
.chart .ay{text-anchor:end}
.chart .dot{fill:#2a6f97}
.chartbar{display:flex;gap:1rem;align-items:center;justify-content:space-between;margin-top:.25rem}
.chartbar button{font:inherit;padding:.1rem .5rem;cursor:pointer}
.ranges a{padding:0 .35rem}
.ranges a.on{font-weight:600;text-decoration:none;color:#123}
"""

_NAV = ("<a href=/dashboard>Usage</a> &middot; "
        "<a href=/usage-old>Usage (old)</a> &middot; "
        "<a href=/updates>Updates</a> &middot; "
        "<a href=/queue>Queue</a> &middot; "
        "<a href=/database>Database</a>")


def fmt_bytes(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


def _window_table(summary: dict, e: list[str], with_retries: bool) -> None:
    if with_retries:
        e.append("<table><tr><th>Window<th class=n>Requests<th class=n>OK"
                 "<th class=n>Retries<th class=n>Bytes<th class=n>Mean latency</tr>")
    else:
        e.append("<table><tr><th>Window<th class=n>Requests<th class=n>Bytes"
                 "<th class=n>Mean latency</tr>")
    for label, key in (("Last 24 hours", "last_24h"), ("Last 7 days", "last_7d"),
                       ("Last 30 days", "last_30d"), ("All time", "total")):
        w = summary[key]
        latency = f'{w["mean_duration_ms"]} ms' if w.get("mean_duration_ms") else "-"
        if with_retries:
            e.append(f'<tr><td>{label}<td class=n>{w["requests"]}'
                     f'<td class=n>{w["ok"]}<td class=n>{w["retries"]}'
                     f'<td class=n>{fmt_bytes(w["bytes"])}'
                     f'<td class=n>{latency}</tr>')
        else:
            e.append(f'<tr><td>{label}<td class=n>{w["requests"]}'
                     f'<td class=n>{fmt_bytes(w["bytes"])}'
                     f'<td class=n>{latency}</tr>')
    e.append("</table>")


def _gap_lines(summary: dict, e: list[str], esc, label_success: str,
               unit: str) -> None:
    floor = summary.get("floor_seconds", 60.0)
    gaps = summary.get("gaps") or {}

    def line(label, stats, verdict_too):
        if not stats or stats.get("min_gap") is None:
            e.append(f"<p>{label}: fewer than two requests, no gap to measure.</p>")
            return
        gap = stats["min_gap"]
        ok = gap >= floor - 0.5
        text = f"<p>{label}: <strong class={'good' if ok else 'warn'}>{gap:.1f}s</strong>"
        if verdict_too:
            text += (" &mdash; in line with the "
                     f"{floor:.0f}-second {unit}" if ok
                     else f" &mdash; BELOW the {floor:.0f}-second {unit}")
        if stats.get("violations"):
            text += (f" ({stats['violations']} below the {floor:.0f}-second {unit}, "
                     f"most recently {esc(stats.get('last_violation') or 'unknown')})")
        e.append(text + ".</p>")

    since = gaps.get("since_last_breach")
    if since:
        line(f"Since the last gap below the minimum "
             f"({esc(since.get('after') or 'unknown')})", since, True)
    else:
        line(f"Smallest gap between consecutive {label_success}, last hour",
             gaps.get("last_hour"), True)
    line("Last 24 hours", gaps.get("last_24h"), False)
    if (gaps.get("all_time") or {}).get("violations"):
        line("All time", gaps.get("all_time"), False)


def render_overpass(summary: dict, daily: list[dict], recent: list[dict]) -> str:
    esc = html.escape
    total = summary["total"]["requests"]
    endpoints = ", ".join(sorted(summary.get("by_endpoint") or {})) or "the configured instance"
    e = ["<!doctype html><html lang=en><head><meta charset=utf-8>",
         '<link rel="icon" href="/favicon.ico" sizes="any">',
         "<title>Overpass API usage</title>", f"<style>{STYLE}</style></head><body>",
         "<h1>Overpass API usage</h1>",
         '<p class=sub>Every outbound request from this service to '
         f'<code>{esc(endpoints)}</code>, recorded as it is made. One queued object '
         'per request; successful requests are spaced randomly 1&ndash;4 minutes '
         'apart, and failed ones retry after 15 s, doubling, with &plusmn;10 s '
         'jitter. At most one request is in flight.</p>']

    if total == 0:
        e.append('<p class=empty>No requests recorded yet. The worker is either '
                 'idling or has needed no enrichment since it started. The table '
                 'fills as soon as the first lookup happens.</p>')
    else:
        e.append("<h2>Total</h2>")
        e.append(f'<p><span class=big>{total}</span> requests '
                 f'({summary.get("retries", 0)} retries), '
                 f'{fmt_bytes(summary["total"]["bytes"])} received, since '
                 f'{esc(summary["first_request"] or "start")}.</p>')
        _window_table(summary, e, with_retries=True)

        if summary.get("by_outcome"):
            e.append("<h2>Outcomes</h2><table><tr><th>Outcome"
                     "<th class=n>Requests<th class=n>Bytes</tr>")
            for name, row in sorted(summary["by_outcome"].items(),
                                    key=lambda kv: -kv[1]["requests"]):
                e.append(f'<tr><td>{esc(name)}<td class=n>{row["requests"]}'
                         f'<td class=n>{fmt_bytes(row["bytes"])}</tr>')
            e.append("</table>")

        e.append("<h2>Spacing between successful requests</h2>")
        _gap_lines(summary, e, esc, "successful requests", "minimum gap")

    if daily:
        e.append("<h2>Requests per day</h2><table><tr><th>Day<th class=n>Requests"
                 "<th class=n>Failed<th class=n>Bytes<th></tr>")
        busiest = max(d["requests"] for d in daily) or 1
        for row in daily:
            width = int(100 * row["requests"] / busiest)
            e.append(f'<tr><td>{esc(row["day"])}<td class=n>{row["requests"]}'
                     f'<td class=n>{row.get("failures", 0)}'
                     f'<td class=n>{fmt_bytes(row["bytes"])}'
                     f'<td><span class=bar style="width:{width}%"></span></tr>')
        e.append("</table>")

    if recent and total:
        e.append("<h2>By endpoint</h2><table><tr><th>Endpoint<th class=n>Requests"
                 "<th class=n>Bytes</tr>")
        for name, row in sorted(summary["by_endpoint"].items(),
                                key=lambda kv: -kv[1]["requests"]):
            e.append(f'<tr><td>{esc(name)}<td class=n>{row["requests"]}'
                     f'<td class=n>{fmt_bytes(row["bytes"])}</tr>')
        e.append("</table>")

        e.append("<h2>Most recent</h2><table><tr><th>Time<th>Target"
                 "<th class=n>Attempt<th class=n>Status<th>Outcome"
                 "<th class=n>Bytes<th class=n>Duration</tr>")
        for row in recent[:50]:
            e.append(f'<tr><td class=w>{esc(str(row["timestamp"]))}'
                     f'<td>{esc(str(row.get("target") or ""))}'
                     f'<td class=n>{row.get("attempt", 1)}'
                     f'<td class=n>{row["status"]}'
                     f'<td>{esc(str(row["outcome"]))}'
                     f'<td class=n>{row["bytes"]}'
                     f'<td class=n>{row["duration_ms"]} ms</tr>')
        e.append("</table>")

    e.append("<footer>" + _NAV + " &middot; Raw data: "
             "<a href=/api/usage.json>/api/usage.json</a> &middot; "
             "<a href=/api/usage.csv>/api/usage.csv</a> (CSV export for pasting "
             "into correspondence).</footer>")
    e.append("</body></html>")
    return "".join(e)


def render_old(summary: dict, daily: list[dict], recent: list[dict]) -> str:
    """The historical OSM API usage page (no new requests are made to it)."""
    esc = html.escape
    total = summary["total"]["requests"]
    e = ["<!doctype html><html lang=en><head><meta charset=utf-8>",
         '<link rel="icon" href="/favicon.ico" sizes="any">',
         "<title>OSM API usage (old)</title>", f"<style>{STYLE}</style></head><body>",
         "<h1>OSM API usage (old)</h1>",
         '<p class=sub>Historical outbound requests from this service to '
         '<code>api.openstreetmap.org</code>, made before the resolver moved to a '
         'public Overpass instance on 2026-12-15. The table is kept as the record '
         'of the requests; no new request is sent here.</p>']

    if total == 0:
        e.append('<p class=empty>No requests recorded. This page is the history '
                 'of the former OSM API resolver; it stays empty if that resolver '
                 'never ran.</p>')
    else:
        e.append("<h2>Total</h2>")
        e.append(f'<p><span class=big>{total}</span> requests, '
                 f'{fmt_bytes(summary["total"]["bytes"])} received, since '
                 f'{esc(summary["first_request"] or "start")}.</p>')
        _window_table(summary, e, with_retries=False)

        if summary.get("by_outcome"):
            e.append("<h2>Outcomes</h2><table><tr><th>Outcome"
                     "<th class=n>Requests<th class=n>Bytes</tr>")
            for name, row in sorted(summary["by_outcome"].items(),
                                    key=lambda kv: -kv[1]["requests"]):
                e.append(f'<tr><td>{esc(name)}<td class=n>{row["requests"]}'
                         f'<td class=n>{fmt_bytes(row["bytes"])}</tr>')
            e.append("</table>")

        e.append("<h2>Spacing between requests</h2>")
        _gap_lines(summary, e, esc, "requests", "floor")

    if daily:
        e.append("<h2>Requests per day</h2><table><tr><th>Day<th class=n>Requests"
                 "<th class=n>Bytes<th></tr>")
        busiest = max(d["requests"] for d in daily) or 1
        for row in daily:
            width = int(100 * row["requests"] / busiest)
            e.append(f'<tr><td>{esc(row["day"])}<td class=n>{row["requests"]}'
                     f'<td class=n>{fmt_bytes(row["bytes"])}'
                     f'<td><span class=bar style="width:{width}%"></span></tr>')
        e.append("</table>")

    if recent and total:
        e.append("<h2>By endpoint</h2><table><tr><th>Endpoint<th class=n>Requests"
                 "<th class=n>Bytes</tr>")
        for name, row in sorted(summary["by_endpoint"].items(),
                                key=lambda kv: -kv[1]["requests"]):
            e.append(f'<tr><td>{esc(name)}<td class=n>{row["requests"]}'
                     f'<td class=n>{fmt_bytes(row["bytes"])}</tr>')
        e.append("</table>")

        e.append("<h2>Most recent</h2><table><tr><th>Time<th>Endpoint"
                 "<th class=n>Status<th class=n>Bytes<th class=n>Duration</tr>")
        for row in recent[:50]:
            e.append(f'<tr><td>{esc(str(row["timestamp"]))}'
                     f'<td>{esc(str(row["endpoint"]))}'
                     f'<td class=n>{row["status"]}'
                     f'<td class=n>{row["bytes"]}'
                     f'<td class=n>{row["duration_ms"]} ms</tr>')
        e.append("</table>")

    e.append("<footer>" + _NAV + " &middot; Raw data: "
             "<a href=/api/usage-old.json>/api/usage-old.json</a> &middot; "
             "<a href=/api/usage-old.csv>/api/usage-old.csv</a></footer>")
    e.append("</body></html>")
    return "".join(e)
