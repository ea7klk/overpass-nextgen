# OSM service usage policy — compliance notes

Retrieved 2026-12-04 from the sources listed at the end. **Read this before
working on issues 03 (resolver) or 06 (bootstrap).**

This file exists because a policy check found a conflict with the current
design. That finding is §3.

---

## 1. Which services are involved

| service | what we use it for | governing policy |
| --- | --- | --- |
| `planet.openstreetmap.org` | bootstrap PBF, minutely diffs | OSMF Terms of Use; "download service" is the sanctioned bulk path |
| `api.openstreetmap.org/api/0.6` | enrichment lookups — **in use at owner direction** | **API Usage Policy** |
| any Overpass instance | nothing (excluded) | Overpass has its own limitations |

The API Usage Policy is explicit that it covers the **editing API**:

> "Note that 'API' relates to the data editing API."

and that use of any OSMF service is governed by the OSMF Terms of Use.

---

## 2. The requirements, verbatim

From the API Usage Policy, "Technical Usage Requirements":

> - Valid User-Agent identifying application and version. Faking another app's
>   User-Agent WILL get you blocked.
> - If known, a valid HTTP Referer.
> - Maximum of 2 download threads.

From "Requirements":

> - Clearly display licence attribution as required.
> - Do not actively or passively encourage copyright infringement.
> - Do not submit website forms in an automated manner or on behalf of users.
>   Website forms are intended only for users interacting directly with the
>   website.

From "Heavy Users":

> "We request that you set up your own data server, usually with planet.osm; or
> use another provider."

From the opening section:

> "To avoid having your access blocked, please discuss your requirement with
> system administrators either via their wiki pages or on the IRC channel prior
> to starting."

And on stability:

> "Clients may be blocked without notice if they are affecting the service level
> for others or causing data corruption."

> "This policy may change at any time… Commercial services, or those that seek
> donations, should be especially aware that access may be withdrawn at any
> point."

**No numeric request-per-second limit is documented.** The policy is
qualitative: it turns on whether you affect the service level for others and
whether you discussed it first. Do not assume a published quota exists that you
can measure against.

---

## 3. The finding: the editing API is not for read-only use

This is the sentence that matters:

> "The editing API is provided in order to edit the map data, **not** for
> read-only purposes or projects."

The design's RESOLVE step (issue 03) uses `GET /api/0.6/nodes?nodes=…`,
`/way/{id}/full` and `/relation/{id}/full` **purely read-only**. That is
squarely inside the discouraged category, and the policy separately directs bulk
users to the download service.

### Outcome: the request was declined (2026-12-14)

**The OSM Foundation denied the use of the API.** The position below was
reversed that morning: the resolver was switched off (`WORKER_MODE=ingest`) and
the queue stopped being answered.

Later the same day the project owner directed the resolver back on, against
that refusal, with a new spacing rule: **requests start at random gaps between
one and four minutes (60–240 seconds), globally, with no fixed cadence**. This
is an owner decision to use the API despite the Foundation's refusal and the
policy sentence above; it is **not** a finding that the use is sanctioned or
compliant. The request is still identified by the configured `User-Agent` and
`Referer`, and every request is still recorded in `request_log` and shown on
`/dashboard`. Randomising the interval hides a mechanical cadence; it does not
change what the policy says.

What that means in the running system:

- the worker runs `WORKER_MODE=all`: minutely diffs are applied and the
  enrichment queue is drained through the API at random 60–240 second gaps;
- a radio-tagged object whose references the diffs do not carry is resolved
  from the API; the writer still holds the root rather than writing it
  incomplete if resolution fails, and missing references are backed off;
- a full planet PBF resolver (the bulk path) was built and briefly deployed on
  2026-12-14, then decommissioned the same day: the planet file, its PVC and PV
  and the `overpass-next-planet` CronJob were deleted;
- the options that remain if the API is refused again are in §4.

### The position while the answer was pending (2026-12-04) — superseded

**Status: accepted risk, taken by the project owner on 2026-12-04. This is not a
finding that the use is sanctioned. It is not.**

The reasoning, recorded so it can be re-examined:

- the volume is ~2-7 requests/day, which cannot plausibly affect the service
  level for other users — the policy's own concern;
- requests were spaced by a hard minimum interval of 10 seconds (since
  2026-12-14: random 60–240 second gaps), so a pathological burst is capped at
  60 requests/hour;
- every request carries an identifying `User-Agent` with a contact address and a
  `Referer`, so the traffic is attributable to a reachable operator;
- backoff honours `Retry-After`; there are no tight retry loops;
- the overwhelming majority of data comes from `planet.osm`, not from the API.

What is **not** claimed: that this is permitted. The sentence is categorical and
does not carve out small users. If the OWG says no, the fallbacks in §4 apply and
this decision is reversed.

**The email was sent, and answered no** — see the outcome above. The draft is
kept in [`owg-email.md`](owg-email.md); the exchange is recorded in GitHub
issue #9, which is closed.

### Why the randomized 1–4 minute interval

The policy sets no numeric rate limit, so the interval is our own conservative
choice, not a compliance threshold. Until 2026-12-14 it was a fixed 10-second
floor. On 2026-12-14 the owner changed it to a uniform random draw between 60
and 240 seconds, so the spacing does not have a fixed cadence, while keeping a
hard minimum of one minute. Validation rejects a minimum below 60 s or a
maximum above 240 s.

What it guarantees:

- **no two request starts closer than 60 seconds**, globally, even under
  contention or across workers;
- the gap is **at most 4 minutes** and varies from draw to draw;
- no credit banking — a long idle period does not buy a burst afterwards;
- with ~110 ms response times only one request is ever in flight, so the
  "maximum of 2 download threads" allowance is never approached.

The limiter is tested for these properties (`tests/test_limiter.py`):

1. no two starts closer than the minimum, including when several callers
   contend;
2. the gap is drawn within [60, 240] and repeated draws are not a fixed
   cadence;
3. no credit banking after an idle period.

Property 3 is the one that is usually missed. A naive token bucket accumulates
credits and releases a burst after idleness; that is the worst possible behaviour
for a shared service.

The limiter must be **process-global and shared**, not per-worker. The slot is
a row in the database (`api_slot`), reserved by a single atomic UPDATE. Two
workers each choosing their own gap would halve the effective minimum, which is
how 0.3 s gaps once got into the log.

## 4. Fallbacks if the API is not available

In descending order of preference. All of them are worse than a sanctioned API
use, which is why §3 comes first.

| option | cost | downside |
| --- | --- | --- |
| **Ask OWG** | an email | **declined, 2026-12-14** — §3 |
| **Full planet PBF + osmium** — keep a planet PBF, resolve missing refs with `osmium getid -r`, batched | 96 GB disk; ~35 min per batched update; ~15 min per scan | built and briefly deployed 2026-12-14, then **removed the same day** (file, PVC, PV, CronJob deleted); [`planet-pbf-as-dependency-source.md`](planet-pbf-as-dependency-source.md) |
| **Keep more local state** — retain a rolling diff window so recent objects are always local | tens of MB | does not help for objects last changed years ago |
| **Local Overpass instance** fed from the same diffs | we already run one | see §5; it cannot be kept filtered *and* complete cheaply |
| **Another provider**, per the policy's "Alternative Data Providers" list | varies | new dependency, likely commercial terms |
| **Sparse planet extract** — periodic `osmium extract` of regions containing roots | hundreds of MB | global coverage makes this awkward; still not per-object lookups |

Note what is **not** on this list: public Overpass. Measured at HTTP 502 "at
capacity" repeatedly, and its error page directs automated users to run their
own instance. Using it as a reliability fallback would replace a policy problem
with an availability problem.

---

## 5. Why Overpass is not simply "the sanctioned read-only API"

The policy describes Overpass as:

> "an API provided for read only purposes. It is part of the OpenStreetMap
> ecosystem, but not as 'core' as the main editing API covered by this policy.
> They are however subject to limitations and policies of their own."

So Overpass is the officially-read-only path — but it is outside this policy and
governed separately, and the public instances are demonstrably overloaded.
Running our own (which we do) makes us the operator, and then the honest
statement is that we need our own instance to hold the objects we need to look
up, which is the whole problem restated.

---

## 6. Concrete obligations for the implementation

These are requirements on the code, not advice.

### User-Agent

Format: application name plus version, plus a contact URL.

```
overpass-nextgen/1.0 (+https://github.com/ea7klk/overpass-nextgen; ops@example.org)
```

- Must identify **this** application and its version. Never impersonate.
- Must be configurable, so a fork does not silently identify as this project.
- Every request, including retries and HEADs.

### Referer

> "If known, a valid HTTP Referer."

A server-side worker has no browsing context, so there is no natural referer.
Send the project URL as the referer anyway:

```
Referer: https://github.com/ea7klk/overpass-nextgen
```

Rationale: the requirement's purpose is to identify the calling application, and
a worker that sends nothing is less identifiable than one that sends its project
page. Document the choice in the resolver code so a future reader does not
"clean up" the header as unused.

### Request spacing — random 1 to 4 minutes

**At most one request starts per random gap in [60, 240] seconds, globally.**

- Enforced by a shared limiter, not per worker. The slot lives in `api_slot`
  and is reserved atomically; two workers cannot undercut the minimum.
- The spacing applies to request **starts**, not completions.
- No credit banking: after an idle hour the next request goes immediately, and
  the one after it waits the next random gap. A token bucket that accumulates
  credit would release a burst — the opposite of the intent.
- Because 60–240 s is far longer than the ~110 ms response time, only one
  request is ever in flight. The 2-connection allowance below is therefore
  never approached in practice, but the semaphore stays as a guard.
- The draw is uniform and independent per slot; no fixed cadence.

This is a project decision, not a policy requirement — the policy documents no
numeric limit. It was a fixed 10 s floor until 2026-12-14, when the owner
replaced it with the randomized 60–240 s window.

### Concurrency

Maximum **2** connections, as a hard guard. Enforce with a semaphore in the HTTP
client, not by convention. Assert it in a test. With 60–240-second spacing this is
redundant in practice and exists so that a future change to the interval cannot
silently exceed the documented allowance.

### Attribution

Responses from the API and from the database carry ODbL attribution. Our shim
already emits:

```
"The data included in this document is from www.openstreetmap.org.
 The data is made available under ODbL."
```

Keep it. Do not strip it from `osm3s.copyright`. Any UI showing this data must
display "© OpenStreetMap contributors".

### Retry behaviour

Back off on 429 and 5xx. Honour `Retry-After`. Never retry in a tight loop — the
policy's concern is aggregate load, and a retry storm is exactly how a small
client becomes a problem.

---

## 7. Compliance checklist

Run through this before issue 03 is closed and again before cutover (issue 08).

- [x] OWG email sent; the answer was **declined** (2026-12-14), recorded in
      issue #9 and in §3. The owner directed the resolver back on against the
      refusal with randomized 1–4 minute spacing
- [ ] `User-Agent` includes application name, version, and a contact URL
- [ ] `Referer` set to the project URL, with a comment explaining why
- [ ] Shared limiter enforces >= 60 s and <= 240 s, random draw per slot,
      process-global
- [ ] Test asserts no two starts are closer than the interval, and gaps vary
      within the 1–4 minute bounds
- [ ] Test asserts no credit banking after idle
- [ ] Semaphore caps concurrency at 2; a test asserts it
- [ ] Batch size 500 (measured URI ceiling ~725; 1000 → HTTP 414)
- [ ] 429/5xx backoff with `Retry-After`; no tight retries
- [ ] ODbL attribution present in every shim response
- [ ] No writes or edits of any kind to the API
- [ ] No automated submission of website forms
- [ ] Volume logged, so a future reviewer can see it was ~2–7/day

---

## 8. What is still unknown

Stated plainly so it is not mistaken for settled:

- **No published numeric rate limit exists.** Anything claimed about
  requests/second would be invented. The policy is qualitative.
- **The OWG's answer is no (2026-12-14).** The read-only API is closed to this
  project; the fallback question is §4.
- **Whether 1–4 minute randomized spacing is "enough" is a judgement, not a
  measurement.** It is slower than the former 10 s floor but the Foundation has
  not published a threshold, and its answer remains a refusal.
- **The policy can change**, including with immediate effect, and access can be
  withdrawn from commercial users especially. This project is not commercial,
  but the withdrawal clause is unconditional in principle.
- **Overpass's own policy** is referenced but not read here; if a local Overpass
  ever becomes the resolver, read its policy first.

---

## Sources

Retrieved 2026-12-04.

- API Usage Policy — <https://operations.osmfoundation.org/policies/api/>
- OWG policy index — <https://operations.osmfoundation.org/policies/>
- OSMF Terms of Use — <https://osmfoundation.org/wiki/Terms_of_Use>
- API capabilities (no rate-limit field advertised) —
  <https://api.openstreetmap.org/api/0.6/capabilities>

Related, not consulted in depth: Tile Usage Policy, Nominatim Usage Policy —
neither governs this project unless it starts serving tiles or geocoding.
