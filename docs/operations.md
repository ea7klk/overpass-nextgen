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
`enrichment_queue` through the OSM API. The Foundation declined read-only API
use on 2026-12-14; the project owner directed the resolver back on against that
refusal with request spacing drawn randomly from 1 to 4 minutes (60–240 s),
enforced globally by the `api_slot` row in the database. Every request goes to
`api.openstreetmap.org` with the identifying `User-Agent` and `Referer` and is
recorded in `request_log`. This is an owner decision, not a finding of
compliance — see `policy-compliance.md` §3.

### Health

```
replication_state.sequence        last applied
upstream state.txt                current upstream
lag = upstream - sequence
SELECT count(*) FROM enrichment_queue   queued roots
SELECT count(*) FROM held_root          held roots
```

`enrichment_queue` drains one queued key at a time, at a random 60–240 second
gap between API requests. With a normal demand of a few keys a day the queue is
empty most of the time; a backlog drains at roughly 15–60 requests an hour by
design. A queue that never shrinks while the worker is alive means resolution
is failing — look at the worker log, `enrichment_queue.last_error` and
`/queue`.

### Enrichment spacing

Requests to the OSM API are spaced by a random draw from [60, 240] seconds,
recorded globally in the `api_slot` table so a second worker or a manual script
cannot undercut the one-minute minimum. The window was chosen by the owner on
2026-12-14 to replace the earlier fixed 10-second floor; `config.py` rejects a
minimum below 60 s or a maximum above 240 s. The limiter is tested for the
bounds, for variation between draws, and for no credit banking after idle.

There is no local planet PBF any more: the planet resolver built on
2026-12-14 was decommissioned the same day, its file, PVC and PV deleted, and
the `overpass-next-planet` CronJob removed from the manifests. `planet.py` and
`planetter.py` remain in the repository as the documented fallback, but nothing
schedules them and there is no planet to point them at.

To inspect or change the next slot:

```sh
psql "$DATABASE_URL" -tAc "SELECT next_at FROM api_slot WHERE id = 1"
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
- **fetched** — how many were retrieved from the OSM API (or, during the
  brief 2026-12-14 planet-PBF fallback, from the planet).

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

Four read-only HTML pages, each with a JSON twin. Scripting is optional
everywhere except the growth graph's zoom:

| Page | Answers |
|---|---|
| `/dashboard` | how much OSM API traffic this has made, and whether the 60-second minimum gap holds |
| `/updates` | what the minutely feed delivered, how much of it touched the dataset, and what each of those updates cost |
| `/queue` | what is waiting to be looked up, what is backing off, what is held |
| `/database` | how large the dataset is, split into entities and their dependencies, with a growth graph from first population |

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
2. A root held forever means a reference that never resolves. Check the id is
   real:

   ```sh
   curl -s -o /dev/null -w '%{http_code}\n' \
     -H 'User-Agent: overpass-nextgen/1.0 (ops check)' \
     https://api.openstreetmap.org/api/0.6/node/<id>
   ```

   `404` means it is genuinely gone and the reference should be dropped.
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

### Enrichment (OSM API) failing

The worker log and `request_log` show what the API answered.

1. `kubectl -n radio-overpass-next logs deploy/overpass-next-worker --tail=100`.
2. **`HTTP 429` or 5xx** — the client backs off, honouring `Retry-After`; check
   `/dashboard` volume first. OSM publishes no numeric limit, so a 429 means
   the service is under load — do not add connections.
3. **Queue rows with growing `attempts`** — read `enrichment_queue.last_error`:
   a 404 means the object is genuinely gone and is backed off; a network error
   is retried.
4. **`WORKER_MODE`** must be `all` for enrichment; `ingest` applies diffs only.
5. **No requests at all with a non-empty queue** — check the `api_slot` next
   time and that `request_interval_min_seconds` / `_max_seconds` are configured.

Do **not** point the resolver at a public Overpass instance. Measured: 502 at
capacity, repeatedly, and its own operators direct automated users elsewhere.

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
| point the resolver at public Overpass | unreliable, and its operators ask automation not to |
| set the API request interval below one minute or above four, or make it fixed instead of random | the owner's constraint (2026-12-14) is a random gap in [60, 240] s; the limiter and config validation enforce it |
| record that OSMF approved the API use | the Foundation declined on 2026-12-14; continued use is an owner decision, not compliance |
| strip the `User-Agent` or `Referer` from resolver requests | both are explicit policy requirements |
| bypass `DatabaseLimiter` in a new caller (e.g. a script using `ApiClient` with its own limiter) | the floor is only global because the slot is shared; a private limiter halves it, which is how 0.3 s gaps got into the log |
| re-enable the old rebuild CronJob | it rebuilds uncompressed and rewrites over the new database |
| delete an extract while a bootstrap is still running | the Job reads it from the claim mid-run |
| treat a PVC's requested size as a limit | `local-path` enforces nothing; watch `df` on `/dev/md2` |
| fix this namespace with `kubectl` and expect it to stay | drift correction is enabled but does not revert manual edits here (measured 2026-12-09); the fix silently disappears on the next Git-driven change. Commit it instead |
| `kubectl scale` the worker for a bootstrap | the next bundle change re-applies `replicas` and starts the worker mid-load; commit `replicas: 0` |
