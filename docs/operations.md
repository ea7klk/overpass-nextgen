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
3. Rollback: during the soak, revert the IngressRoute to the `overpass` Service.
   That is the whole rollback.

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
