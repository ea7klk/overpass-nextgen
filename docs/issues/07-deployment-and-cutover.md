# 07 — Deployment and cutover

- Status: proposed
- Blocked by: 05, 06
- Blocks: —
- Risk: medium — touches the serving path
- Size: medium

## Why

Everything up to here runs against a scratch database. This puts it in service and
retires the old pipeline.

## What to build

### The worker

A Deployment, `overpass-nextgen-worker`, in namespace `overpass-radio`:

- image: a new `overpass-nextgen` image (the current replicator image plus this
  code, or a slim Python base with `osmium-tool` and `update_from_dir`);
- `replicas: 1`, `strategy: Recreate` — two writers would corrupt the cursor;
- mounts: `databases` (read-write), `state` (read-write), `planet` (read-only,
  only needed until the PBF is deleted);
- egress: `planet.openstreetmap.org` and `api.openstreetmap.org` only;
- a Postgres advisory lock or a lock file in `state/` so a second instance exits
  rather than conflicting;
- enable gate `WORKER_ENABLED`, default `0` at first apply.

### Preconditions before enabling

1. The scratch rehearsal has replayed the full gap from 7399363 to upstream with
   no held sequences.
2. The completeness check has passed on every applied batch.
3. The three captured radio diffs produce the same query answers as production.
4. The old CronJob is **suspended** (already true) and stays that way.

### Cutover

Bootstrap writes the standby slot and publishes `ready-slot`; the standby API pod
activates it; the old slot retires. That mechanism already exists and should not
be reimplemented.

Then, once the worker has run cleanly for two weeks:

1. delete the `overpass-radio-replication` CronJob — it rebuilds without the lz4
   flag and would undo the size reduction;
2. decide the fate of the planet PBF (94 GB);
3. archive the old replication code.

Do 1 only after 2 weeks. Rollback until then is: stop the worker, re-enable the
CronJob, rebuild. After deleting the CronJob, rollback is "rebuild from PBF by
hand" — which is a documented procedure, not a button.

### Status

A small `status` command reading:

- `state/cursor` vs upstream `state.txt` → lag;
- `state/pending/` count and oldest age;
- database slot and size;
- last successful apply timestamp.

Exit non-zero on: lag > 30 min, pending older than 1 h, or any completeness
failure recorded.

## Acceptance criteria

- Manifests validate with `kubectl apply --dry-run=server`.
- With the gate at `0` the pod is Ready and idle.
- With the gate at `1` it advances the cursor and stays within 5 minutes of
  upstream.
- A second replica cannot start (lock works).
- Killing the pod mid-batch resumes from the last committed cursor with no data
  loss.
- `status` reports all five signals and exits non-zero for each failure case.
- The old CronJob remains suspended throughout.
- No manifest in the repo schedules a rebuild.

## Verification

```
kubectl apply --dry-run=server -k fleet/
kubectl -n overpass-radio get deploy,cm
kubectl -n overpass-radio exec deploy/overpass-nextgen-worker -- status
# after 24 h: lag stable, pending empty, completeness checks clean
```

## Out of scope

- Changing the consumers. `hamradiomap` and `pota-api` keep using
  `/api/interpreter` unchanged.
- Any change to the Overpass API pods beyond the slot cutover they already
  perform themselves.

## Open decisions

- Whether the worker runs as its own Deployment or as a sidecar to the API pod.
  Recommend: its own Deployment. It needs no access to the dispatcher socket —
  it calls the local API over HTTP for TEST — and keeping it separate means a
  worker crash cannot affect serving.
