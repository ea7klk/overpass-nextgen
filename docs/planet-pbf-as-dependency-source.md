# Planet PBF as the dependency source

- Status: **built and removed, 2026-12-14** — built in the morning while the
  API was refused, then decommissioned the same day when the owner directed the
  API resolver back on with randomized 1–4 minute spacing. The planet file, its
  PVC/PV and the `overpass-next-planet` CronJob were deleted; `planet.py` and
  `planetter.py` remain as unscheduled code. The assessment below is kept as
  written; what was built is at the end
  ([What was built](#what-was-built-2026-12-14))
- Prompted by: the OSM Foundation's refusal of read-only API use
  ([`policy-compliance.md`](policy-compliance.md) §3)

## The question

The resolver fetched what a minutely diff cannot carry: an object that a
radio-tagged entity references, when the database does not hold it and the
minute's diff does not contain it. With the API refused, would a full
`planet.pbf` kept up to date from the minutely diffs, plus `osmium`, be a better
way to get those?

## Short answer

It is the only remaining source that can answer for an arbitrary old object —
and the OSM policy itself directs bulk users to `planet.osm.org` — and `osmium`
has the matching operation: `osmium getid -r` returns an object with its
referenced closure, the same shape `/full` did.

It is **not** "minutely", and it is not cheap:

- a PBF is a sorted, re-encoded container; any change to it is a **full rewrite**
  (~35 min, ~186 GB I/O) — so the planet can only be updated in batches;
- a lookup is a **full scan** of the file; there is no index — so lookups must
  be batched too.

Both are workable if batched, and the demand is only ~29 lookups/day.

## Numbers

Measured on this host, 2026-12-14, osmium 1.16.0. Scan rates are from a 50.7 MB
filtered extract (5.27M nodes / 153.8k ways / 6.5k relations — the same shape as
our own dataset), scaled linearly to the planet.

| operation | measured | on the 96.3 GB planet |
| --- | --- | --- |
| `planet-261207.osm.pbf` (published 2026-12-10) | 96,336,880,702 bytes | — |
| download (one 100 MiB range request) | 2.75 s, ~38 MB/s | ~42 min |
| `osmium getid -r` — the lookup | 0.459 s per 50.7 MB (110 MB/s) | **~15 min** per invocation |
| `osmium tags-filter` with references — the whole closure | 2.5 s per 50.7 MB, reads the input up to 3× | ~79 min |
| `osmium tags-filter -R` — references omitted | 0.275 s per 50.7 MB | ~9 min, but not what we need |
| rewrite to apply diffs (`apply-changes` / `pyosmium-up-to-date`) | 2.7 GB/min (measured when the 93 GiB file existed) | **~35 min**, ~186 GB I/O per update |

Disk: 264 GB free on `/dev/md2` of 436 GB. The planet (96 GB) fits and leaves
168 GB; a rewrite needs a second copy transiently, leaving ~72 GB at the peak.
The database is 2.3 GB.

## What the demand actually is

From `request_log`, over the ten days before the resolver was stopped: **286
requests, ~29/day** (216 way, 70 relation; 58.5 MB in total — 28 KB mean for a
way, 748 KB for a relation, largest 4.2 MB). From `update_log`: 132 dependencies
credited over the five days 2026-12-09 → 14.

So one batched `osmium getid -r` a day — ~15 minutes of scanning the planet —
would cover everything the API was being asked. Against 29 small HTTP requests a
day, that is a poor exchange; against no enrichment at all, it is the only one
available.

## What it would take

1. **The planet file.** Re-download it (~42 min): the previous copy was deleted
   with the old stack on 2026-12-06.
2. **A maintainer for it.** Apply accumulated minutely diffs in batches —
   `osmium apply-changes` rewrites the whole file, ~35 min. Hence a batch
   interval (the retired `overpass-radio` stack used 4 h; 6 h or daily are the
   sane choices). The diff files would have to be retained for the window (the
   worker currently deletes each after applying) or fetched again.
3. **The resolver.** Batch `enrichment_queue` keys into an osmium id file →
   `osmium getid -r planet.pbf -i ids` → turn the result into `DiffObject`s →
   feed the existing writer path. That is exactly what `resolve()` produced from
   `/full`.
4. **The lag problem.** Between batches the PBF is behind the diff stream: an
   object that changed after the PBF's sequence, or was created since, is stale
   or absent in it. The old design answered this with a `recent_object` store
   (every object seen in the diffs, kept longer than the batch interval) checked
   before the PBF — or update the planet to the head and resolve only queue
   entries at or below its sequence. Without one of these, a stale version can be
   written, and no later diff will correct it (the change arrived before the
   reference existed, so the diff was dropped).

## The other shape: re-extract rather than look up

`osmium tags-filter planet 'nwr/communication:amateur_radio*'` produces the full
closure — roots and every reference, ~50 MB — which is exactly what
[`06-bootstrap.md`](issues/06-bootstrap.md) loads. A periodic run (rewrite 35 min
+ filter ~79 min + a few minutes load) replaces the queue and resolver
altogether: the same 4-hourly cycle the `overpass-radio` stack ran. It avoids the
`recent_object` problem, because the extract *is* the closure as of its sequence.

## Verdict

Against the API as it was: worse in every dimension — 29 tiny requests became
96 GB of disk, a 35-minute rewrite per batch, a 15-minute scan per lookup, and
dependency resolution goes from minutes to hours.

Against nothing: this is the only sanctioned path left, and the only one that
can answer for objects last touched years ago. If the project continues to
enrich, it will be with a planet PBF, batched.

## What was built (2026-12-14)

The batched route is in service. It makes no OSM API call; its only outbound
traffic is the planet download and the minute replication feed.

- **`overpass_nextgen/planet.py`** — `lookup()` runs one `osmium getid -r` over
  the whole planet for every due queue key and returns each object with its
  closure, the same payload `/full` used to give. `resolve_pending()` feeds
  those closures through the existing `apply_diff(..., target=key)` writer path.
  `refresh()` brings the planet to the feed head with `osmium apply-changes`
  over the missing minute diffs and records the resulting sequence in a
  `<planet>.state` file; the sequence of a fresh planet is recovered from its
  header timestamp by binary search over the feed (`sequence_for`).
- **`overpass_nextgen/planetter.py`** — the job's entry point. It checks the
  queue first and exits in about a second when it is empty; otherwise it
  refreshes the planet, then drains the queue. `--no-refresh` and `--limit`
  exist for operators.
- **CronJob `overpass-next-planet`** in
  [`fleet/radio-overpass-next/workloads.yaml`](../fleet/radio-overpass-next/workloads.yaml)
  — every 6 hours at minute 23, `concurrencyPolicy: Forbid`. It mounts the full
  planet PVC (`overpass-next-planet`, 120Gi, retained) and the state PVC (for
  the diff scratch). The worker stays `WORKER_MODE=ingest`; its API resolver is
  not deployed.
- **The planet** is `planet-261207.osm.pbf` in the `overpass-next-planet` volume
  (`/var/lib/overpass-next/planet/planet.osm.pbf` on the node). Its header
  timestamp is 2026-12-07T01:00:02Z, which is sequence **7404196**. Downloading
  it is an operator step: `curl`, then verify the published MD5, then write the
  sibling `.ready` marker. Both the resolver and the refresher refuse a planet
  without that marker — a partial download has a valid header and would
  otherwise be rewritten as if it were whole.
- **Lag is closed two ways.** `refresh()` runs *before* the lookup, so the
  planet is at the feed head when it answers. And `resolve_pending()` only
  considers queue rows whose `first_seen` is at or below the planet's recorded
  sequence; a row queued by a later diff waits for the next refresh. If an
  object in the lookup is older than what the database already holds (the
  worker keeps ingesting during the ~15 minute scan), it is dropped rather than
  written back, and a queued root older than the queue's version is backed off
  instead of resolved. Together these replace the `recent_object` store the
  design above proposed.

The numbers hold: the planet is 96.3 GB, a refresh of a day's diffs is a
full-file rewrite, and a lookup is one scan. That is why the job runs every six
hours and only when a queue entry is due — the demand measured before the
refusal was ~29 lookups/day, so most runs will find an empty queue and exit.

### Measured on the first real run (2026-12-14)

Priming the freshly downloaded planet (`planet-261207`, sequence 7404196) to
the feed head 7414846 and resolving the one queued key (`way:98888746`, a
hiking-route dependency with 29 missing nodes):

| stage | result |
| --- | --- |
| fetch 10,650 minute diffs, 8 at a time | **5.5 min** (sequential was 45 min, and one TLS timeout killed a catch-up) |
| `osmium apply-changes` over 10,650 change files | **37 min** (13 GB XML → ~15 GiB libosmium buffers; 6 GiB OOM-killed, 16 GiB is the CronJob limit) |
| planet file after the rewrite | 100.5 GB (was 96.3 GB) |
| `osmium getid -r` over 100.5 GB for 1 key | **8.4 min** |
| outcome | queue drained; way v14 + 29 nodes written with geometry; `update_log.dependencies_fetched` credited to sequence 7414798 |

Lessons that went back into the code: the diff scratch is a named directory so a
failed run is resumed rather than re-fetched (v1.3.3); per-diff fetches retry a
transient error; `apply-changes` needs `-f pbf` and `--output-header` (v1.3.1);
the CronJob memory limit is 16 GiB, not 6 (manifest, 2026-12-14).

### Removed (2026-12-14, later the same day)

The owner directed the dependency source back to the OSM API, with request
spacing drawn randomly from 1 to 4 minutes. The planet PBF (100.5 GB), the
`overpass-next-planet` PVC and its PV, the CronJob and its Jobs were deleted;
the manifests no longer contain them. Recovery no longer depends on a local
planet: the API resolver is `WORKER_MODE=all` with the `api_slot` limiter.
