"""Resolve one queued OSM object at a time from a public Overpass instance.

Each request asks for exactly one queued object plus its **direct** members and
nothing deeper. A way brings its nodes (they are one level below the way, and
the writer needs them to build geometry); a relation brings its direct node,
way and relation members, but not the nodes of those member ways. Anything
still missing is queued by the writer and fetched in its own request later.

The request carries a meaningful User-Agent, a Referer naming the project and,
where the instance asks for it, a ``contact`` query parameter. All requests are
logged with their outcome so the Usage page can report real volume.
"""

from __future__ import annotations

import datetime as dt
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable

from lxml import etree as ET

from .parse import DiffObject

KINDS = ("node", "way", "relation")


class OverpassError(RuntimeError):
    """A request that did not produce a usable Overpass response.

    ``status`` is the HTTP status (0 if the request never got one), ``outcome``
    is the short label written to the request log, and ``retry_after`` is a
    server-supplied delay in seconds when it sent one.
    """

    def __init__(self, message: str, *, status: int = 0,
                 outcome: str = "error", retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.outcome = outcome
        self.retry_after = retry_after


def build_query(kind: str, object_id: int, timeout: int = 25) -> str:
    """One object and its direct members, with metadata, in Overpass QL.

    The named-set form is deliberate. ``node(r)`` without an input set reads the
    default set, which is empty after ``->.r``; ``node(r.r)`` reads the relation
    set itself. The bare ``>`` recursion is avoided because it also descends
    into the nodes of member ways, which would violate the one-level rule.
    """
    if kind == "node":
        return f"[out:xml][timeout:{timeout}];node(id:{object_id});out meta;"
    if kind == "way":
        return (
            f"[out:xml][timeout:{timeout}];way(id:{object_id})->.w;"
            "( .w; node(w.w); );out meta;"
        )
    if kind == "relation":
        return (
            f"[out:xml][timeout:{timeout}];relation(id:{object_id})->.r;"
            "( .r; node(r.r); way(r.r); rel(r.r); );out meta;"
        )
    raise ValueError(f"unsupported object kind: {kind!r}")


def parse_overpass(payload: bytes) -> list[DiffObject]:
    """Parse an Overpass ``out meta`` XML response into DiffObjects.

    Raises OverpassError for anything that is not a clean ``osm`` document:
    an HTML error page (Overpass sometimes sends errors with HTTP 200), a
    ``<remark>`` (partial result on timeout), or malformed XML. A partial
    answer must never be written as if it were complete.
    """
    try:
        root = ET.fromstring(payload, parser=ET.XMLParser(huge_tree=True,
                                                           resolve_entities=False,
                                                           no_network=True))
    except ET.XMLSyntaxError as exc:
        raise OverpassError(f"unparseable Overpass response: {exc}",
                            outcome="bad_response") from exc
    if root.tag != "osm":
        text = " ".join(t.strip() for t in root.itertext() if t.strip())
        outcome = "overpass_error"
        raise OverpassError(f"Overpass returned a non-OSM document: {text[:300]}",
                            outcome=outcome)
    remark = root.find(".//remark")
    if remark is not None:
        text = (remark.text or "").strip()
        outcome = "timeout" if "timed out" in text.lower() else "remark"
        raise OverpassError(f"Overpass remark: {text[:300]}", outcome=outcome)

    objects: list[DiffObject] = []
    for element in root.iter():
        if element.tag not in KINDS:
            continue
        try:
            object_id = int(element.get("id"))
            version = int(element.get("version") or 0)
        except (TypeError, ValueError):
            raise OverpassError("Overpass element with unusable id/version",
                                outcome="bad_response")
        lat = element.get("lat")
        lon = element.get("lon")
        objects.append(
            DiffObject(
                kind=element.tag,
                object_id=object_id,
                version=version,
                action="modify",
                tags={
                    t.get("k", ""): t.get("v", "")
                    for t in element
                    if t.tag == "tag" and t.get("k")
                },
                refs=_refs(element),
                element=ET.tostring(element, encoding="utf-8"),
                lat=float(lat) if lat is not None else None,
                lon=float(lon) if lon is not None else None,
            )
        )
    return objects


def _refs(element) -> list[str]:
    if element.tag == "way":
        return [f"node:{nd.get('ref')}" for nd in element
                if nd.tag == "nd" and nd.get("ref")]
    if element.tag == "relation":
        return [
            f"{m.get('type')}:{m.get('ref')}"
            for m in element
            if m.tag == "member" and m.get("type") in KINDS and m.get("ref")
        ]
    return []


def _retry_after(headers: dict[str, str]) -> float | None:
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        return max(0.0, float(raw.strip()))
    except ValueError:
        return None


@dataclass
class OverpassClient:
    base_url: str
    user_agent: str
    referer: str
    contact: str = ""
    query_timeout: int = 25
    timeout: int = 45
    on_request: Callable[[dict], None] | None = None

    def endpoint_name(self) -> str:
        return urllib.parse.urlsplit(self.base_url).hostname or self.base_url

    def _url(self) -> str:
        parts = urllib.parse.urlsplit(self.base_url)
        params = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if self.contact:
            params.append(("contact", self.contact))
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path,
             urllib.parse.urlencode(params), parts.fragment)
        )

    def _transport(self, url: str, body: bytes, headers: dict[str, str],
                   timeout: float) -> tuple[int, dict[str, str], bytes]:
        """Perform the POST. The only replaceable part for tests."""
        request = urllib.request.Request(url, data=body, headers=headers,
                                         method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                hdrs = {k.lower(): v for k, v in response.headers.items()}
                return response.status, hdrs, response.read()
        except urllib.error.HTTPError as exc:
            hdrs = {k.lower(): v for k, v in (exc.headers or {}).items()}
            try:
                payload = exc.read()
            except Exception:
                payload = b""
            return exc.code, hdrs, payload

    def _report(self, *, target: str | None, attempt: int, status: int,
                nbytes: int, started: float, outcome: str,
                started_at: dt.datetime) -> None:
        if self.on_request is None:
            return
        self.on_request({
            "endpoint": self.endpoint_name(),
            "target": target,
            "attempt": int(attempt),
            "status": int(status),
            "nbytes": int(nbytes),
            "duration_ms": int((time.monotonic() - started) * 1000),
            "outcome": outcome,
            "when": started_at,
        })

    def fetch_one(self, kind: str, object_id: int, *, target: str | None = None,
                  attempt: int = 0) -> list[DiffObject]:
        """Fetch one object and its direct members. May return an empty list."""
        query = build_query(kind, object_id, self.query_timeout)
        body = urllib.parse.urlencode({"data": query}).encode("utf-8")
        headers = {
            "User-Agent": self.user_agent,
            # Terms of use ask for an identifying application; a server-side
            # worker has no browsing context, so the project URL is the
            # honest Referer. Do not remove it as "unused".
            "Referer": self.referer,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/osm3s+xml, application/xml;q=0.9, */*;q=0.1",
        }
        started = time.monotonic()
        started_at = dt.datetime.now(dt.timezone.utc)
        try:
            status, response_headers, payload = self._transport(
                self._url(), body, headers, self.timeout)
        except (socket.timeout, TimeoutError) as exc:
            self._report(target=target, attempt=attempt, status=0, nbytes=0,
                         started=started, outcome="timeout", started_at=started_at)
            raise OverpassError(f"Overpass request timed out: {exc}",
                                outcome="timeout") from exc
        except (urllib.error.URLError, OSError) as exc:
            self._report(target=target, attempt=attempt, status=0, nbytes=0,
                         started=started, outcome="network", started_at=started_at)
            raise OverpassError(f"Overpass network error: {exc}",
                                outcome="network") from exc

        response_headers = {str(k).lower(): v for k, v in (response_headers or {}).items()}
        if status != 200:
            if status == 429:
                outcome = "http_429"
            elif status >= 500:
                outcome = "http_5xx"
            else:
                outcome = "http_4xx"
            snippet = payload[:300].decode("utf-8", "replace").strip()
            self._report(target=target, attempt=attempt, status=status,
                         nbytes=len(payload), started=started, outcome=outcome,
                         started_at=started_at)
            raise OverpassError(
                f"Overpass HTTP {status}: {snippet}",
                status=status, outcome=outcome,
                retry_after=_retry_after(response_headers),
            )

        try:
            objects = parse_overpass(payload)
        except OverpassError as exc:
            self._report(target=target, attempt=attempt, status=status,
                         nbytes=len(payload), started=started,
                         outcome=exc.outcome, started_at=started_at)
            exc.status = status
            raise
        self._report(target=target, attempt=attempt, status=status,
                     nbytes=len(payload), started=started,
                     outcome="ok" if objects else "empty",
                     started_at=started_at)
        return objects
