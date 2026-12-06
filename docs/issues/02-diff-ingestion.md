# 02 — Diff ingestion and root extraction

- Status: **done** — implemented, in service since 2026-12-06
- Blocked by: 01
- Blocks: 04
- Risk: low
- Size: small-medium

## Why

Every minute produces a diff. Most contain nothing we care about — measured
0.45% contain any radio-tagged change (measurements §8). Parsing them correctly
and cheaply, and extracting the right roots, is the entry point to everything.

## What to build

### Fetch

`fetch.py`:

```python
def state(config, sequence) -> dict      # sequenceNumber, timestamp
def fetch_diff(config, sequence) -> Path  # cached locally under state/diffs/
def latest(config) -> dict                # upstream head
```

- URL layout: `<base>/<AAA>/<BBB>/<CCC>.osc.gz` where the sequence is split into
  three groups of three digits.
- HTTP 404 on the newest sequence is **normal** — the feed lags. Retry with
  backoff, do not treat it as an error.
- Cache the downloaded `.osc.gz` until it has been applied; a restart must not
  re-download.

### Parse

`parse.py`, using `lxml.iterparse` with `resolve_entities=False`, `no_network=True`,
`huge_tree=True`. Never `lxml.etree.parse` a whole diff into memory.

```python
@dataclass
class DiffObject:
    kind: str          # 'node' | 'way' | 'relation'
    object_id: int
    version: int
    action: str        # 'create' | 'modify' | 'delete'
    tags: dict[str, str]
    refs: list[str]    # ['node:123', ...], complete for ways/relations
    element: bytes     # serialised, for re-emission
```

`refs` must be the **complete** list from the element — every `<nd ref>` for a
way, every `<member>` for a relation. OSM diffs always carry the full list on
modify, which is what makes enrichment tractable at all.

### Select roots

```python
def roots(diff: list[DiffObject], prefix: str) -> list[DiffObject]
```

An object is a root if any of its tag **keys** starts with the prefix. Note:
keys, not values — `communication:amateur_radio:pota=DE-0133` matches on the key.

A root that appears in a diff with `action=delete`, or with its matching tags
removed, is a **demotion** — it leaves the root set. Handle it in 04, but detect
it here and mark it.

## Acceptance criteria

- A diff with no matching object yields zero roots and is still marked applied.
- A way with 28 `<nd ref>` entries yields 28 refs in order.
- A relation with mixed `node`/`way`/`relation` members yields correctly prefixed
  refs.
- A tagged node yields zero refs.
- A root whose matching tag was removed is classified as a demotion, not a root.
- An object with two matching tag keys appears once.
- Parsing a 2.4 MB real diff takes under 200 ms and does not exceed a few MB of
  RSS.
- Malformed XML raises a clear error naming the sequence, and the cursor does not
  advance.

## Verification

The commands below were `python3 -m unittest ...` until 2026-12-06, and none of
them ran a single test: the suite is pytest, so unittest collected nothing and
exited 5 (`NO TESTS RAN`). Some file names were wrong too. Corrected here.
Database tests skip themselves unless `TEST_DATABASE_URL` is set.

```
python3 -m pytest tests/test_parse.py tests/test_fetch.py -v
python3 -m pytest tests -q
```

Use captured real diffs as fixtures. Three are known to contain radio edits:
sequences **7397922** (way, 9 refs), **7398871** (way, 28 refs, all local),
**7397816** (relation, 15 way members). Store them under `tests/fixtures/`.

## Work done

Built 2026-12-04, in service since 2026-12-06.

`fetch.py` has `fetch_state`, `fetch_diff`, `latest_sequence` and
`wait_for_state`. The `AAA/BBB/CCC` path split is `sequence_path()`. A 404 on the
newest sequence is treated as the feed lagging, not as an error: `wait_for_state`
polls until the state file appears or a deadline passes. Diffs are written under
`state_dir/diffs/` and left there until applied.

`parse.py` reads with `lxml.etree.iterparse` (`resolve_entities=False`,
`no_network=True`, `huge_tree=True`) and clears elements as it goes, so a diff is
never held whole. `refs` come from every `<nd ref>` and every `<member>`, in
document order, prefixed `node:`/`way:`/`relation:`. `roots()` matches on tag
**keys** by prefix; `demotions()` marks a root that lost its matching tags.

Verified by `tests/test_parse.py` (15 tests) and `tests/test_fetch.py`
(10 tests), covering the acceptance criteria above: order preserved, mixed-type
relation members, tagged nodes yielding no refs, demotion classification, one
entry per object regardless of how many matching keys it carries, and a malformed
document raising `DiffParseError` with the sequence in the message.

`tests/test_fetch.py` was added on 2026-12-06. Until then this section named it
and the file did not exist: `fetch.py` was only ever reached through
`monkeypatch.setattr(..., "fetch_diff", ...)` in the worker tests, which replaces
it instead of testing it. Nothing covered the `AAA/BBB/CCC` path split or the
404-is-normal behaviour, and both are load-bearing — the first decides whether
the right diff is fetched at all, the second whether the pipeline waits out the
feed's lag or stalls at every busy minute.

### Deviation: the captured diffs were not used as fixtures

This issue asked for the three real diffs known to contain radio edits —
sequences 7397922, 7398871 and 7397816 — to be stored under `tests/fixtures/`.
They are not there. The fixtures are two small synthetic documents,
`radio-way.osc` (855 B) and `demotion.osc` (285 B).

The parse behaviour is covered; the *real-world shape* is not. A real way element
carries attributes and child elements the synthetic ones omit, and the one thing
a synthetic fixture cannot show is that OSM diffs always carry a complete `nd`
list. That property is the premise of the whole design, and it is currently
asserted in prose rather than tested against a captured document.

## Out of scope

- Deciding what to do with the roots (04).
- Fetching dependency objects (03).
