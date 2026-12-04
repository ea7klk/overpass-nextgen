"""Fetch minutely replication diffs.

The feed lags. A 404 for the newest sequence is normal and must be retried, not
treated as an error -- that distinction is the difference between a pipeline
that stalls at every busy minute and one that keeps up.
"""

from __future__ import annotations

import gzip
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

USER_AGENT = "overpass-nextgen/1.0 (+https://github.com/ea7klk/overpass-nextgen)"


class FeedError(RuntimeError):
    """The replication feed could not be read and should be retried."""


@dataclass(frozen=True)
class RemoteState:
    sequence: int
    timestamp: str


def sequence_path(sequence: int) -> str:
    padded = f"{sequence:09d}"
    return "/".join((padded[:3], padded[3:6], padded[6:9]))


def _get(url: str, timeout: int = 30) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def fetch_state(base_url: str, sequence: int, timeout: int = 30) -> RemoteState:
    url = f"{base_url.rstrip('/')}/{sequence_path(sequence)}.state.txt"
    try:
        raw = _get(url, timeout).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise FeedError(f"state {sequence}: HTTP {exc.code}") from exc
    fields = {}
    for line in raw.splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        fields[key.strip()] = value.strip().replace("\\:", ":")
    if "sequenceNumber" not in fields or "timestamp" not in fields:
        raise FeedError(f"state {sequence}: unexpected body")
    return RemoteState(int(fields["sequenceNumber"]), fields["timestamp"])


def latest_sequence(base_url: str, timeout: int = 30) -> int:
    try:
        raw = _get(f"{base_url.rstrip('/')}/state.txt", timeout).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise FeedError(f"latest state: HTTP {exc.code}") from exc
    for line in raw.splitlines():
        if line.startswith("sequenceNumber="):
            return int(line.split("=", 1)[1])
    raise FeedError("latest state: no sequenceNumber")


def fetch_diff(base_url: str, sequence: int, destination: Path, timeout: int = 30) -> Path:
    """Download one diff, decompressed, to ``destination``.

    Returns the path. Raises FeedError on anything retryable.
    """
    if destination.exists() and destination.stat().st_size > 0:
        return destination
    url = f"{base_url.rstrip('/')}/{sequence_path(sequence)}.osc.gz"
    try:
        raw = _get(url, timeout)
    except urllib.error.HTTPError as exc:
        raise FeedError(f"diff {sequence}: HTTP {exc.code}") from exc
    try:
        payload = gzip.decompress(raw)
    except OSError as exc:
        raise FeedError(f"diff {sequence}: not gzip: {exc}") from exc
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".part")
    temporary.write_bytes(payload)
    temporary.replace(destination)
    return destination


def wait_for_state(base_url: str, sequence: int, *, deadline_seconds: int = 900,
                   sleep=time.sleep) -> RemoteState:
    """Block until the feed publishes ``sequence``. Raises FeedError on timeout."""
    started = time.monotonic()
    delay = 5
    while True:
        try:
            return fetch_state(base_url, sequence)
        except FeedError:
            if time.monotonic() - started > deadline_seconds:
                raise
            sleep(delay)
            delay = min(delay * 2, 60)
