"""The replication feed client.

Issue 02 documents this module's behaviour and names `tests.test_fetch` in its
verification command, but the file did not exist: `fetch.py` was exercised only
through `monkeypatch.setattr(..., "fetch_diff", ...)` in the worker tests, which
replaces it rather than testing it.

Two behaviours are load-bearing and were therefore untested:

* the `AAA/BBB/CCC` path split, which is the difference between fetching the
  right diff and silently fetching a 404 forever;
* a 404 on the newest sequence being *normal* — the feed lags — so the pipeline
  waits instead of stalling at every busy minute.
"""
from pathlib import Path

import pytest

from overpass_nextgen import fetch
from overpass_nextgen.fetch import FeedError, sequence_path, wait_for_state

BASE = "https://planet.openstreetmap.org/replication/minute"


def test_sequence_path_splits_into_three_groups():
    assert sequence_path(7398871) == "007/398/871"


def test_sequence_path_zero_pads_small_sequences():
    assert sequence_path(1) == "000/000/001"


def test_sequence_path_keeps_the_leading_zero_of_the_first_group():
    """7404012 and 044012 must not collapse to the same path."""
    assert sequence_path(7404012) == "007/404/012"
    assert sequence_path(44012) == "000/044/012"
    assert sequence_path(7404012) != sequence_path(44012)


def test_state_parses_the_escaped_timestamp(monkeypatch):
    """Body copied from the live feed, 2026-12-06.

    The mirror escapes the colons in the timestamp and nothing else — hyphens
    are literal. Unescaping the colon is what makes the value a usable ISO
    timestamp.
    """
    monkeypatch.setattr(fetch, "_get", lambda url, timeout=30: (
        b"#Sun Dec 06 21:58:32 UTC 2026\n"
        b"sequenceNumber=7404017\n"
        b"timestamp=2026-12-06T21\\:58\\:05Z\n"
    ))
    state = fetch.fetch_state(BASE, 7404017)
    assert state.sequence == 7404017
    assert state.timestamp == "2026-12-06T21:58:05Z"


def test_state_without_a_sequence_number_is_an_error(monkeypatch):
    """A body that parses but has no sequence must not be read as zero."""
    monkeypatch.setattr(fetch, "_get", lambda url, timeout=30: b"timestamp=x\n")
    with pytest.raises(FeedError, match="unexpected body"):
        fetch.fetch_state(BASE, 1)


def test_wait_for_state_waits_through_a_404_rather_than_failing(monkeypatch):
    """The feed lagging is normal; giving up on the first 404 is the bug."""
    attempts = []

    def flaky(base_url, sequence, timeout=30):
        attempts.append(sequence)
        if len(attempts) < 3:
            raise FeedError(f"state {sequence}: HTTP 404")
        return fetch.RemoteState(sequence, "2026-12-03T14:59:00Z")

    slept = []
    monkeypatch.setattr(fetch, "fetch_state", flaky)
    state = wait_for_state(BASE, 7398871, sleep=slept.append)
    assert state.sequence == 7398871
    assert len(attempts) == 3
    assert slept == [5, 10], "backoff must grow, not spin"


def test_wait_for_state_gives_up_at_the_deadline(monkeypatch):
    clock = iter([0, 1, 500, 901, 902, 903])
    monkeypatch.setattr(fetch.time, "monotonic", lambda: next(clock, 999))
    monkeypatch.setattr(fetch, "fetch_state",
                        lambda *a, **k: (_ for _ in ()).throw(FeedError("HTTP 404")))
    with pytest.raises(FeedError, match="404"):
        wait_for_state(BASE, 1, deadline_seconds=900, sleep=lambda s: None)


def test_fetch_diff_keeps_an_already_downloaded_file(tmp_path, monkeypatch):
    """A restart must not re-download a diff that is already on disk."""
    destination = tmp_path / "diff.osc"
    destination.write_text("<osm/>")

    def explode(url, timeout=30):
        raise AssertionError("downloaded a diff that was already cached")

    monkeypatch.setattr(fetch, "_get", explode)
    assert fetch.fetch_diff(BASE, 1, destination) == destination


def test_fetch_diff_writes_atomically(tmp_path, monkeypatch):
    """A half-written diff must never be visible under its final name."""
    import gzip
    destination = tmp_path / "states" / "diff.osc"
    monkeypatch.setattr(fetch, "_get", lambda url, timeout=30: gzip.compress(b"<osm/>"))
    fetch.fetch_diff(BASE, 7398871, destination)
    assert destination.read_bytes() == b"<osm/>"
    assert not list(destination.parent.glob("*.part"))


def test_fetch_diff_rejects_a_body_that_is_not_gzip(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "_get", lambda url, timeout=30: b"<html>404</html>")
    with pytest.raises(FeedError, match="not gzip"):
        fetch.fetch_diff(BASE, 1, tmp_path / "x.osc")
    assert not (tmp_path / "x.osc").exists(), "a failed download left a file behind"
