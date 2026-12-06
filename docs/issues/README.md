# Work breakdown

Design: [`../design.md`](../design.md). Evidence: [`../measurements.md`](../measurements.md).

Eight items. 01–04 are the critical path; 07 (the shim) can proceed in parallel
once the schema exists.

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

```
01 ──┬──► 02 ──┐
     ├──► 03 ──┴──► 04 ──┬──► 05 ──┐
     └──► 07 ─────────────┴──► 06 ──┴──► 08
```

## Decisions already taken

Recorded here so they are not relitigated during implementation:

| decision | value |
| --- | --- |
| storage engine | PostGIS, 1.19 GB measured, behind an Overpass-conforming shim |
| planet PBF after bootstrap | kept — it is the only independent recovery source |
| permanently unresolvable root | held indefinitely, surfaced in status, never written incomplete |
| old rebuild CronJob | removed after two weeks of clean running |
| OSM API use for read-only enrichment | **accepted risk, not sanctioned.** Proceed at ~2-7 req/day with a 10-second request floor. OWG email required before the first production run |

## Operator action (not a code gate)

**GitHub issue #9: send the email to the OSMF Operations Working Group.** Draft
with the expected volume is in [`../owg-email.md`](../owg-email.md).

It does not block implementation — the owner has accepted the risk and the
resolver is built regardless — but it must be sent **before the first production
enrichment run**. The policy asks for prior discussion, and deciding to proceed
does not satisfy that. If the answer is negative, reverse the decision and pick a
fallback from `../policy-compliance.md` §4.

#9 has no local brief because it carries no code: it is an email and a reply.

## Definition of done

- The database contains only radio-tagged objects and their closure, verified by
  the CHECK constraint and a zero-orphan sweep.
- Cursor tracks upstream within 5 minutes, continuously, for two weeks.
- No enrichment call goes to any Overpass instance.
- Database under 2 GB.
- The shim serves both consumers with output identical to the captured Overpass
  fixtures.
- Overpass is decommissioned and the CronJob removed.
