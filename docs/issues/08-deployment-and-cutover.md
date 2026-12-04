# 08 — Deployment and cutover

- Status: proposed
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

### Soak: two weeks

Decisions taken:

- The planet PBF is **kept**.
- Permanently unresolvable roots are **held indefinitely** and surfaced in
  status.
- The old `overpass-radio-replication` CronJob is **removed after two weeks** of
  clean running. It is currently suspended and must stay that way — it rebuilds
  without the lz4 flag and would undo the database size reduction.

During the soak, do a weekly spot-check against a third-party Overpass for a
known bbox. With no external queries in the system, this is the only remaining
independent verification that the data is *right*, not merely present.

### After the soak

1. Delete the CronJob.
2. Delete the Overpass Deployments and Service.
3. Delete the `overpass-radio-databases` PVC (the 3.8 GB Overpass DB). **This is
   the irreversible step.**
4. Keep `overpass-radio-planet` (the PBF, by decision).
5. Archive the old replication code.

Do 3 only after the soak. Until then it is the rollback target.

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

## Open decisions

- None outstanding; the three open questions were settled (PBF kept, held roots
  permanent, CronJob removed after two weeks).
