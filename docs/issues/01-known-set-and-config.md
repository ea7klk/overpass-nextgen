# 01 — Known-set primitives and config

- Status: proposed
- Blocked by: —
- Blocks: 02, 03
- Risk: low
- Size: small

## Why

The hot path is "is this reference already in the database?". It runs on every
arriving root. It must be local, cheap, and must never need the network.

The database itself answers it in 31 ms via a batched `out ids` query
(measurements §7), and that is the authority. But 31 ms per root is unnecessary
when the same answer can come from memory.

This issue builds the TEST primitive and the configuration the rest of the
pipeline reads.

## What to build

### Config

`config.example.json` and a config loader with:

```json
{
  "tag_key_prefix": "communication:amateur_radio",
  "db_dir": "/srv/overpass-radio/db/blue",
  "state_dir": "/srv/overpass-radio/state",
  "minute_base_url": "https://planet.openstreetmap.org/replication/minute/",
  "osm_api_base": "https://api.openstreetmap.org/api/0.6",
  "osm_api_user_agent": "overpass-nextgen/1.0 (+https://github.com/ea7klk/overpass-nextgen)",
  "osm_api_max_connections": 2,
  "osm_api_batch_size": 500,
  "retry_initial_seconds": 15,
  "retry_max_seconds": 900,
  "max_resolve_attempts": 20,
  "overpass_update_from_dir": "/opt/overpass/bin/update_from_dir"
}
```

Validation at startup with one error listing every missing or invalid key. A
typo must not surface 20 minutes into a bootstrap.

Reject `osm_api_max_connections > 2`: OSM's usage policy caps download threads
at 2, and exceeding it gets the client blocked.

### Known set

`known_set.py`:

```python
class KnownSet:
    def __init__(self, nodes: set[int], ways: set[int], relations: set[int]): ...
    def has(self, kind: str, object_id: int) -> bool: ...
    def add(self, kind: str, object_id: int) -> None: ...
    def discard(self, kind: str, object_id: int) -> None: ...
```

Backed by three `set[int]` or three sorted `array('Q')` depending on size. At
5.4M total ids a Python `set` costs several hundred MB; a sorted array costs
~43 MB. **Use the sorted array** and document why.

Built at startup from the database, and updated as objects are applied.

### Test oracle

`oracle.py`, the authoritative existence check:

```python
def missing(config, refs: list[str]) -> list[str]:
    """Return the subset of refs absent from the local database."""
```

Batched `out ids` against the local dispatcher, ≤500 ids per query. Used to:

- seed and reconcile the known set at startup;
- verify the known set after each batch (cheap, catches drift);
- satisfy design §4's post-apply completeness check.

## Acceptance criteria

- Config validation rejects a missing key, listing all of them at once.
- Config validation rejects `osm_api_max_connections: 3`.
- `missing()` returns exactly the absent ids for a batch containing a mix of
  present, absent, and wrong-type ids.
- `missing([])` makes no request.
- A batch over 500 ids is split into multiple queries and results merged.
- The known set and `missing()` agree after 1,000 randomly generated adds and
  discards.
- No module imports `osmium`; the unit suite runs without it.

## Verification

```
python3 -m unittest tests.test_known_set tests.test_oracle -v
python3 -m unittest discover -s tests -v
```

The oracle tests need a live database. Gate them on an env var
(`OVERPASS_TEST_DB_DIR`) and skip with a clear message when unset, so the suite
stays green on a laptop.

## Out of scope

- Fetching diffs (02).
- Calling the OSM API (03).
