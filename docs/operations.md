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
`kustomization.yaml` — a routine `kubectl apply -k` must not recreate it. To use
it, put the extract at `source.osm.pbf` in the `overpass-next-state` volume and
apply the Job by name:

```sh
kubectl -n radio-overpass-next scale deploy/overpass-next-worker --replicas=0
# copy the extract into the claim, e.g. from a helper pod
kubectl apply -f fleet/radio-overpass-next/bootstrap-job.yaml
kubectl -n radio-overpass-next scale deploy/overpass-next-worker --replicas=1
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

Then start the worker. It replays the diffs after the snapshot's sequence up to
upstream head.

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

## Routine operation

Nothing to do. The worker fetches each minute diff, enriches if needed, writes in
one transaction, and advances the cursor.

### Health

```
replication_state.sequence        last applied
upstream state.txt                current upstream
lag = upstream - sequence
SELECT count(*) FROM enrichment_queue   queued roots
SELECT count(*) FROM held_root          held roots
```

`enrichment_queue` drains at roughly one root per 10 seconds by design. A few
queued roots is normal; a queue that grows for hours is not.

### Pages

Three read-only HTML pages, no JavaScript, each with a JSON twin:

| Page | Answers |
|---|---|
| `/dashboard` | how much OSM API traffic this has made, and whether the 10-second floor holds |
| `/queue` | what is waiting to be looked up, what is backing off, what is held |
| `/database` | how large the dataset is, split into entities and their dependencies |

The query surface is documented, with its measured agreement against a real
Overpass instance, in `docs/shim-compliance.md`.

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

`/api/usage.json`, `/api/queue.json` and `/api/database.json` return the same
data. The database counts are exact, so the page costs about a second over six
million rows; it is a look-at-it-occasionally page, not a polling target.

- **lag < 5 min** — normal.
- **lag growing, worker alive** — enrichment is stuck. Check `held_root` and API
  reachability.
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

### Enrichment failing for everything

```sh
curl -s -o /dev/null -w '%{http_code}\n' \
  -H 'User-Agent: overpass-nextgen/1.0 (ops check)' \
  https://api.openstreetmap.org/api/0.6/node/1
```

`429` means back off — the worker already does. Confirm it is not exceeding 2
concurrent connections.

Do **not** point the resolver at a public Overpass instance. Measured: 502 at
capacity, repeatedly, and its own operators direct automated users elsewhere.

If the failures are `429`, check the volume log first. OSM publishes no numeric
rate limit, so a 429 means you are affecting someone else's service level —
back off, do not add connections. See `policy-compliance.md` §2.

The resolver already spaces requests by at least 10 seconds and caps concurrency
at 2. If that is not enough, the answer is to stop and ask the OWG — not to widen
either limit.

### Disk pressure

Steady state is ~2.3 GB for the database and ~57 MB for replica state; there is
no planet PBF any more. Growth means something is wrong:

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
| begin the first production enrichment run before sending the OWG email | the policy asks for prior discussion; the decision to proceed does not substitute for it |
| strip the `User-Agent` or `Referer` from resolver requests | both are explicit policy requirements |
| lower the 10-second request interval to "go faster" | it is the main mitigation for an already-unsanctioned use |
| bypass `DatabaseLimiter` in a new caller (e.g. a script using `ApiClient` with its own limiter) | the floor is only global because the slot is shared; a private limiter halves it, which is how 0.3 s gaps got into the log |
| re-enable the old rebuild CronJob | it rebuilds uncompressed and rewrites over the new database |
| delete an extract while a bootstrap is still running | the Job reads it from the claim mid-run |
| treat a PVC's requested size as a limit | `local-path` enforces nothing; watch `df` on `/dev/md2` |
