# Work breakdown

Design: [`../design.md`](../design.md). Evidence: [`../measurements.md`](../measurements.md).

Nine items. 01–04 are the critical path; 07 (the shim) can proceed in parallel
once the schema exists. 01–08 are **done**; 09 is a defect found in service and
fixed.

| # | Title | Blocked by |
| --- | --- | --- |
| 01 | PostGIS schema and configuration | — |
| 02 | Diff ingestion and root extraction | 01 |
| 03 | Enrichment resolver (OSM API) | 01 |
| 04 | Writer: transaction, completeness, deletion, cursor | 02, 03 |
| 05 | Propagation, demotion, and dependency collection | 04 |
| 06 | Bootstrap from the planet PBF | 04 |
| 07 | Overpass-conforming query shim | 01 |
| 08 | Deployment and cutover | 05, 06, 07 — **done 2026-12-06**, old stack deleted |
| 09 | Superroutes must draw as paths, not bounding boxes | 07 — **done 0.2.6** |

```
01 ──┬──► 02 ──┐
     ├──► 03 ──┴──► 04 ──┬──► 05 ──┐
     └──► 07 ─────────────┴──► 06 ──┴──► 08
```

## Decisions already taken

Recorded here so they are not relitigated during implementation:

| decision | value | as it stands |
| --- | --- | --- |
| storage engine | PostGIS, 1.19 GB measured, behind an Overpass-conforming shim | built; 2,266 MB after two days of enrichment |
| planet PBF after bootstrap | kept — it is the only independent recovery source | **reversed 2026-12-06**: deleted with the old namespace, 94 GB. Recovery is now a re-download |
| permanently unresolvable root | held indefinitely, surfaced in status, never written incomplete | built, unchanged |
| old rebuild CronJob | removed after two weeks of clean running | **changed**: deleted with the namespace on the first day; it was already suspended and one `kubectl patch` from rebuilding without the lz4 flag |
| OSM API use for read-only enrichment | **accepted risk, not sanctioned.** Proceed at ~2-7 req/day with a 10-second request floor. OWG email required before the first production run | **refused 2026-12-14**: resolver stopped; briefly API/planet fallbacks, then moved to public Overpass 2026-12-15 — issue #9 |
| dependency source after the refusal | full planet PBF + osmium, batched (the policy's bulk route) | **removed 2026-12-14**; since **2026-12-15** the dependency source is the public Overpass instance `overpass.openstreetmap.fr`, one queued object per request, terms/retries in `docs/policy-compliance.md` §9 — [`planet-pbf-as-dependency-source.md`](../planet-pbf-as-dependency-source.md) |

## Operator action (closed)

**GitHub issue #9, the OSMF Operations Working Group email, is closed.** The
email was sent and the answer was a refusal: the read-only API use was denied
(2026-12-14). The resolver was stopped; a planet-PBF fallback was built and
removed the same day, and on 2026-12-15 the resolver moved to the public
Overpass instance `overpass.openstreetmap.fr` instead of the OSM API.

The draft is kept in [`../owg-email.md`](../owg-email.md). The planet-PBF
fallback is recorded in
[`../planet-pbf-as-dependency-source.md`](../planet-pbf-as-dependency-source.md).

## Numbering

Local briefs are numbered from 01 and live in this directory. GitHub issues are
numbered from #1 in the same order, so brief 01 is issue #1 and brief 08 is issue
#8 — but there is no GitHub issue for brief 09, and the superroute defect is
**#10**. The offset exists because issue #9 is the OWG email, which has no local
brief because it carries no code. When referring to work, name the brief by its
file; when referring to the email, name issue #9.

## Review, 2026-12-06

Every brief was checked against the running system. 01–08 were all marked
"proposed" while the system had been in service for two days; that is corrected,
and each brief now carries a `## Work done` section with the files, the tests and
the deviations.

Corrections that were not just status:

| brief | what was wrong |
| --- | --- |
| 01 | `migrations/` and `schema_version` are listed as part of the design and were never built. Recorded as an open risk, not quietly dropped. |
| 02 | `tests.test_fetch` was named in the verification command and did not exist; `fetch.py` was only ever monkeypatched. Ten tests added. The three captured diffs were never stored as fixtures. |
| 04 | An acceptance criterion said the cursor does not advance past an unresolved root, contradicting both the algorithm above it and the code. Criterion corrected. |
| 05 | The daily sweep exists but nothing schedules it. Noted against the criterion. |
| 06 | The PBF path no longer exists; `--force` was named in an error message but was not a real flag; a second run raised instead of exiting 0; the scratch-schema swap was not built. (The fifth finding — that the Job's 5 GiB volume cannot hold a planet file — was **wrong**: local-path volumes are host directories with no capacity enforcement. Corrected 2026-12-06.) |
| 07 | "Two consumers post Overpass QL to `/api/interpreter`. Neither will be changed" — both changed. The traced consumer surface was rewritten from the deployed code. |
| all | Verification commands said `python3 -m unittest`, which collected zero tests and exited 5. Changed to pytest. |

Two code changes came out of it: `bootstrap --force` (06) and a guard in
`db.reset_schema` that refuses to truncate a database whose name does not end in
`_test` — the test database shares a PostGIS server with production, so a
mistyped `TEST_DATABASE_URL` was one keystroke from emptying the system of
record.

Left alone deliberately: GitHub issue **#9**, the OWG email. Its status has not
changed and this review did not touch it.

## Definition of done

- The database contains only radio-tagged objects and their closure, verified by
  the CHECK constraint and a zero-orphan sweep.
- Cursor tracks upstream within 5 minutes, continuously, for two weeks.
- No enrichment call goes to any Overpass instance.
- Database under 2 GB.
- The shim serves both consumers with output identical to the captured Overpass
  fixtures.
- Overpass is decommissioned and the CronJob removed.
