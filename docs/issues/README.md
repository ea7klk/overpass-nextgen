# Work breakdown

Design: [`../design.md`](../design.md). Evidence: [`../measurements.md`](../measurements.md).

Seven items. Each is independently testable; 01–04 form the critical path.

| # | Title | Blocked by |
| --- | --- | --- |
| 01 | Known-set primitives and config | — |
| 02 | Diff ingestion and root extraction | 01 |
| 03 | Enrichment resolver (OSM API) | 01 |
| 04 | OSC composition, apply, and cursor | 02, 03 |
| 05 | Propagation of dependency changes | 04 |
| 06 | Bootstrap from the planet PBF | 04 |
| 07 | Deployment and cutover | 05, 06 |

```
01 ──┬──► 02 ──┐
     └──► 03 ──┴──► 04 ──┬──► 05 ──┐
                         └──► 06 ──┴──► 07
```

## Sequencing note

04 can be built and tested against a scratch database long before 06 exists, by
pointing it at a database bootstrapped by hand (operations.md documents the
commands). Do not wait for the bootstrap tooling to start on the pipeline.

## Definition of done for the project

- The database contains only radio-tagged objects and their closure, verified by
  the two completeness queries in design §4.
- The cursor tracks upstream within 5 minutes, continuously, for two weeks.
- No enrichment call goes to any Overpass instance.
- The database is under 5 GB.
- The four-hourly rebuild CronJob is gone.
