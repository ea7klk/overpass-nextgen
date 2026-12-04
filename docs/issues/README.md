# Work breakdown

Design: [`../design.md`](../design.md). Evidence: [`../measurements.md`](../measurements.md).

Eight items. 01–04 are the critical path; 07 (the shim) can proceed in parallel
once the schema exists.

| # | Title | Blocked by |
| --- | --- | --- |
| 01 | PostGIS schema and configuration | — |
| 02 | Diff ingestion and root extraction | 01 |
| 03 | Enrichment resolver (OSM API) | 01, plus external gate #9 |
| 04 | Writer: transaction, completeness, deletion, cursor | 02, 03 |
| 05 | Propagation, demotion, and dependency collection | 04 |
| 06 | Bootstrap from the planet PBF | 04 |
| 07 | Overpass-conforming query shim | 01 |
| 08 | Deployment and cutover | 05, 06, 07 |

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
| OSM API use for read-only enrichment | **not yet sanctioned.** OWG must be contacted before #03 is implemented. See `../policy-compliance.md` §3 |

## External gates

Issue **#03 is also blocked by GitHub issue #9**, which has no brief here: it is
the OSMF Operations Working Group contact. It carries no code, so a local brief
would be ceremony — the gate is an email and an answer.

Issue **#03 is blocked on an answer from the OSMF Operations Working Group.**
OSM's API Usage Policy says the editing API is "not for read-only purposes or
projects", and asks that requirements be discussed with the OWG before starting.
That is a real gate, not a formality — the fallbacks if the answer is no are in
`../policy-compliance.md` §4, and they all cost more than the email.

Nothing else is externally gated.

## Definition of done

- The database contains only radio-tagged objects and their closure, verified by
  the CHECK constraint and a zero-orphan sweep.
- Cursor tracks upstream within 5 minutes, continuously, for two weeks.
- No enrichment call goes to any Overpass instance.
- Database under 2 GB.
- The shim serves both consumers with output identical to the captured Overpass
  fixtures.
- Overpass is decommissioned and the CronJob removed.
