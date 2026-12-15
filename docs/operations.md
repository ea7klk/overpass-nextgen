# Operations

## Bootstrap

This is the **recovery** path. It was run once, against a 94 GiB planet snapshot
in December 2026; that snapshot has since been deleted. Everything below assumes
you have obtained an extract — a planet file or a regional one — and that the
worker is stopped.

The database has to be empty, or you must pass `--force`. `--force` clears the
seven data tables and reloads in one transaction; a failed run rolls back and
leaves the previous dataset intact.

### Preconditions

```
an extract with a replication sequence in its header
  (a raw dump carries only a timestamp, and is refused)
a PostGIS database with schema.sql applied — apply_schema does this on start
the worker scaled to 0
```

### Procedure

```sh
PBF=/path/to/your/planet-or-region.osm.pbf

python3 -m overpass_nextgen.bootstrap \
  --database-url "$DATABASE_URL" \
  --pbf "$PBF" \
  --force            # omit only when the database is genuinely empty
```

The command filters the extract to `nwr/communication:amateur_radio*`, converts
to XML, loads in dependency order (nodes → ways → way_node → relations →
members), builds way geometry and relation centres, and writes
`replication_state` from the extract's own header. Two `osmium` calls do the
filtering and conversion; nothing needs to be pre-filtered by hand.

A second run without `--force` exits 0 and reports `already_bootstrapped` rather
than failing, so a Job re-applied by hand does not crashloop.

### In the cluster

`fleet/radio-overpass-next/bootstrap-job.yaml` is deliberately absent from
`kustomization.yaml`, so neither a routine Fleet sync nor a by-hand
`kubectl apply -k` recreates it. To use it, put the extract at
`source.osm.pbf` in the `overpass-next-state` volume and apply the Job by name:

**Stop the worker through Git, not with `kubectl scale`.** Fleet owns the
Deployment now, and any bundle change re-applies its `replicas`, so a scaled-down
worker would come back up mid-bootstrap — writing diffs into a database that is
being loaded — the moment an unrelated commit lands. Set `replicas: 0` on
`overpass-next-worker` in `fleet/radio-overpass-next/workloads.yaml`, commit, and
wait for the pod to go.

```sh
# replicas: 0 committed for overpass-next-worker, Fleet synced, pod gone
# copy the extract into the claim, e.g. from a helper pod
kubectl apply -f fleet/radio-overpass-next/bootstrap-job.yaml
# after the Job completes, commit replicas: 1 again and let Fleet apply it
```

The Job does **not** pass `--force`, so against a non-empty database it exits 0
having changed nothing. That is the right default — a wipe should be typed — but
it means the procedure above is only correct for a genuinely empty database. For
recovery, add `--force` to the Job's command list before creating it, and delete
and recreate the Job if it already exists: a Job's pod template is immutable.

The claim requests 5 GiB and a planet file is 94 GB. **That is not a limit.**
`local-path` provisions a directory on the node's root filesystem and the
requested size is not enforced by any quota — measured 2026-12-06, a 1 GiB claim
accepted a 2.0 GB file. The real constraint is free space on `/dev/md2`. Delete
the extract afterwards.

Then let Fleet start the worker, as above. It replays the diffs after the
snapshot's sequence up to upstream head.

### Expected outcome

```
database size                ~1.19 GB
ways with complete geometry  153,802 / 153,802   (100%)
relations with centre          6,518 / 6,542
retained roots                 4,153 nodes, 3,635 ways, 6,126 relations
```

The 24 relations without a centre have nested-relation members. They are
correct-by-absence until the second resolution pass reaches them; they are not a
bootstrap failure.

### Verify

```sh
psql "$DATABASE_URL" -c "SELECT pg_size_pretty(pg_database_size(current_database()));"
psql "$DATABASE_URL" -c "SELECT count(*) FROM osm_way WHERE retained AND geom IS NULL;"
psql "$DATABASE_URL" -c "SELECT count(*) FROM osm_way WHERE geom IS NOT NULL AND ST_NPoints(geom) <> node_count;"
psql "$DATABASE_URL" -c "SELECT sequence, timestamp FROM replication_state;"
```

All three counts must be 0.

## How this is deployed

Fleet owns the namespace. The GitRepo is `ea7klk/overpass-nextgen`, registered as
`overpass-nextgen` in the `ea7klk` Fleet workspace from
`spainip/infra/fleet/overpass-nextgen-gitrepo.yaml`, applying
`fleet/radio-overpass-next`.

Until 2026-12-09 this stack was applied by hand with `kubectl apply -k`, which
is exactly the shape the previous Overpass instance had before it became
unrecoverable. Adoption was a metadata takeover, not a redeploy: the manifests
were diffed against the live cluster first, and afterwards both PVCs had the same
volume names and creation timestamps and every pod the same `startTime` and
restart count. What makes it possible is `helm.takeOwnership: true` in
`fleet.yaml` — without it Helm refuses to install over objects it did not create.

Two claims carry `helm.sh/resource-policy: keep`, so removing one from the bundle
cannot take the database with it. `overpass-next-postgis` sits on a `Retain` PV:
the bytes would survive, but the StatefulSet would provision a fresh empty volume
from the same class and come up with no schema — data present, service wrong.
`overpass-next-state` sits on a `Delete` PV, so the cursor and diff cache would go
outright.

### What Fleet does and does not do here

Measured on 2026-12-09, Fleet v0.16.2:

- **Git changes deploy.** An annotation added to the IngressRoute in Git appeared
  on the live object within one poll interval; removing it in a later commit
  removed it again.
- **Manual edits are not reverted.** `correctDrift.enabled: true` is set on this
  GitRepo, as on every other one in the workspace, but it did not roll back a
  label added to a Deployment or a key added to this ConfigMap in over ten
  minutes, nor after a forced resync. The same probe on `hamradiomap` — a bundle
  Fleet deployed from scratch, never adopted — was not reverted either, so this
  is a property of the installation, not of the adoption.

The practical consequence: Git is the source of truth for what gets *applied*,
not a guarantee that the cluster keeps matching it. A change made with `kubectl`
survives until the next Git-driven change to that bundle, and then stops
surviving silently. Do not rely on drift correction to clean up after a manual
fix; record it in Git or expect to lose it.

## Routine operation

Nothing to do. The worker fetches each minute diff, writes in one transaction,
and advances the cursor.

The worker runs `WORKER_MODE=all`: it applies minutely diffs and drains
`enrichment_queue` through the public Overpass instance
`https://overpass.openstreetmap.fr/api/interpreter`. Every request carries the
identifying `User-Agent`, a `Referer`, and the `contact` query parameter the
instance asks for; every attempt — success, retry, 429, timeout — is recorded in
`overpass_request_log` and shown on `/dashboard`. The OSM API is no longer
contacted; its history stays in `request_log` for `/usage-old`.

Every lookup is for **one queued key** and asks only for that object plus its
direct members (way→nodes; relation→direct members, not the nodes of member
ways). Missing members are queued for their own requests. Each target is
applied in its own transaction.

### Health

```
replication_state.sequence        last applied
upstream state.txt                current upstream
lag = upstream - sequence
SELECT count(*) FROM enrichment_queue   queued roots
SELECT count(*) FROM held_root          held roots
```

`enrichment_queue` drains one queued key at a time. Successful requests are
separated by a random 60–240 second gap; a failed request is retried after
15 s doubling with ±10 s jitter (the first retry can be as early as 5 s). With
one-level queries a relation's member ways each take their own request, so a
large relation can keep the queue busy for hours; that is by design. Retries
put `next_try_at` in the future and are visible on `/queue`.

### Enrichment: Overpass instance, spacing and retries

**Instance.** The default is `https://overpass.openstreetmap.fr/api/interpreter`
(OpenStreetMap France, EU, global data, ~1 minute replication lag). It was
selected on 2026-12-15 after probing the EU candidates; the comparison and each
instance's terms are in `policy-compliance.md` §9. It is a free, best-effort
public service: no guarantee of service, and it rate-limits bursts — send one
request at a time, no faster than the rules below.

**Terms of use exercised.** Every request is a POST to `/api/interpreter` with
`data=<Overpass QL>`, `User-Agent` naming this application and a contact
address (`overpass_user_agent`), `Referer` set to the project URL
(`overpass_referer`), and `contact=ea7klk@ea7klk.es` on the URL as the French
instance asks for mechanical clients. Nothing here should be removed or
impersonated. The current instance's older policy asks for under 1,000
queries/day per project; our demand is a few dozen a day.

**Spacing between successful requests.** After any valid Overpass answer,
`DatabaseLimiter.note_success()` moves `api_slot.next_at` to at least
`now + random(60, 240)` seconds (previously the same 1–4 minute window). Before
sending, the worker asks `ready()`; if the slot is in the future it waits for
the next loop pass. A failed request does not advance the slot, which is what
allows the first retry to happen at 5 s.

**Retries.** `overpass_nextgen/backoff.py` computes the delay after the n-th
consecutive failure as `min(15 * 2^(n-1), 900)` seconds ± 10 s random jitter.
That is 15 (5–25), 30 (20–40), 60 (50–70), 120 … capped at 900 s. A longer
`Retry-After` from a 429 wins. `attempts` counts consecutive transport
failures; a valid answer resets it to zero. A target that arrived but still
lacks members is *not* a transport retry: it is requeued with `attempts = 0`
and waits a normal gap so its newly queued children can be fetched first.

**One at a time.** `SingleFlight` takes a PostgreSQL advisory lock
(`pg_try_advisory_lock`) for the duration of each HTTP request. Two workers, or
a manual run, cannot have two requests in flight simultaneously. The lock is
released automatically if the connection dies.

**Queue attribution.** Dependencies discovered while resolving a parent are
enqueued with the parent's `first_seen` sequence, so when they are eventually
dequeued the fetch credit lands on the update that started the chain. Each
target's apply is one transaction (`apply_diff(..., target=key)`); one target
failing does not roll back another.

**Local planet fallback.** There is no planet PBF any more: the resolver built
on 2026-12-14 was deleted the same day, file, PVC, PV and `overpass-next-planet`
CronJob included. `planet.py` and `planetter.py` remain in the repository as
unscheduled fallback code.

To inspect or change the next slot:

```sh
psql "$DATABASE_URL" -tAc "SELECT now(), next_at FROM api_slot WHERE id = 1"
```

### Nightly database compaction

A CronJob `overpass-next-compact` runs at **03:17 UTC** (`17 3 * * *`) in the
worker image:

```sh
python -m overpass_nextgen.compact --config /etc/nextgen/nextgen.json
```

It executes `VACUUM (FULL, ANALYZE)` on the database via an autocommit
connection. `VACUUM FULL` rewrites each table to a fresh file, returning dead
space left by deletes and updates; it takes an exclusive lock per table, which
is why it runs in the quiet hours and never in the worker loop. The outcome
(ran_at, duration, size before/after, ok, error) goes to `maintenance_log` and
a `database_sample` with source `compact` so the growth graph shows the drop;
the latest result is shown on `/database`.

Run it by hand when needed:

```sh
kubectl -n radio-overpass-next create job compact-manual --from=cronjob/overpass-next-compact
kubectl -n radio-overpass-next logs -f job/compact-manual
```

### The update log

`update_log` holds one row per applied minutely diff — around 1,440 a day, tens
of MB a year, which is under a tenth of a percent of the dataset it describes.
It exists because neither `replication_state` (one row, where the cursor is now)
nor `request_log` (outbound API calls only) can answer "what has this service
been doing".

Per row: the diff's sequence and the timestamp OSM published it (`observed_at`,
not when we applied it — after an outage the backlog belongs to the past), counts
of new and updated entities and dependencies, and three numbers about the
dependencies the diff's entities needed:

- **identified** — distinct references of those entities, excluding references
  that are themselves entities in the same update;
- **already held** — how many of those the database had at that moment;
- **fetched** — how many were retrieved from the public Overpass instance.
  Dependency fetches launched by another lookup inherit the original update's
  `first_seen`, so the cost stays on the update that first needed the object.

`fetched` is the only column written twice. The apply seeds it with whatever it
resolved inline, and the worker increments it as the queue drains, credited to
the update that first needed the object (`enrichment_queue.first_seen`).
A re-apply of the same sequence keeps the larger value, so a retry cannot erase
minutes of attribution. The invariant is
`identified = already held + fetched + still queued`, which is why the number on
the page can still grow for a recent update.

Every diff gets a row, including ones that touched nothing we hold: they are the
denominator for the period table. Only diffs that added a radio-tagged entity or
changed a stored row appear in the list below it.

A `bootstrap --force` does not clear this table. Replaying sequences then
refreshes the existing rows through `ON CONFLICT (sequence)` rather than
duplicating them, so the history stays one row per sequence across a rebuild —
which is the property that makes it usable as a record.

### The growth graph

`database_sample` holds one row per size measurement: `pg_database_size` plus a
count over the three object tables — one size lookup and one count, measured at
199 ms on the live database. Cheap for a worker, too expensive to run on every
page view, so it is sampled rather than computed:

| source | when | throttle |
| --- | --- | --- |
| `bootstrap` | once, at the end of a load | none — there is one per database |
| `worker` | every pass of the main loop | 300 s |
| `page` | whenever `/database` or `/api/growth.json` is read | 600 s |

The throttle is applied by the same statement that inserts, so a caller in a
tight loop costs one index probe per pass rather than a sample. Sampling from
the page as well as the worker keeps the graph alive while the worker is stopped
— during a bootstrap, or between a merge and a rollout — and makes each page view
a second pair of eyes on the size.

**The first point is backfilled, not sampled.** The database was populated on
2026-12-04, four days before this table existed. Its anchor row takes the
timestamp from the PostgreSQL data directory's creation (`pgdata/PG_VERSION`,
2026-12-04T13:12:41Z) and the size and object count from the measured bootstrap in
`measurements.md` §11 — 1,192 MB after VACUUM, 5,266,118 nodes + 153,802 ways +
6,542 relations. Anything before that date is not recorded and cannot be
recovered.

Consequence for reading the graph: between two samples the line is a straight
join, not a measurement. A line from the bootstrap to today is an average slope
over days in which the worker replayed a backlog and then settled; it is not the
shape of that growth. The graph becomes a description of behaviour only once
there is a sample every few minutes, which is from 2026-12-09 onward.

The chart is a server-rendered SVG, so it draws with scripting off. Zoom is
client-side only: the page embeds the same points as JSON and a small inline
script re-projects them for a drag-selected or wheel-zoomed window, rescaling the
vertical axis to the window so a quiet week is visible without flattening the
growth around it. Nothing is fetched, and the range links (`?range=7d`) work
without the script.

### Pages

Five read-only HTML pages, each with a JSON twin. Scripting is optional
everywhere except the growth graph's zoom:

| Page | Answers |
|---|---|
| `/dashboard` | how much traffic the Overpass resolver has made, retries, outcomes, and whether the 60-second minimum gap between successful requests holds |
| `/usage-old` | the historical OSM API requests (`request_log`), kept as the record of the 2026-12-04 → 2026-12-14 period |
| `/updates` | what the minutely feed delivered, how much of it touched the dataset, and what each of those updates cost |
| `/queue` | what is waiting to be looked up, what is backing off, what is held |
| `/database` | how large the dataset is, split into entities and dependencies, growth graph, and the last nightly compaction |

The query surface is documented, with its measured agreement against a real
Overpass instance, in `docs/shim-compliance.md`.

All four declare `/favicon.ico`, which the shim serves from
`overpass_nextgen/shim/static/`. The file is the OpenStreetMap logo, used
unchanged by the operator's decision; `static/PROVENANCE.txt` records its source
and checksum, and the OpenStreetMap Foundation holds the trademark. A test fails
if the file changes without that record being updated. To use a different icon,
replace the file — nothing else references it.


### The maps

The shim serves two deployments, both outside this repository and both in the
`ea7klk` Fleet workspace:

| host | repo | reads |
|---|---|---|
| `potamap.ea7klk.es` | `ea7klk/OSM-POTA-Map` (v2.0.0+) | `/api/geojson` |
| `hamradiomap.ea7klk.es` | `ea7klk/hamradiomap` (v2.0.0+) | `/api/geojson` |

Both read the GeoJSON endpoint, and both derive it from a single configured
`overpassUrl` by replacing `/interpreter` with `/geojson`, so a map cannot be
pointed at one host for configuration and another for data.

Two instances of these maps were once deployed from this repository (at
`pota.` and `hrm.`) to prove the shim worked before the canonical hosts moved.
They were removed on 2026-12-06 once the canonical hosts had served from the
shim for a day — see `docs/issues/08-deployment-and-cutover.md`. Their
manifests are gone from `fleet/`, so re-adding a GitRepo that points at those
paths would fail rather than quietly redeploy them.

Consequences worth knowing before diagnosing a map problem:

- **CORS is open, the maps' CSP is not.** The shim sends
  `Access-Control-Allow-Origin: *` (`overpass_nextgen/shim/api.py`), so it needs
  no configuration when a new front end appears. What does need changing is the
  `Content-Security-Policy` in the new front end's own nginx: without the shim's
  origin in `connect-src`, the browser blocks every query and the shim log stays
  silent. That is exactly how hamradiomap failed its first cutover.
- **The shim is not versioned with the maps.** A change to the query surface
  breaks the maps without touching this repository; `docs/shim-compliance.md`
  records what they actually send and the measured agreement.

`/api/usage.json`, `/api/updates.json`, `/api/queue.json` and
`/api/database.json` return the same
data. The database counts are exact, so the page costs about a second over six
million rows; it is a look-at-it-occasionally page, not a polling target.

- **lag < 5 min** — normal.
- **lag growing, worker alive** — the worker is not applying diffs. Check its
  logs and the feed.
- **worker dead** — restart. It resumes from `replication_state.sequence`; the
  transaction guarantees no partial state.

```sh
curl -s https://planet.openstreetmap.org/replication/minute/state.txt | grep sequenceNumber
psql "$DATABASE_URL" -tAc "SELECT sequence FROM replication_state"
psql "$DATABASE_URL" -tAc "SELECT count(*), min(since) FROM held_root"
```

## Runbook


### Worker not advancing

1. `SELECT * FROM held_root ORDER BY since LIMIT 5;`
2. A root held forever means a reference that never resolves. Check the id with
   a single manual Overpass query (space it out — the same courtesy rules
   apply):

   ```sh
   curl -sS -X POST \
     -H 'User-Agent: overpass-nextgen/1.5 (ops check; ea7klk@ea7klk.es)' \
     -H 'Referer: https://github.com/ea7klk/overpass-nextgen' \
     --data-urlencode 'data=[out:xml];node(id:<id>);out meta;' \
     'https://overpass.openstreetmap.fr/api/interpreter?contact=ea7klk%40ea7klk.es'
   ```

   An empty `<osm/>` means it is genuinely gone (or the instance lags); a
   missing member node normally appears as a queued `node:<id>` in
   `enrichment_queue`. Do not batch these checks.
3. **Do not edit `replication_state.sequence` by hand.** It is the only record of
   what has been applied, and moving it forward silently skips data.

### Database looks wrong for a bbox

1. Check `osm_way WHERE retained AND geom IS NULL` — held ways are invisible by
   design.
2. Check propagation ran (§8 of design). A stale way after a node move means it
   did not.
3. Rollback: there is no longer a previous instance to revert to. The old
   Overpass stack and its planet PBF were deleted on 2026-12-06, so the map data
   now has one source. A bad shim release is rolled back by re-pinning its image:

   ```sh
   kubectl -n radio-overpass-next set image deploy/overpass-next-shim \
     shim=ghcr.io/ea7klk/overpass-nextgen-shim:<previous-version>
   ```

   Data damage is the other case, and is not solved by an image tag: the cursor
   in `replication_state` says what has been applied, so recovery means
   re-bootstrapping from a planet PBF.

### Enrichment (Overpass) failing

The worker log and `/dashboard` (`overpass_request_log`) show what the
instance answered.

1. `kubectl -n radio-overpass-next logs deploy/overpass-next-worker --tail=100`.
2. **`http_429`** — the instance is rate-limiting. The client honours
   `Retry-After` and backs off exponentially; do not raise the request rate or
   run a second worker. Check `overpass_request_log` for a burst.
3. **`http_5xx` / `timeout` / `network`** — retried on the 15 s doubling
   schedule; read `enrichment_queue.next_try_at` and `last_error`.
4. **`empty`** — Overpass returned a valid empty `<osm/>` for a queued object.
   It may be deleted upstream or the instance is lagging; it is retried with
   the same exponential schedule.
5. **`stale version`** — the instance has not caught up with the queued or
   stored version yet; it is retried later, never written backwards.
6. **Queue grows after a relation** — one-level resolution queues each member
   way (and nested relation) separately. That is expected; watch `/queue`.
7. **No requests with a non-empty queue** — `WORKER_MODE` must be `all`;
   `api_slot.next_at` must have arrived; the `SingleFlight` advisory lock must
   not be held by another process.

If the chosen instance is unavailable for a long time, switch the
`overpass_base_url` in the ConfigMap to another instance after reading its
terms (see `policy-compliance.md` §9). Do not use the OSM editing API.

### Disk pressure

Steady state is ~2.3 GB for the database and ~57 MB for replica state. There
is no planet PBF: the 96 GB fallback planet and its claim were deleted on
2026-12-14. Growth beyond that means something is wrong:

- an extract left in `overpass-next-state` after a bootstrap — delete it, it is
  tens of GB of something reproducible.
- `osm_node` growing without bound — orphan collection is not running.
- WAL growing — a long transaction is open.

Requested volume sizes in the manifests are labels, not limits: `local-path` and
`retained-local-path` are host directories with no quota, so a 20 GiB claim will
happily hold more than 20 GiB. Watch `df` on `/dev/md2`, not the claim.

### Recovery

Manual only, never scheduled.

- **schema corrupt** → download an extract, `bootstrap --force`, then let the
  worker replay. There is no local snapshot to fall back on, so this begins with
  a download of tens of GB.
- **cursor lost** → re-anchor from the diff you can prove was applied. Replaying
  is safe for create/modify; skipping is what loses data.
- **shim image bad** → re-pin the previous tag; see the runbook above.

## What must never be done

| action | why |
| --- | --- |
| edit `replication_state.sequence` by hand | skips diffs that are never re-served |
| write a retained object with unresolved refs | geometry that is wrong and undetectable |
| drop the `way_geom_complete` CHECK to make a write pass | removes the only structural guarantee |
| send a second Overpass request concurrently | `SingleFlight` advisory lock is the promise of one at a time; bypassing it risks bans and is how 0.3 s gaps once appeared |
| make successful requests closer than 60 s or further than 240 s, or fixed instead of random | the owner's constraint (2026-12-15) is a random 1–4 minute gap; `api_slot` + validation enforce it |
| batch several queued keys or cascade more than one dependency level into one query | owner's rule to avoid Overpass overload; `build_query` is one id, direct members only |
| strip `User-Agent`, `Referer` or `contact` from Overpass requests | required by instance terms of use; see `policy-compliance.md` §9 |
| run the compaction job in the worker loop | `VACUUM FULL` takes exclusive table locks; it runs as the 03:17 UTC CronJob |
| use the OSM editing API again | the OSMF declined read-only API use on 2026-12-14; the resolver now uses Overpass |
| re-enable the old rebuild CronJob | it rebuilds uncompressed and rewrites over the new database |
| delete an extract while a bootstrap is still running | the Job reads it from the claim mid-run |
| treat a PVC's requested size as a limit | `local-path` enforces nothing; watch `df` on `/dev/md2` |
| fix this namespace with `kubectl` and expect it to stay | drift correction is enabled but does not revert manual edits here (measured 2026-12-09); the fix silently disappears on the next Git-driven change. Commit it instead |
| `kubectl scale` the worker for a bootstrap | the next bundle change re-applies `replicas` and starts the worker mid-load; commit `replicas: 0` |
