# 02 — Diff ingestion and root extraction

- Status: proposed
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

```
python3 -m unittest tests.test_parse tests.test_fetch -v
python3 -m unittest discover -s tests -v
```

Use captured real diffs as fixtures. Three are known to contain radio edits:
sequences **7397922** (way, 9 refs), **7398871** (way, 28 refs, all local),
**7397816** (relation, 15 way members). Store them under `tests/fixtures/`.

## Out of scope

- Deciding what to do with the roots (04).
- Fetching dependency objects (03).
