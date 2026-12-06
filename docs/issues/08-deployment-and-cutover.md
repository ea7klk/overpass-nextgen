# 08 — Deployment and cutover

- Status: **done** — cutover 2026-12-06, old stack decommissioned the same day
- Blocked by: 05, 06, 07
- Blocks: —
- Risk: **high** — the only step that can take the public API down
- Size: medium

## Why

Everything before this runs against a scratch schema, reachable but not public.
This puts it in service and, only after a soak, retires Overpass.

## What to build

### Components

All in namespace `overpass-radio`, on the existing node.

**`postgis`** — StatefulSet, `postgis/postgis:16-3.4`, following the pattern
already used in this cluster (`myota-test/myota-geo-postgres`). No operator is
installed, so a plain StatefulSet is the established approach.

- PVC from **`retained-local-path`**, not the default `local-path`. Verified in
  this cluster: default is `reclaimPolicy: Delete`, and this database is the
  system of record. A mistaken PVC delete must not destroy it.
- 20 GiB. Measured requirement is 1.2 GB; the headroom is for indexes, WAL,
  autovacuum and a blue/green rebuild.
- Credentials from a Sealed Secret — the `registry-credentials` secret shows
  Sealed Secrets are in use.

**`overpass-nextgen-worker`** — Deployment, `replicas: 1`, `strategy: Recreate`.

- Mounts: `planet` read-only (bootstrap and recovery), `state` read-write.
- Egress: `planet.openstreetmap.org`, `api.openstreetmap.org` only.
- Advisory lock so a second instance exits rather than conflicting.
- Gate `WORKER_ENABLED`, default `0`.

**`overpass-shim`** — Deployment, `replicas: 2` once proven.

- No PVC. Reads PostGIS only.
- Readiness on `/healthz`, not on a query.
- Service `overpass-shim`, port 80.

### Do not touch the live path in this issue's first phase

The IngressRoute currently routes `Host(overpass.ea7klk.es)` → Service
`overpass:80`. Leave it. Create the `overpass-shim` Service alongside and test
inside the cluster.

### Cutover

Once the shim matches the captured fixtures (issue 07) and the worker has replayed the
gap cleanly:

1. Revert-ready check: `kubectl -n overpass-radio get ingressroute overpass-radio -o yaml > /tmp/ingress-backup.yaml`.
2. Repoint the IngressRoute to `overpass-shim`.
3. Verify from outside with both consumers' real query shapes.
4. Watch `hamradiomap` in a browser — the only interactive consumer.
5. Watch `pota-api` logs for adapter errors.

**Do not stop Overpass.** It keeps running, unrouted, for the soak. Rollback is
reverting step 2 — seconds.

### Soak: skipped by decision

The plan was a two-week soak with the old instance left running, unrouted, as a
rollback target. The decision on 2026-12-06 was to decommission immediately.

What the old instance's own state showed at that point: the
`overpass-radio-replication` CronJob had been suspended for three days (last
schedule 3d6h before deletion, `SUSPEND True`), and the green slot was 0/1. So
it was not being kept current and could not have served as a rollback target
without a rebuild first — while holding 98 GB. Its data was not inspected before
deletion; what is recorded here is its deployment state, not an assessment of
its contents.

Decisions taken, and how they resolved:

- The planet PBF: **deleted**, against the earlier "keep" decision. It is
  reproducible from a mirror, and 94 GB is the largest thing in the cluster.
- Permanently unresolvable roots are **held indefinitely** and surfaced in
  status. Unchanged.
- The old `overpass-radio-replication` CronJob: **deleted with the namespace**
  rather than after two weeks. It was already suspended, and a suspended
  CronJob is one `kubectl patch` from rebuilding without the lz4 flag.

### After the cutover

Done 2026-12-06, in this order:

1. Every consumer repointed and verified: `potamap`, `hamradiomap`,
   `potamap-test` and `pota-api`'s OSM reference index.
2. The GitRepo `overpass-radio-replication-server` removed from
   `spainip/infra` first. It carries `keepResources: true`, so removing the
   declaration deleted nothing — but a GitRepo left in place would have
   re-applied the old workload on the next resync, recreating a namespace
   deleted by hand.
3. Namespace `overpass-radio` deleted, taking all four PVCs with it.
4. Verified afterwards: no PV, no host directory, no `planet.osm.pbf`, and
   `df` on the storage filesystem down from 245 GB used to 148 GB — 97 GB
   freed.

The old replication code stays in its repository; only its deployment is
retired.

### Status

`status` reports: db cursor vs upstream (lag), `held_root` count and oldest age,
database size, shim replica readiness. Exit non-zero on lag > 30 min, held roots
older than 24 h, or any completeness failure.

## Acceptance criteria

- Manifests validate; the PostGIS PVC uses `retained-local-path`.
- With gates at `0`, all pods are Ready and idle.
- With `WORKER_ENABLED=1` and no pending work, the worker idles at 1 replica.
- A second worker replica cannot start.
- Killing the pod mid-batch leaves no partial state — the transaction rolls back
  with the cursor.
- The shim answers both consumers' real queries correctly from inside the
  cluster **before** any ingress change.
- After cutover, both consumers work from outside without config changes.
- Rollback rehearsed once and timed — expect under 5 minutes.
- The IngressRoute backup exists and is verified restorable.
- Overpass remains running throughout the soak.

## Verification

```
kubectl apply --dry-run=server -k fleet/
kubectl -n overpass-radio get sts,deploy,pvc
kubectl -n overpass-radio exec sts/postgis -- psql -U postgres -tAc 'select postgis_version()'

# before and after the ingress edit
curl -s -G https://overpass.ea7klk.es/api/interpreter --data-urlencode \
  'data=[out:json];nwr["communication:amateur_radio:pota"](50.9,7.0,51.0,7.3);out count;'

python3 -m radio_overpass_nextgen.status --json
```

## Out of scope

- Changing the consumers.
- Any change to the Overpass pods beyond what they do themselves during a slot
  cutover.

## Decisions taken

- Held roots: **permanent**, surfaced in status. Unchanged.
- CronJob: **was to be removed after two weeks**; removed with the namespace on
  the first day instead, because it was already suspended and one `kubectl patch`
  from rebuilding without the lz4 flag.
- PBF: **was to be kept**; deleted on 2026-12-06 with the namespace. It was 94 GB
  and reproducible from a mirror, and the instance it was kept for no longer
  exists. Recovery now requires a download — but the download is the only cost.
  The bootstrap Job's 5 GiB claim does not restrict the file size: `local-path`
  volumes are host directories with no quota, measured 2026-12-06 (06).
