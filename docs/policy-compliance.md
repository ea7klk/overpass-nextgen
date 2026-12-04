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
| `api.openstreetmap.org/api/0.6` | enrichment lookups (`/full`, batch id) | **API Usage Policy** |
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

### Decision: proceed anyway, with mitigations, pending an OWG answer

**Status: accepted risk, taken by the project owner on 2026-12-04. This is not a
finding that the use is sanctioned. It is not.**

The reasoning, recorded so it can be re-examined:

- the volume is ~2-7 requests/day, which cannot plausibly affect the service
  level for other users — the policy's own concern;
- requests are spaced by a **hard minimum interval of 10 seconds**, so even a
  pathological burst is capped at 6 requests/minute;
- every request carries an identifying `User-Agent` with a contact address and a
  `Referer`, so the traffic is attributable to a reachable operator;
- backoff honours `Retry-After`; there are no tight retry loops;
- the overwhelming majority of data comes from `planet.osm`, not from the API.

What is **not** claimed: that this is permitted. The sentence is categorical and
does not carve out small users. If the OWG says no, the fallbacks in §4 apply and
this decision is reversed.

**The email is still required.** The policy asks that requirements be discussed
before starting, and that request has not been satisfied by deciding to proceed.
A draft is in [`owg-email.md`](owg-email.md); sending it is tracked in GitHub
issue #9. Sending it is not optional and not a formality — it is the difference
between an unstated assumption and a conversation with the operators.

### Why the 10-second interval

The policy sets no numeric rate limit, so the interval is our own conservative
choice, not a compliance threshold. It is chosen so that:

- throughput is bounded regardless of queue depth or a bug in the caller;
- with ~110 ms response times only one request is ever in flight, so the
  "maximum of 2 download threads" allowance is never approached;
- the visible load is indistinguishable from an occasional human query.

The limiter is tested for two properties (`docs/measurements.md` §14):

1. **no two request starts closer than the interval**, including when several
   callers contend;
2. **no credit banking** — a long idle period does not buy a burst afterwards.

Property 2 is the one that is usually missed. A naive token bucket accumulates
credits and releases a burst after idleness; that is the worst possible behaviour
for a shared service.

The limiter must be **process-global and shared**, not per-worker. Two workers
each spacing 10 seconds would produce a 5-second effective interval.

## 4. Fallbacks if the API is not available

In descending order of preference. All of them are worse than a sanctioned API
use, which is why §3 comes first.

| option | cost | downside |
| --- | --- | --- |
| **Ask OWG (do this first)** | an email | may be declined |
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

### Request spacing — 10 seconds minimum

**At most one request may start per 10 seconds, globally.**

- Enforced by a shared limiter, not per worker. Two workers each spacing 10 s
  would give a 5 s effective interval, which is not what was decided.
- The spacing applies to request **starts**, not completions.
- No credit banking: after an idle hour the next request goes immediately, and
  the one after it waits the full 10 s. A token bucket that accumulates credit
  would release a burst — the opposite of the intent.
- Because 10 s is far longer than the ~110 ms response time, only one request is
  ever in flight. The 2-connection allowance below is therefore never approached
  in practice, but the semaphore stays as a guard.

This is a project decision, not a policy requirement — the policy documents no
numeric limit. It is chosen to make the load unambiguously negligible.

### Concurrency

Maximum **2** connections, as a hard guard. Enforce with a semaphore in the HTTP
client, not by convention. Assert it in a test. With 10-second spacing this is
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

- [ ] OWG email sent (draft in `owg-email.md`); response recorded in issue #9
      and in §3. **Required, not optional** — proceeding without it is an
      unmitigated accepted risk
- [ ] `User-Agent` includes application name, version, and a contact URL
- [ ] `Referer` set to the project URL, with a comment explaining why
- [ ] Shared limiter enforces >= 10 s between request starts, process-global
- [ ] Test asserts no two starts are closer than the interval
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
- **The OWG's answer is unknown.** The project has decided to proceed before
  receiving one (§3). If the answer is negative, the decision is reversed and a
  fallback from §4 applies.
- **Whether 10-second spacing is "enough" is a judgement, not a measurement.**
  It is defensible at this volume but it is not a threshold the operators have
  set, because they have not published one.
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
