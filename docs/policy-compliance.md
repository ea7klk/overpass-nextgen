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
| `api.openstreetmap.org/api/0.6` | enrichment lookups until 2026-12-14 — **no longer used** | **API Usage Policy** |
| `overpass.openstreetmap.fr/api/interpreter` | enrichment lookups since 2026-12-15 | Overpass instance policy (§9) |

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

What that meant while the API was used (2026-12-04 → 2026-12-14):

- the worker ran `WORKER_MODE=all`: minutely diffs were applied and the
  enrichment queue was drained through the API at random 60–240 second gaps;
- a radio-tagged object whose references the diffs did not carry was resolved
  from the API; the writer still held the root rather than writing it
  incomplete if resolution failed, and missing references were backed off;
- a full planet PBF resolver (the bulk path) was built and briefly deployed on
  2026-12-14, then decommissioned the same day: the planet file, its PVC and PV
  and the `overpass-next-planet` CronJob were deleted.

**2026-12-15: the resolver moved to a public Overpass instance.** The owner
directed the dependency source back to Overpass, the officially read-only API of
the OSM ecosystem (§5), after the OSM API refusal. The OSM API is no longer
contacted; its history remains in `request_log` and on the Usage (old) page.
The chosen instance, its terms, and the request rules are in §9.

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
- **Overpass instance policies are independent** and may change without
  notice. The chosen instance was reviewed on 2026-12-15 (§9); reassess before
  changing `overpass_base_url` or increasing volume. Public instances offer no
  guarantee of service.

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


---

## 9. Overpass API use — instance choice and terms (2026-12-15)

The owner directed the resolver to move from the OSM API to a public Overpass
server. Overpass is the read-only API in the OSM ecosystem (§5), and each
instance is governed by its own terms. EU candidates were probed on 2026-12-15
from this host:

| instance | location / coverage | observation | terms | decision |
| --- | --- | --- | --- | --- |
| `overpass.openstreetmap.fr` | France (EU), worldwide | HTTP 200 in ~0.13 s for node, way and relation queries; `osm_base` about 1 minute behind; 48 slots; a rapid burst of probes returned nginx HTTP 429, then recovered after a cooldown | OSM France; old wiki page: usable by anyone, worldwide coverage, roughly 1,000 queries/day per project, and mechanical clients should add `contact=email`; maintainers state no guarantee of service (osm-fr issue #669) | **chosen** |
| `overpass-api.de` | Germany (EU), worldwide (FOSSGIS) | HTTP 502 "at capacity" repeatedly on 2026-12-04 and 2026-12-15 | usage policy restricts it to OSM community / QA scripts / non-substantial use; data-only websites and apps are strongly discouraged | rejected |
| `overpass.private.coffee` (formerly `overpass.kumi.systems`) | Austria (EU), worldwide | `/api/status` 500, interpreter returns HTTP 200 with `runtime error: ... Unix_Socket::7`; service unavailable during the 2026-12-15 probe | terms allow any project, free and unlimited, asking for meaningful User-Agent + contact, POST preferred, notify before >10 req/s or >10 concurrent | rejected (unavailable) |
| `overpass.osm.ch` | Switzerland only | answers, but its data covers Switzerland only | ask the operator | rejected (coverage) |
| `ovp.dresel.systems` | Europe endpoint (EU), continent extracts | status 200; limit 4 parallel requests per IP; data from Geofabrik continent extracts updated daily | free, no key; asks for identifying User-Agent or Referer; contact given | rejected (daily lag and continent split; our database tracks minutely and is worldwide) |

Russian, Japanese and commercial instances were out of scope (outside the EU or
require an API key/payment).

### Terms exercised against `overpass.openstreetmap.fr`

Every request is a **POST** to `/api/interpreter` with a form field `data`:

- `User-Agent`: `overpass-nextgen/1.5 (+https://github.com/ea7klk/overpass-nextgen; ea7klk@ea7klk.es)`
  — identifies the application, version and a contact address; configurable so
  a fork does not identify as this project.
- `Referer`: `https://github.com/ea7klk/overpass-nextgen` — a server-side
  worker has no browsing context, so the project URL is the honest referer.
- `contact=ea7klk@ea7klk.es` as a query parameter, as the French instance's
  documented policy asks of mechanical clients.
- ODbL attribution is carried in every shim response.

The client sends **one queued object per request** and asks for **one dependency
level**: a way plus its nodes; a relation plus its direct member nodes, ways and
relations — never `>`, `>>`, or member ways' nodes. No batching of keys.

Spacing and retries (owner's rules, 2026-12-15):

- at most **one request in flight** across all processes: PostgreSQL advisory
  lock (`SingleFlight`);
- successful requests are separated by a random gap drawn from [60, 240]
  seconds (`api_slot`); a failed request does not advance the success slot;
- a failed request is retried after 15 s, doubling each time, randomising
  within ±10 s (the first retry can be as early as 5 s), with the nominal delay
  capped at 900 s; a longer server `Retry-After` is honoured;
- 429, 5xx, timeouts, network errors, Overpass `<remark>`/timeout responses and
  HTML error pages are retried; a valid empty response (`empty`) or a stale
  version is retried with the same backoff and never written;
- every attempt is recorded in `overpass_request_log` and shown on `/dashboard`
  (`Usage`). The old `request_log` is untouched and shown on `/usage-old`
  (`Usage (old)`).

Expected volume: the historical OSM API demand was ~29 lookups/day. One-level
queries can add one request per queued member object when a relation needs its
member ways, so a single large relation can generate many requests over hours;
each is a separate queued key and remains subject to the same one-at-a-time
and spacing rules.
