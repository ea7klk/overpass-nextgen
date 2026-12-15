# Email to the OSMF Operations Working Group

Status: **sent; the reply was a refusal (2026-12-14).** The OSM Foundation denied
the read-only API use. The resolver was stopped that morning; a planet-PBF
fallback was built and removed the same day, and on 2026-12-15 the dependency
source moved to the public Overpass instance `overpass.openstreetmap.fr` (see
`policy-compliance.md` §9). The OSM API is no longer contacted. The text below
is kept as sent; its "10 seconds" and OSM API endpoints describe the proposal
at the time, not the current implementation.

---

**To:** operations@osmfoundation.org
**Subject:** Read-only use of the OSM API for a small filtered dataset — requesting guidance

---

Hello,

I maintain two small, non-commercial public tools for the amateur-radio mapping
community (a map of radio-tagged OSM features, and a POTA spot viewer). Both are
served from a single Kubernetes node I operate. I would like to ask for guidance
on whether a small read-only use of the OSM API is acceptable, and to describe it
precisely so you can judge it.

## Background

The dataset is a filtered view of OSM containing only objects tagged
`communication:amateur_radio*` together with the objects they reference — about
14,400 tagged objects and 5.3 million dependency objects. It is published through
an Overpass instance I run locally, so the query traffic from my two tools never
reaches your servers.

The bulk of the data comes from `planet.openstreetmap.org`: a 94 GB planet
snapshot, kept current with the minutely replication diffs. That is the normal,
sanctioned path and it covers almost everything.

## Where the API would be used, and why

The only gap is this: a minutely diff carries a tagged object's complete
reference list, but not the objects it points at. When a way is edited to
reference a node that has not changed since, say, 2015, that node appears in no
diff I will ever receive. I need to fetch it once, from somewhere authoritative.

I have measured how often this happens. Over a 29-hour sample of the live feed:

- 8 radio-tagged objects were edited (about **6.5 per day**);
- those objects referenced 94 objects absent from their own diffs, which batch
  into roughly **1–3 API requests per edited object**.

So the expected volume is **about 2–7 requests per day**, with a realistic upper
bound of **around 20 per day** if every edit needed three requests and the number
of edits doubled.

The endpoints would be:

```
GET /api/0.6/nodes?nodes=<up to 500 ids>
GET /api/0.6/ways?ways=<ids>
GET /api/0.6/way/{id}/full
GET /api/0.6/relation/{id}/full
```

All read-only. No edits, no changesets, no uploads of any kind. `/full` is
preferred for relations because it returns the whole closure in one request.

## What I am doing to be a good citizen

- **Minimum 10 seconds between requests**, enforced by a global limiter whose
  slot lives in the shared database, so it holds across every process that may
  make a request rather than only within one. That caps the absolute ceiling at 6 requests/minute, even if something
  goes wrong upstream — and in practice latency means only one request is ever
  in flight, so the "2 download threads" allowance is moot.
- **Descriptive `User-Agent`** on every request, including a contact address:
  `overpass-nextgen/1.0 (+https://github.com/ea7klk/overpass-nextgen; <contact>)`.
- **`Referer`** set to the project URL, since a server-side worker has no
  browsing context.
- **Exponential backoff** on 429 and 5xx, honouring `Retry-After`. No tight
  retry loops.
- **Volume logging**, so I can show you actual usage if you ask. Every request is
  recorded and published at <https://overpass-next.ea7klk.es/dashboard>, with a
  CSV export at <https://overpass-next.ea7klk.es/api/usage.csv>. It logs
  successes and failures alike, since a failed request still uses capacity.
- No automated submission of website forms.

At roughly 7 requests a day, average response size around 50 KiB (a way is
~2 KiB, a relation closure 100 KiB–2 MB), the total is on the order of **a few
hundred KiB per day**.

## Verifying this yourself

The dashboard at <https://overpass-next.ea7klk.es/dashboard> is generated from the
log, not maintained by hand. It reports total requests, bytes received, mean
latency, per-endpoint breakdown, and — relevant to the interval I describe above —
the smallest gap observed between consecutive requests. If that number were
below ten seconds, the page would say so.

The CSV export is there because you may prefer a file to a web page.

## The question

I want to check this is acceptable before switching it on, because I am aware
that the API Usage Policy describes the editing API as intended for editing
rather than for read-only projects, and asks that requirements be discussed with
you first. I would rather ask than assume.

If it is not acceptable at this scale, or you would prefer a different approach,
I would be grateful for a pointer. The alternatives I can see are all worse for
my use case — retaining a larger rolling diff window locally, or holding a
regional extract — but I would rather follow your guidance than pick one
unilaterally.

Thank you for maintaining the infrastructure.

Kind regards,

<name>
<project URL>
<contact address>

---

## Notes for the sender

- Fill in `<name>`, `<contact>`, and the User-Agent contact.
- The policy names three contact channels: the OWG's wiki page, their IRC
  channel, or email to `operations@osmfoundation.org`. Email leaves a record,
  which is why the draft uses it — the reply is the thing that needs to be
  quotable later.
- Do not overstate. The figures above come from a 29-hour sample; say so if
  asked for methodology. The 29-hour sample is small, and a seasonal peak could
  be several times higher.
- If the answer is "yes, at this volume", record it verbatim in issue #9 and
  reference it in `docs/policy-compliance.md` §3.
- If the answer is "no" or "use X instead", do not deploy. The fallbacks are in
  `docs/policy-compliance.md` §4.
