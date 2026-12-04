"""Resolve missing objects from the OSM API.

Every request passes through one shared ``SpacedLimiter``, never around it. The
limiter is installed on the transport so no call site can bypass it, including
retries.

Policy position (docs/policy-compliance.md §3): the API is not sanctioned for
read-only use; the project proceeds at this volume with a 10-second floor and
sends the OWG email before the first production run. That email is tracked as
GitHub issue #9 and is not satisfied by this code existing.
"""

from __future__ import annotations

import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Iterable, Sequence

from lxml import etree as ET

from .limiter import SpacedLimiter
from .parse import DiffObject

KINDS = ("node", "way", "relation")


class ResolveError(RuntimeError):
    """Transient: retry later."""


class RefNotFound(ResolveError):
    """The object does not exist upstream. Distinct so callers can drop the ref."""


@dataclass
class ApiClient:
    base_url: str
    user_agent: str
    referer: str
    limiter: SpacedLimiter
    max_connections: int = 2
    batch_size: int = 500
    timeout: int = 30
    sleep: Callable[[float], None] = time.sleep
    # Called with one dict per request, success or failure. Wire it to
    # usage.record; the OWG email promises the volume is reportable.
    on_request: Callable[[dict], None] | None = None

    def _transport(self, url: str) -> bytes:
        """Perform the request. The only replaceable part; the limiter and the
        headers live in ``_get`` so neither can be bypassed by a subclass."""
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.user_agent,
                # "If known, a valid HTTP Referer." A server-side worker has no
                # browsing context, so this identifies the project itself.
                "Referer": self.referer,
                "Accept": "application/xml",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise RefNotFound(f"404 for {url}") from exc
            raise ResolveError(f"HTTP {exc.code} for {url}") from exc
        except urllib.error.URLError as exc:
            raise ResolveError(f"network error for {url}: {exc.reason}") from exc

    def _endpoint_name(self, path: str) -> str:
        """A stable label for reporting: 'nodes', 'ways', 'relation/full'."""
        head = path.split("?", 1)[0]
        parts = [p for p in head.split("/") if p]
        if len(parts) >= 2 and parts[1] == "full":
            return f"{parts[0]}/full"
        return parts[0] if parts else "unknown"

    def _get(self, path: str) -> bytes:
        self.limiter.acquire()          # every request, including retries
        url = f"{self.base_url.rstrip('/')}/{path.lstrip('/')}"
        started = time.monotonic()
        try:
            payload = self._transport(url)
        except RefNotFound as exc:
            self._report(path, 404, 0, started, "not_found")
            raise
        except ResolveError as exc:
            self._report(path, 0, 0, started, "error")
            raise
        self._report(path, 200, len(payload), started, "ok")
        return payload

    def _report(self, path: str, status: int, size: int, started: float, outcome: str) -> None:
        if self.on_request is None:
            return
        self.on_request(
            {
                "endpoint": self._endpoint_name(path),
                "status": status,
                "nbytes": size,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "outcome": outcome,
            }
        )

    def _parse(self, payload: bytes) -> list[DiffObject]:
        root = ET.fromstring(payload)
        out: list[DiffObject] = []
        for element in root.iter():
            if element.tag not in KINDS:
                continue
            out.append(
                DiffObject(
                    kind=element.tag,
                    object_id=int(element.get("id")),
                    version=int(element.get("version") or 0),
                    action="modify",
                    tags={
                        t.get("k", ""): t.get("v", "")
                        for t in element
                        if t.tag == "tag" and t.get("k")
                    },
                    refs=_refs(element),
                    element=ET.tostring(element, encoding="utf-8"),
                )
            )
        return out

    def full(self, kind: str, object_id: int) -> list[DiffObject]:
        """Full closure of one object, resolved server-side."""
        return self._parse(self._get(f"{kind}/{object_id}/full"))

    def batch(self, kind: str, ids: Sequence[int]) -> list[DiffObject]:
        plural = {"node": "nodes", "way": "ways", "relation": "relations"}[kind]
        joined = ",".join(str(i) for i in ids)
        return self._parse(self._get(f"{plural}?{plural}={joined}"))


def _refs(element) -> list[str]:
    if element.tag == "way":
        return [f"node:{nd.get('ref')}" for nd in element if nd.tag == "nd" and nd.get("ref")]
    if element.tag == "relation":
        return [
            f"{m.get('type')}:{m.get('ref')}"
            for m in element
            if m.tag == "member" and m.get("type") in KINDS and m.get("ref")
        ]
    return []


def group_refs(refs: Iterable[str]) -> dict[str, list[int]]:
    grouped: dict[str, list[int]] = {k: [] for k in KINDS}
    for ref in refs:
        kind, _, value = ref.partition(":")
        if kind in grouped and value.isdigit():
            grouped[kind].append(int(value))
    return {k: v for k, v in grouped.items() if v}


def resolve_refs(client: ApiClient, refs: Iterable[str]) -> list[DiffObject]:
    """Fetch the given refs. Raises ResolveError if any remains unavailable."""
    grouped = group_refs(refs)
    resolved: list[DiffObject] = []
    for kind, ids in grouped.items():
        for start in range(0, len(ids), client.batch_size):
            chunk = ids[start:start + client.batch_size]
            resolved.extend(client.batch(kind, chunk))
    return resolved


def closure(client: ApiClient, kind: str, object_id: int,
            max_depth: int = 4) -> list[DiffObject]:
    """/full, expanded until every contained object is itself complete.

    ``/relation/N/full`` returns the member relations but not their member ways,
    and returns ways without their nodes. Writing that payload registers a
    sub-relation with its true member_count while storing only the members that
    arrived -- the relation then looks short of itself forever, and its geometry
    cannot be measured.

    So the refs of everything fetched are followed in follow-up calls until
    nothing new appears. Each round is one call per kind, not one per object,
    and nothing already fetched is requested twice.
    """
    seen: dict[str, DiffObject] = {o.key: o for o in client.full(kind, object_id)}

    for _ in range(max_depth):
        wanted = sorted({r for o in seen.values() for r in o.refs})
        fresh = [r for r in wanted if r not in seen]
        if not fresh:
            break
        for obj in resolve_refs(client, fresh):
            previous = seen.get(obj.key)
            # Never replace a complete object with an empty one: the writer
            # deletes member rows on upsert, so the empty version would erase
            # what the previous one established.
            if (obj.kind in ("way", "relation") and not obj.refs
                    and previous is not None and previous.refs):
                continue
            if previous is not None and previous.version > obj.version:
                continue
            seen[obj.key] = obj

    return list(seen.values())


def resolver_for(client: ApiClient):
    """Adapt an ApiClient to the writer's ``Resolver`` signature."""
    def resolve(refs: Sequence[str]) -> list[DiffObject]:
        return resolve_refs(client, refs)
    return resolve
