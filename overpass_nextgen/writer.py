"""Apply a parsed diff inside one transaction.

The ordering rules, none of which are optional:

1. dependencies are written before the objects that need them
   (nodes -> ways -> relations -> roots);
2. a root with any unresolved reference is *not* written -- it is queued, and
   the cursor still advances because the queue row is the durable record;
3. deletes and demotions are followed by collection, in reverse dependency
   order, in the same transaction;
4. the cursor advances in the same transaction as the data.

Rule 2 is why resolution lives outside this module: a 10-second request floor
(docs/policy-compliance.md) cannot be honoured from inside a write transaction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable, Sequence

import psycopg

from . import collect as collect_mod
from .db import set_state
from .parse import DiffObject, deletes, demotions, roots

Resolver = Callable[[Sequence[str]], list[DiffObject]]

KIND_ORDER = {"node": 0, "way": 1, "relation": 2}


@dataclass
class ApplyResult:
    applied: list[str] = field(default_factory=list)
    queued: list[str] = field(default_factory=list)
    held: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    demoted: list[str] = field(default_factory=list)
    collected: dict[str, int] = field(default_factory=dict)


# --- reference lookup -----------------------------------------------------

def missing_refs(conn: psycopg.Connection, refs: Iterable[str]) -> list[str]:
    """Return the refs that have no row in the database, preserving input order."""
    refs = list(dict.fromkeys(refs))
    if not refs:
        return []
    node_ids, way_ids, rel_ids = [], [], []
    for ref in refs:
        kind, _, value = ref.partition(":")
        try:
            object_id = int(value)
        except ValueError:
            continue
        {"node": node_ids, "way": way_ids, "relation": rel_ids}.get(kind, node_ids).append(object_id)
    present: set[str] = set()
    with conn.cursor() as cur:
        for table, kind, ids in (
            ("osm_node", "node", node_ids),
            ("osm_way", "way", way_ids),
            ("osm_relation", "relation", rel_ids),
        ):
            if not ids:
                continue
            cur.execute(f"SELECT id FROM {table} WHERE id = ANY(%s)", (ids,))
            present.update(f"{kind}:{row[0]}" for row in cur.fetchall())
    return [r for r in refs if r not in present]


# --- upserts --------------------------------------------------------------

def _upsert_node(conn: psycopg.Connection, obj: DiffObject, prefix: str) -> None:
    # Coordinates travel on the object so a streaming caller (bootstrap) does
    # not have to keep or re-parse the element bytes.
    if obj.lat is not None and obj.lon is not None:
        lat, lon = obj.lat, obj.lon
    else:
        lat = float(_attr(obj.element, "lat"))
        lon = float(_attr(obj.element, "lon"))
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO osm_node (id, version, lat, lon, tags, retained)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (id) DO UPDATE SET
                 version = EXCLUDED.version, lat = EXCLUDED.lat,
                 lon = EXCLUDED.lon, tags = EXCLUDED.tags,
                 retained = EXCLUDED.retained""",
            (obj.object_id, obj.version, lat, lon, _json(obj.tags), obj.has_prefix(prefix)),
        )


def _upsert_way(conn: psycopg.Connection, obj: DiffObject, prefix: str) -> None:
    node_ids = [int(r.split(":", 1)[1]) for r in obj.refs if r.startswith("node:")]
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO osm_way (id, version, tags, retained, node_count)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (id) DO UPDATE SET
                 version = EXCLUDED.version, tags = EXCLUDED.tags,
                 retained = EXCLUDED.retained, node_count = EXCLUDED.node_count,
                 -- Drop the old geometry in the same statement. If a way loses a
                 -- reference, node_count shrinks while the stored line still has
                 -- the old point count, and the CHECK constraint would reject
                 -- the row before the rebuild below ever runs. Geometry is
                 -- recomputed later in this same transaction.
                 geom = NULL""",
            (obj.object_id, obj.version, _json(obj.tags), obj.has_prefix(prefix), len(node_ids)),
        )
        cur.execute("DELETE FROM way_node WHERE way_id = %s", (obj.object_id,))
        if node_ids:
            cur.executemany(
                "INSERT INTO way_node (way_id, pos, node_id) VALUES (%s, %s, %s)",
                [(obj.object_id, i, nid) for i, nid in enumerate(node_ids)],
            )


def _upsert_relation(conn: psycopg.Connection, obj: DiffObject, prefix: str) -> None:
    members = []
    for ref in obj.refs:
        kind, _, value = ref.partition(":")
        members.append((kind[0], int(value)))
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO osm_relation (id, version, tags, retained, member_count)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (id) DO UPDATE SET
                 version = EXCLUDED.version, tags = EXCLUDED.tags,
                 retained = EXCLUDED.retained, member_count = EXCLUDED.member_count""",
            (obj.object_id, obj.version, _json(obj.tags), obj.has_prefix(prefix), len(members)),
        )
        cur.execute("DELETE FROM relation_member WHERE rel_id = %s", (obj.object_id,))
        if members:
            cur.executemany(
                "INSERT INTO relation_member (rel_id, pos, type, ref) VALUES (%s, %s, %s, %s)",
                [(obj.object_id, i, t, r) for i, (t, r) in enumerate(members)],
            )


UPSERT = {"node": _upsert_node, "way": _upsert_way, "relation": _upsert_relation}


def upsert(conn: psycopg.Connection, obj: DiffObject, prefix: str) -> None:
    if obj.kind not in UPSERT:
        raise ValueError(f"unsupported object kind: {obj.kind}")
    UPSERT[obj.kind](conn, obj, prefix)


def delete_object(conn: psycopg.Connection, kind: str, object_id: int) -> None:
    table = {"node": "osm_node", "way": "osm_way", "relation": "osm_relation"}[kind]
    with conn.cursor() as cur:
        cur.execute(f"DELETE FROM {table} WHERE id = %s", (object_id,))


# --- geometry -------------------------------------------------------------

def rebuild_geometry(conn: psycopg.Connection, way_ids: Sequence[int] | None = None) -> int:
    """Recompute way geometry, only for ways whose reference join is complete.

    The HAVING clause is the guard. Without it a partially-known way yields a
    short linestring -- a valid geometry in the wrong place, which no consumer
    can detect. With it, an incomplete way keeps geom NULL and stays invisible.
    """
    if way_ids is not None and not way_ids:
        return 0
    clause = "WHERE wn.way_id = ANY(%s)" if way_ids is not None else ""
    params = (list(way_ids),) if way_ids is not None else ()
    sql = f"""
        UPDATE osm_way w SET geom = s.g
        FROM (
          SELECT wn.way_id, ST_MakeLine(n.geom ORDER BY wn.pos) AS g
          FROM way_node wn
          JOIN (SELECT id, ST_SetSRID(ST_MakePoint(lon, lat), 4326) AS geom
                FROM osm_node) n ON n.id = wn.node_id
          {clause}
          GROUP BY wn.way_id
          HAVING count(*) = (SELECT count(*) FROM way_node x WHERE x.way_id = wn.way_id)
        ) s
        WHERE w.id = s.way_id
    """
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.rowcount or 0


def rebuild_relation_geometry(conn: psycopg.Connection, rel_ids: Sequence[int] | None = None) -> int:
    if rel_ids is not None and not rel_ids:
        return 0
    clause = "WHERE rm.rel_id = ANY(%s)" if rel_ids is not None else ""
    params = (list(rel_ids),) if rel_ids is not None else ()
    sql = f"""
        UPDATE osm_relation r SET geom = s.g, bbox = s.b
        FROM (
          SELECT m.rel_id, ST_Centroid(ST_Collect(m.g)) AS g,
                 ST_Envelope(ST_Collect(m.g)) AS b
          FROM (
            SELECT rm.rel_id, ST_SetSRID(ST_MakePoint(n.lon, n.lat), 4326) AS g
            FROM relation_member rm JOIN osm_node n ON rm.type='n' AND n.id = rm.ref
            {clause}
            UNION ALL
            SELECT rm.rel_id, w.geom
            FROM relation_member rm JOIN osm_way w ON rm.type='w' AND w.id = rm.ref
            WHERE w.geom IS NOT NULL {('AND rm.rel_id = ANY(%s)' if rel_ids is not None else '')}
          ) m
          GROUP BY m.rel_id
        ) s
        WHERE r.id = s.rel_id
    """
    full_params = params + params if rel_ids is not None else ()
    with conn.cursor() as cur:
        cur.execute(sql, full_params)
        return cur.rowcount or 0


# --- queue / held ---------------------------------------------------------

def enqueue(conn: psycopg.Connection, obj: DiffObject, sequence: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO enrichment_queue (key, version, first_seen)
               VALUES (%s, %s, %s)
               ON CONFLICT (key) DO UPDATE SET
                 version = GREATEST(enrichment_queue.version, EXCLUDED.version),
                 first_seen = LEAST(enrichment_queue.first_seen, EXCLUDED.first_seen),
                 next_try_at = now()""",
            (obj.key, obj.version, sequence),
        )


def hold(conn: psycopg.Connection, key: str, sequence: int, error: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO held_root (key, since, attempts, last_error)
               VALUES (%s, %s, 1, %s)
               ON CONFLICT (key) DO UPDATE SET
                 attempts = held_root.attempts + 1, last_error = EXCLUDED.last_error""",
            (key, sequence, error[:500]),
        )


# --- the entry point ------------------------------------------------------

def apply_diff(
    conn: psycopg.Connection,
    prefix: str,
    objects: list[DiffObject],
    sequence: int,
    timestamp: str,
    resolve: Resolver | None = None,
) -> ApplyResult:
    """Apply one diff. Either the whole thing lands or none of it does."""
    result = ApplyResult()
    deleted = deletes(objects)
    candidate_roots = roots(objects, prefix)
    known_roots = _retained_keys(conn, [o.key for o in objects])
    demoted = list(demotions(objects, prefix, known_roots))

    # Objects that are already dependencies must be kept current, even though
    # they are not roots -- that is how a moved node reaches its parent way.
    # Anything else in the diff that we do not already hold is noise from the
    # planet-wide feed and is dropped here, at the boundary, which is the whole
    # reason the database stays small.
    live_keys = [o.key for o in objects if o.action != "delete"]
    existing = _existing_keys(conn, live_keys)
    referenced = _referenced_keys(conn, live_keys)
    needed_by_roots = {r for o in candidate_roots for r in o.refs}
    deps: list[DiffObject] = [
        o for o in objects
        if o.action != "delete"
        and o not in candidate_roots
        and (o.key in existing or o.key in referenced or o.key in needed_by_roots)
    ]

    # Availability is tracked in memory during planning: resolved dependencies
    # are not in the database yet, and re-reading after each upsert would be
    # both slower and incorrect inside one transaction. It must be seeded from
    # the whole database, not just the objects present in this diff -- most
    # dependencies were resolved by some earlier diff and are simply not
    # mentioned here.
    root_refs = sorted({r for o in candidate_roots for r in o.refs})
    absent = set(missing_refs(conn, root_refs))
    available: set[str] = {r for r in root_refs if r not in absent}
    pending: list[DiffObject] = []

    for obj in candidate_roots:
        missing = [r for r in obj.refs if r not in available]
        if missing and resolve is not None:
            try:
                resolved = resolve(missing)
            except Exception as exc:      # transient: hold and retry later
                result.held.append(obj.key)
                hold(conn, obj.key, sequence, f"{type(exc).__name__}: {exc}")
                continue
            deps.extend(resolved)
            available.update(o.key for o in resolved)
            missing = [r for r in obj.refs if r not in available]
        if missing:
            pending.append(obj)           # never written incomplete
        else:
            deps.append(obj)

    # Capture what could be orphaned *before* anything is mutated: the previous
    # members of every object this diff touches. Afterwards the edge rows are
    # gone and the question is unanswerable.
    candidates = _orphan_candidates(conn, deleted, demoted, deps, candidate_roots)

    try:
        for obj in deleted:
            delete_object(conn, obj.kind, obj.object_id)
            result.deleted.append(obj.key)

        for obj in _ordered(deps):
            upsert(conn, obj, prefix)

        for obj in candidate_roots:
            if obj.key in result.held:
                continue
            if obj in pending:
                enqueue(conn, obj, sequence)
                result.queued.append(obj.key)
            else:
                result.applied.append(obj.key)

        for obj in demoted:
            _set_retained(conn, obj.kind, obj.object_id, False)
            result.demoted.append(obj.key)

        way_ids, rel_ids = _touched(conn, deps)
        rebuild_geometry(conn, way_ids)
        rebuild_relation_geometry(conn, rel_ids)
        # The orphan scan costs ~4.5 s on the real dataset because it checks
        # every node. It can only find anything if a delete, a demotion, or a
        # way/relation reference change made some object unreachable, so for the
        # vast majority of diffs it is skipped entirely.
        if candidates is not None:
            result.collected = collect_mod.collect_candidates(conn, **candidates)
        set_state(conn, sequence, timestamp)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return result


# --- helpers --------------------------------------------------------------

def _orphan_candidates(conn, deleted, demoted, written, roots) -> dict | None:
    """Objects that could lose their last referrer, or None if nothing can.

    Collected before mutation, because deleting an object cascades its edges
    away and the members then cannot be recovered.
    """
    if not (deleted or demoted or written):
        return None
    node_ids: set[int] = set()
    way_ids: set[int] = set()
    rel_ids: set[int] = set()

    for obj in list(deleted) + list(written):
        if obj.kind == "way":
            way_ids.add(obj.object_id)
        elif obj.kind == "relation":
            rel_ids.add(obj.object_id)
        elif obj.kind == "node":
            node_ids.add(obj.object_id)
    for obj in demoted:
        {"node": node_ids, "way": way_ids, "relation": rel_ids}[obj.kind].add(obj.object_id)

    # Previous members of the ways and relations being touched.
    if way_ids:
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT node_id FROM way_node WHERE way_id = ANY(%s)",
                        (sorted(way_ids),))
            node_ids.update(r[0] for r in cur.fetchall())
    if rel_ids:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT type, ref FROM relation_member WHERE rel_id = ANY(%s)",
                (sorted(rel_ids),),
            )
            for kind, ref in cur.fetchall():
                {"n": node_ids, "w": way_ids, "r": rel_ids}[kind].add(ref)

    if not (node_ids or way_ids or rel_ids):
        return None
    return {"node_ids": sorted(node_ids), "way_ids": sorted(way_ids),
            "rel_ids": sorted(rel_ids)}


def _touched(conn: psycopg.Connection, written: Sequence[DiffObject]) -> tuple[list[int], list[int]]:
    """Ways and relations whose geometry this diff could have invalidated.

    Rebuilding the whole database costs ~35 s on the real dataset, which turns
    catching up a backlog into an overnight job. The set that actually needs
    recomputing is small:

    * ways and relations that appear in the diff (their refs may have changed);
    * ways containing a node that moved;
    * relations containing a way that changed.

    Anything else keeps geometry that is still correct for its unchanged refs.
    """
    node_ids = [o.object_id for o in written if o.kind == "node"]
    way_ids = {o.object_id for o in written if o.kind == "way"}
    rel_ids = {o.object_id for o in written if o.kind == "relation"}
    with conn.cursor() as cur:
        if node_ids:
            cur.execute(
                "SELECT DISTINCT way_id FROM way_node WHERE node_id = ANY(%s)",
                (node_ids,),
            )
            way_ids.update(row[0] for row in cur.fetchall())
        if way_ids:
            cur.execute(
                "SELECT DISTINCT rel_id FROM relation_member"
                " WHERE type = 'w' AND ref = ANY(%s)",
                (list(way_ids),),
            )
            rel_ids.update(row[0] for row in cur.fetchall())
    return sorted(way_ids), sorted(rel_ids)


def _ordered(objs: Iterable[DiffObject]) -> list[DiffObject]:
    return sorted(objs, key=lambda o: (KIND_ORDER[o.kind], o.object_id))


def _attr(element: bytes, name: str) -> str:
    from lxml import etree as ET
    root = ET.fromstring(element)
    value = root.get(name)
    if value is None:
        raise ValueError(f"element missing {name!r}: {element[:120]!r}")
    return value


def _json(tags: dict[str, str]) -> str:
    import json
    return json.dumps(tags)


def _existing_keys(conn: psycopg.Connection, keys: Sequence[str]) -> set[str]:
    """Which of these keys already have a row, of any kind."""
    out: set[str] = set()
    if not keys:
        return out
    with conn.cursor() as cur:
        for table, kind in (("osm_node", "node"), ("osm_way", "way"), ("osm_relation", "relation")):
            ids = [int(k.split(":", 1)[1]) for k in keys if k.startswith(kind + ":")]
            if not ids:
                continue
            cur.execute(f"SELECT id FROM {table} WHERE id = ANY(%s)", (ids,))
            out.update(f"{kind}:{row[0]}" for row in cur.fetchall())
    return out


def _referenced_keys(conn: psycopg.Connection, keys: Sequence[str]) -> set[str]:
    """Which of these keys are still referenced by something we hold.

    A dependency can arrive in a diff without being a root and without being
    newly needed; it still has to be kept current if any retained object points
    at it. Without this, a moved node referenced by an existing way would be
    silently dropped and the way would keep stale geometry.
    """
    out: set[str] = set()
    if not keys:
        return out
    node_ids = [int(k.split(":", 1)[1]) for k in keys if k.startswith("node:")]
    way_ids = [int(k.split(":", 1)[1]) for k in keys if k.startswith("way:")]
    rel_ids = [int(k.split(":", 1)[1]) for k in keys if k.startswith("relation:")]
    with conn.cursor() as cur:
        if node_ids:
            cur.execute(
                """SELECT DISTINCT node_id FROM way_node WHERE node_id = ANY(%s)
                   UNION SELECT DISTINCT ref FROM relation_member
                         WHERE type='n' AND ref = ANY(%s)""",
                (node_ids, node_ids),
            )
            out.update(f"node:{row[0]}" for row in cur.fetchall())
        if way_ids:
            cur.execute(
                "SELECT DISTINCT ref FROM relation_member WHERE type='w' AND ref = ANY(%s)",
                (way_ids,),
            )
            out.update(f"way:{row[0]}" for row in cur.fetchall())
        if rel_ids:
            cur.execute(
                "SELECT DISTINCT ref FROM relation_member WHERE type='r' AND ref = ANY(%s)",
                (rel_ids,),
            )
            out.update(f"relation:{row[0]}" for row in cur.fetchall())
    return out


def _retained_keys(conn: psycopg.Connection, keys: Sequence[str]) -> set[str]:
    if not keys:
        return set()
    out: set[str] = set()
    with conn.cursor() as cur:
        for table, kind in (("osm_node", "node"), ("osm_way", "way"), ("osm_relation", "relation")):
            ids = [int(k.split(":", 1)[1]) for k in keys if k.startswith(kind + ":")]
            if not ids:
                continue
            cur.execute(f"SELECT id FROM {table} WHERE id = ANY(%s) AND retained", (ids,))
            out.update(f"{kind}:{row[0]}" for row in cur.fetchall())
    return out


def _set_retained(conn: psycopg.Connection, kind: str, object_id: int, value: bool) -> None:
    table = {"node": "osm_node", "way": "osm_way", "relation": "osm_relation"}[kind]
    with conn.cursor() as cur:
        cur.execute(f"UPDATE {table} SET retained = %s WHERE id = %s", (value, object_id))
