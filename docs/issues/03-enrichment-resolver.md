# 03 — Enrichment resolver (OSM API)

- Status: proposed
- Blocked by: 01, **and by an OWG policy answer** (see "Policy gate" below)
- Blocks: 04
- Risk: **high** — the only network dependency, and the policy does not sanction
  read-only use of this API
- Size: medium

## Policy gate — read this before designing anything

[`docs/policy-compliance.md`](../policy-compliance.md) §3 records a conflict that
must be resolved before this issue is implemented:

> "The editing API is provided in order to edit the map data, **not** for
> read-only purposes or projects." — OSM API Usage Policy

This resolver is purely read-only. Our volume (~2-7 requests/day, 2 connections)
cannot affect service levels, but the sentence is categorical and does not carve
out small users. The same policy gives the remedy:

> "please discuss your requirement with system administrators … prior to
> starting."

**Blocking action: contact the OSMF Operations Working Group**, describe the use
case factually (read-only, ~2-7 req/day, 2 connections, bulk data comes from
planet.osm, non-commercial, two small public map tools), and record the response
**in this issue**. Do not begin implementation until that answer exists.

If the answer is no, the fallbacks are in
[`policy-compliance.md`](../policy-compliance.md) §4. Do not silently proceed and
do not substitute public Overpass — it is measured unreliable and would trade a
policy problem for an availability problem.

## Why

When a root references an object the database does not have, something must
supply it. External Overpass is excluded (measurements §6 — 502 at capacity, and
its own operators direct automated users elsewhere). The planet PBF cannot be
scanned per lookup (§4). That leaves the OSM API, which does this job — subject
to the policy gate above.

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

Each of these comes from the API Usage Policy; the quoted text is in
[`policy-compliance.md`](../policy-compliance.md) §2.

- **`User-Agent` identifying application and version**, plus a contact URL.
  Requests without one are rejected with HTTP 406 — observed. Faking another
  application's UA "WILL get you blocked". Format:
  `overpass-nextgen/1.0 (+<project-url>; <contact>)`. Configurable, so a fork
  does not identify as this project.
- **`Referer`, "if known"**. A server-side worker has no browsing context, so
  send the project URL. Add a comment explaining why, so a later reader does not
  delete it as unused.
- **Maximum 2 concurrent connections.** Enforce with a semaphore in the client
  and assert it in a test — the policy says "maximum of 2 download threads".
- Batch at **500 ids** (measured URI ceiling ~725; 1000 → HTTP 414).
- Exponential backoff on 429/5xx, honouring `Retry-After`. Never tight-loop:
  a retry storm is how a small client becomes a load problem.
- **No writes of any kind.** This resolver must never call an editing endpoint.
- **Log the volume** so a future reviewer can confirm it stayed at ~2-7/day.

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
- No request is made without the configured `User-Agent` **and** `Referer` —
  assert on a recorded request or a stubbed transport.
- The module never contacts an Overpass endpoint. Add a test that greps the
  source for `overpass` and fails if a URL appears outside comments.
- The module never issues a write: assert that no method other than `GET` is
  reachable, and that no path outside `/api/0.6/{node,way,relation}` is
  constructed.
- Concurrency never exceeds 2, proven with a counting semaphore in a test.
- The OWG response is recorded in this issue before the first live request.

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
- Reading the OSMF Terms of Use in depth. Done once, summarised in
  [`policy-compliance.md`](../policy-compliance.md).

## Open decisions

- Whether to prefer `/full` for ways above a node-count threshold, or always
  batch. Recommend: batch under 400 node refs, `/full` above.
