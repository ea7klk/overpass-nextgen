# 03 — Enrichment resolver (OSM API)

- Status: proposed
- Blocked by: 01 (the OWG email is **required before first production run**, but
  no longer gates implementation — see "Policy" below)
- Blocks: 04
- Risk: **high** — the only network dependency, and the policy does not sanction
  read-only use of this API
- Size: medium-large (queue + limiter + client)

## Policy

[`docs/policy-compliance.md`](../policy-compliance.md) §3 records the finding:
OSM's API Usage Policy says the editing API is "not for read-only purposes or
projects", and this resolver is read-only.

**Decision: proceed anyway, at this volume, with mitigations.** The owner has
accepted the risk. That is a deliberate choice, not a finding that the use is
sanctioned — do not describe it as compliant anywhere.

What makes it defensible:

- **10-second minimum between request starts**, enforced globally;
- ~2-7 requests/day, which cannot affect service levels;
- identifying `User-Agent` with a contact address, plus a `Referer`;
- backoff honouring `Retry-After`; no tight loops;
- the bulk of the data comes from `planet.osm`, not from the API.

**Still required: send the OWG email.** A draft with the expected volume is in
[`docs/owg-email.md`](../owg-email.md). It is tracked in GitHub issue #9 and must
be sent before the first production run — the policy asks that requirements be
discussed first, and deciding to proceed does not satisfy that. If the answer is
negative, reverse the decision and use a fallback from
[`policy-compliance.md`](../policy-compliance.md) §4.

## Why

When a root references an object the database does not have, something must
supply it. External Overpass is excluded (measurements §6 — 502 at capacity, and
its own operators direct automated users elsewhere). The planet PBF cannot be
scanned per lookup (§4). That leaves the OSM API, which does this job — subject
to the policy position above.

Measured: `/full` resolves a complete closure server-side; batches take ~725 ids;
latency is a stable 110 ms.

## What to build

Three pieces: a limiter, a queue, and the client. The limiter and queue are not
optional refinements — they exist because a 10-second request floor cannot be
honoured from inside a write transaction.

### SpacedLimiter — 10 seconds minimum

```python
class SpacedLimiter:
    def __init__(self, interval: float = 10.0): ...
    def acquire(self) -> None:
        with self._lock:
            now = self._clock()
            wait = max(0.0, self._next_at - now)
            self._next_at = max(now, self._next_at) + self.interval   # reserve
        if wait:
            self._sleep(wait)
```

Two properties, both tested (measurements §14):

- no two request **starts** closer than the interval, under contention;
- **no credit banking**: idle time does not accumulate a burst.

Reserve the slot inside the lock before sleeping. Sleeping outside the lock
without reserving lets several callers wake together and fire simultaneously.

The limiter is **process-global**. Two workers each spacing 10 s would give a
5 s effective interval, which is not the decision.

### Enrichment queue

```sql
CREATE TABLE enrichment_queue (
  key text PRIMARY KEY, version int NOT NULL, first_seen bigint NOT NULL,
  attempts int NOT NULL DEFAULT 0,
  next_try_at timestamptz NOT NULL DEFAULT now(), last_error text
);
```

- `enqueue(key, version)` on demand; a later edit replaces the row and bumps
  `version`.
- `claim()` returns the next due row.
- **Staleness check:** if the queued `version` is older than the object's current
  version in the database, discard the work. Without this, a root edited twice in
  a minute could be written at an old version after a newer one landed.

### Client

```python
def resolve(config, refs: list[str]) -> list[bytes]:
    """Return serialised OSM XML for each ref, raising if any cannot be resolved."""
```

Every call passes through `SpacedLimiter.acquire()` first. The limiter wraps the
transport, not the individual call sites, so there is no path that bypasses it.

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

The first is a project decision; the rest come from the API Usage Policy and the
quoted text is in [`policy-compliance.md`](../policy-compliance.md) §2.

- **At least 10 seconds between request starts**, globally, via SpacedLimiter.

- **`User-Agent` identifying application and version**, plus a contact URL.
  Requests without one are rejected with HTTP 406 — observed. Faking another
  application's UA "WILL get you blocked". Format:
  `overpass-nextgen/1.0 (+<project-url>; <contact>)`. Configurable, so a fork
  does not identify as this project.
- **`Referer`, "if known"**. A server-side worker has no browsing context, so
  send the project URL. Add a comment explaining why, so a later reader does not
  delete it as unused.
- **Maximum 2 concurrent connections.** Enforce with a semaphore and assert it in
  a test. Redundant at 10 s spacing (only one request is ever in flight), kept as
  a guard so a future interval change cannot silently exceed the allowance.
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
- Sending the OWG email — that is GitHub issue #9, an operator action with a
  drafted message in [`docs/owg-email.md`](../docs/owg-email.md).
- Reading the OSMF Terms of Use in depth. Done once, summarised in
  [`policy-compliance.md`](../policy-compliance.md).

## Open decisions

- Whether to prefer `/full` for ways above a node-count threshold, or always
  batch. Recommend: batch under 400 node refs, `/full` above.
