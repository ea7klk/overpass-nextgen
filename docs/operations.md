# Operations

## Bootstrap

Run once. Measured at a few minutes end to end.

### Preconditions

```
planet PBF at /srv/overpass-radio/planet/planet.osm.pbf
  sequence 7399363, timestamp 2026-12-03T14:58:39Z, 94 GiB, no history
an empty PostGIS database with schema.sql applied
the old overpass-radio-replication CronJob SUSPENDED
```

### Procedure

```sh
PBF=/srv/overpass-radio/planet/planet.osm.pbf

# 1. extract the filtered subset, keeping referenced objects
osmium tags-filter "$PBF" 'nwr/communication:amateur_radio*' \
  -o /tmp/filtered.osm.pbf --progress --overwrite

# 2. load into the schema (nodes -> ways -> way_node -> relations -> members)
python3 -m overpass_nextgen.bootstrap --pbf "$PBF" --filtered /tmp/filtered.osm.pbf

# 3. it writes replication_state = (7399363, 2026-12-03T14:58:39Z)
```

Then start the worker. It replays 7399364 → upstream head.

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

Steady state is ~1.2 GB plus the 94 GB PBF. Growth means something is wrong:

- PBF present — expected, it is kept by decision.
- `osm_node` growing without bound — orphan collection is not running.
- WAL growing — a long transaction is open.

### Recovery

Manual only, never scheduled.

- **schema corrupt** → drop and re-bootstrap, then let the worker replay. The PBF
  is kept precisely so this does not need a re-download.
- **cursor lost** → re-anchor from the diff you can prove was applied. Replaying
  is safe for create/modify; skipping is what loses data.
- **PBF missing** → re-download the dump, advance it with `pyosmium-up-to-date`,
  bootstrap.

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
| delete the planet PBF before the soak completes | removes the only independent recovery source |
