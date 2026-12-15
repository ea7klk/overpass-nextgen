# 03 — Enrichment resolver (OSM API)

- Status: **superseded 2026-12-15** — the OSM API resolver is retired. The
  dependency source is now the public Overpass instance
  `overpass.openstreetmap.fr`, one queued object per request, one dependency
  level, retries 15 s doubling ±10 s, successful-request gap 60–240 s, one
  request in flight. See [`docs/policy-compliance.md`](../policy-compliance.md)
  §9 and [`docs/operations.md`](../operations.md). A planet-PBF fallback was
  built and removed on 2026-12-14. The brief below is kept as written.
- Blocked by: 01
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

**The OWG email was sent; the reply was a refusal (2026-12-14).** The resolver
was switched off that morning, then the owner directed it back on with
randomized 1–4 minute spacing. See
[`policy-compliance.md`](../policy-compliance.md) §3; the planet-PBF fallback
in [`planet-pbf-as-dependency-source.md`](../planet-pbf-as-dependency-source.md)
was built and removed the same day.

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

The commands below were `python3 -m unittest ...` until 2026-12-06, and none of
them ran a single test: the suite is pytest, so unittest collected nothing and
exited 5 (`NO TESTS RAN`). Some file names were wrong too. Corrected here.
Database tests skip themselves unless `TEST_DATABASE_URL` is set.

```
python3 -m pytest tests/test_resolve.py tests/test_limiter.py -v
python3 -m pytest tests -q
```

Live checks (hit the real API sparingly — these are not unit tests):

```sh
curl -s -H "User-Agent: overpass-nextgen/1.0" \
  "https://api.openstreetmap.org/api/0.6/way/2556770/full" | grep -c "<node"
# expect 4
```

## Work done

Built 2026-12-04, running since ingestion was switched on.

`limiter.py` holds two implementations of the same contract. `SpacedLimiter` is
the in-process version described above, reserve-inside-the-lock and no credit
banking. `DatabaseLimiter` is the one in service: it reserves the next slot by updating
the single `api_slot` row in one statement, so the floor holds across processes
and across pod restarts. The in-process version exists because the database one
needs a connection, and because a test that asserts the spacing property is
easier to write against a clock than against a database.

The reason both exist is a measured failure, not a preference: with one limiter
per process, two workers each spaced 10 s, interleaved, and the
`/dashboard` page reported "Smallest gap between consecutive requests: 0.3s —
BELOW the 10-second floor". The row is now the only clock.

`resolve.py` implements the queue, the client, and the staleness check. Every
request carries the configured `User-Agent` (with contact address) and
`Referer`, both configurable so a fork does not identify as this project. Batch
size is 500. `/full` is preferred for relations. A 404 raises `RefNotFound`,
which the writer treats as unresolvable rather than as a transient failure.

Every request is written to `request_log` — table, timestamp, endpoint, status,
bytes, duration, outcome — which is what feeds `/dashboard` and what the OWG
email promises.

Verified against the live service rather than in prose: 95 requests and 29.2 MiB
since 2026-12-05, smallest gap between consecutive requests 10.1 s in the last
hour and 10.0 s over 24 hours. Zero Overpass endpoints appear in the module.

### Still open

The acceptance criterion "The OWG response is recorded in this issue before the
first live request" is **not met**. The live requests started before the email was
sent, and have continued. That is tracked in GitHub issue #9 and is not something
this document can resolve; it is recorded here so the gap is not read as an
oversight in the resolver.

## Out of scope

- Deciding whether to apply the result (04).
- Propagation of changed dependencies (05).
- Sending the OWG email — that is GitHub issue #9, an operator action with a
  drafted message in [`docs/owg-email.md`](../docs/owg-email.md).
- Reading the OSMF Terms of Use in depth. Done once, summarised in
  [`policy-compliance.md`](../policy-compliance.md).

## Decisions taken

- **Neither, exactly.** A queued root is always resolved with one `/full` call —
  one object and its immediate members — and anything still missing is queued
  again and fetched in its own call. Batching is used only for the direct refs the
  writer already has (`resolve_refs`, in chunks of 500).
  The recommended threshold did not survive contact with the data: expanding a
  whole closure in one request is not viable when a hiking superroute reaches
  thousands of ways and tens of thousands of nodes, which at one request per ten
  seconds is hours per root. One object per call bounds the work and lets the
  cursor keep moving (`worker.resolve_one`).
