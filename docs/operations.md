# Operations

## Bootstrap

Run once. Takes ~10-20 minutes, of which ~92 s is the database import.

### Preconditions

```
planet PBF at /srv/overpass-radio/planet/planet.osm.pbf
  sequence 7399363, timestamp 2026-12-03T14:58:39Z, 94 GiB, no history
target slot empty  (db/<slot>/ contains no nodes.map)
the old rebuild CronJob SUSPENDED
```

### Procedure

```sh
SLOT=blue
DB=/srv/overpass-radio/db/$SLOT
PBF=/srv/overpass-radio/planet/planet.osm.pbf

# 1. mark the slot as under construction so the API pod leaves it alone
printf '%s\n' "$SLOT" > /srv/overpass-radio/state/building-slot

# 2. extract the filtered subset, keeping referenced objects
osmium tags-filter "$PBF" 'nwr/communication:amateur_radio*' \
  -o /tmp/filtered.osm.pbf --progress --overwrite
osmium cat /tmp/filtered.osm.pbf -o /tmp/filtered.osm --overwrite

# 3. import, compressed, with a data version
update_database --db-dir="$DB" --meta=no \
  --map-compression-method=lz4 \
  --version=2026-12-03T14:58:39Z < /tmp/filtered.osm

# 4. seed the cursor at the PBF sequence
printf '%s\n' 7399363 > /srv/overpass-radio/state/cursor

# 5. release the slot
rm -f /srv/overpass-radio/state/building-slot
printf '%s\n' "$SLOT" > /srv/overpass-radio/state/ready-slot

# 6. clean up the intermediate XML (1.2 GB)
rm -f /tmp/filtered.osm /tmp/filtered.osm.pbf
```

Then start the enrich worker. It replays diffs 7399364 → upstream head. At ~1,228
diffs and roughly 0.5-1 s per diff this is **10-20 minutes**, dominated by
fetching; most diffs contain no radio object and cost one small download.

### Verify

```sh
# size should be ~4 GB, not ~30 GB
du -sh "$DB"

# cursor and active slot agree
cat /srv/overpass-radio/state/cursor
cat /srv/overpass-radio/state/active-slot

# completeness (design §4)
psql-less check: query the slot for a known bbox and compare against the
previous database's answer
```

## Routine operation

Nothing to do. The worker runs continuously:

- fetches each minute diff;
- applies it, or enriches and then applies;
- writes `state/cursor` after a verified apply.

### Health

```
state/cursor            last applied sequence
upstream state.txt      current upstream sequence
lag = upstream - cursor
```

- **lag < 5 minutes** — normal.
- **lag growing slowly** — the feed is behind; normal during busy periods.
- **lag growing steadily, worker alive** — enrichment is stuck. Check the OSM API
  is reachable and the pending queue is draining.
- **worker dead** — restart it. It resumes from `state/cursor`; no data is lost.

```sh
# one-line health
awk -F= '/sequenceNumber/{print "upstream", $2}' <(curl -s https://planet.openstreetmap.org/replication/minute/state.txt)
cat /srv/overpass-radio/state/cursor
```

## Runbook

### Worker not advancing

1. Check `state/pending/` for a file that keeps failing.
2. If the pending file's root has a reference that never resolves, that root is
   held by design (design §4). Confirm the reference id is real:
   `curl -s -o /dev/null -w '%{http_code}' https://api.openstreetmap.org/api/0.6/node/<id>`
   — `404` means it is genuinely gone and the reference should be dropped.
3. Do **not** hand-edit the cursor. It is the only record of what has been
   applied, and moving it forward silently skips data.

### Database looks wrong for a bbox

1. Check completeness: count roots that should exist and compare against a query.
2. Check whether a recent node move propagated (§7 of design). If a way is stale,
   the propagation step is not running.
3. Rollback: the previous slot is intact during a blue/green maintenance window.
   Revert `active-slot`.

### Enrichment failing for everything

The OSM API is unreachable or rate-limiting.

```sh
curl -s -o /dev/null -w '%{http_code}\n' \
  -H 'User-Agent: overpass-nextgen/1.0 (ops check)' \
  https://api.openstreetmap.org/api/0.6/node/1
```

Expect `200` (node 1 exists as a placeholder) or `404`. A `429` means back off —
the worker already does, but check it is not exceeding 2 concurrent connections.

Do **not** point the resolver at a public Overpass instance to get past this. It
is unreliable by design (measurements §6) and would make correctness depend on a
third party's capacity.

### Disk pressure

Steady state is ~4 GB. Something is wrong if it grows:

- `.map` growth without compression → a rebuild ran without
  `--map-compression-method=lz4`;
- the PBF still present (94 GB) → expected until you decide to delete it;
- `state/pending/` large → enrichment is stuck.

### Recovery

See design §11. Manual, never scheduled.

- cursor loss → re-anchor conservatively; replaying diffs is safe for
  create/modify, skipping them is not;
- database corruption → rebuild from the PBF and replay forward;
- PBF missing → re-download, advance it, bootstrap.

## What must never be done

| action | why |
| --- | --- |
| advance `state/cursor` by hand | silently skips diffs; the skipped changes are never re-served |
| apply an object with unresolved references | produces geometry that is wrong and undetectable (design §4) |
| point the resolver at public Overpass | unreliable, and its own operators ask automated users not to |
| run a rebuild without the lz4 flag | returns the database to 30 GB with no explanation |
| delete the PBF before the system has proven itself | removes the only independent recovery source |
