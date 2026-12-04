# 03 — Enrichment resolver (OSM API)

- Status: proposed
- Blocked by: 01
- Blocks: 04
- Risk: medium — the only network dependency, and a third party's policy applies
- Size: medium

## Why

When a root references an object the database does not have, something must
supply it. External Overpass is excluded (measurements §6 — 502 at capacity, and
its own operators direct automated users elsewhere). The planet PBF cannot be
scanned per lookup (§4). That leaves the OSM API, which does exactly this job.

Measured: `/full` resolves a complete closure server-side; batches take ~725 ids;
latency is a stable 110 ms.

## What to build

`resolve.py`:

```python
def resolve(config, refs: list[str]) -> list[bytes]:
    """Return serialised OSM XML for each ref, raising if any cannot be resolved."""
```

### Strategy

| situation | call |
| --- | --- |
| refs are ≤ batch size, all same type | `GET /nodes?nodes=...` / `ways=` / `relations=` |
| a way's nodes, more than batch size | `GET /way/{id}/full` |
| a relation, any members missing | `GET /relation/{id}/full` |

Rule of thumb: **prefer `/full` when the root is a relation**, because it returns
the whole closure in one request and cannot get traversal order wrong. For ways,
batch the node ids unless there are more than ~500.

### Requirements that are not optional

- **`User-Agent` identifying the application.** Requests without one are
  rejected with HTTP 406 — observed during this investigation. Faking another
  application's UA gets the client blocked.
- **Maximum 2 concurrent connections.** OSM's usage policy. Enforce in code with
  a semaphore, not by convention.
- Batch at **500 ids** (measured ceiling ~725, 1000 → HTTP 414).
- Exponential backoff on 429/5xx, capped. Respect `Retry-After` when present.

### What `/full` returns

A self-contained document containing the requested object and its closure. Verify
and parse it the same way as a diff: the response for a way must contain exactly
the nodes its `<nd>` elements reference. If it does not, the API is telling us the
object is incomplete — treat that as unresolvable rather than inserting a partial
object (design §4).

### Cache

Resolved objects are written into the database and never fetched again while
they remain dependencies. No separate cache is needed; the database is the cache.

## Acceptance criteria

- Resolving 3 node ids returns 3 elements in one request.
- Resolving a way whose nodes are all present locally still works if asked
  (no dependence on local state).
- A relation resolves via `/full` and returns every member.
- A 404 for a genuinely deleted object raises a distinct error type
  (`RefNotFound`) that 04 can act on, rather than a generic failure.
- More than 2 concurrent calls never happen — assert with a counting semaphore in
  a test.
- A 429 with `Retry-After` is honoured.
- No request is made without the configured `User-Agent` — assert on a recorded
  request or a stubbed transport.
- The module never contacts an Overpass endpoint. Add a test that greps the
  source for `overpass` and fails if a URL appears outside comments.

## Verification

```
python3 -m unittest tests.test_resolve -v
python3 -m unittest discover -s tests -v
```

Live checks (hit the real API sparingly — these are not unit tests):

```sh
curl -s -H "User-Agent: overpass-nextgen/1.0" \
  "https://api.openstreetmap.org/api/0.6/way/2556770/full" | grep -c "<node"
# expect 4
```

## Out of scope

- Deciding whether to apply the result (04).
- Propagation of changed dependencies (05).

## Open decisions

- Whether to prefer `/full` for ways above a node-count threshold, or always
  batch. Recommend: batch under 400 node refs, `/full` above.
