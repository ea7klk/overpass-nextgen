"""Apply a parsed diff inside one transaction.

The ordering rules, none of which are optional:

1. dependencies are written before the objects that need them
   (nodes -> ways -> relations -> roots);
2. a root with any unresolved reference is *not* written -- it is queued, and
   the cursor still advances because the queue row is the durable record;
3. deletes and demotions are followed by collection, in reverse dependency
   order, in the same transaction;
4. the cursor advances in the same transaction as the data.

Rule 2 is why resolution lives outside this module: multi-minute request spacing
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
    # Roles come from the element, not from refs: refs is an existence key and
    # carries no role, which is why every member row was written with ''.
    from lxml import etree as ET

    from .parse import relation_members

    try:
        element = ET.fromstring(obj.element) if obj.element else None
    except ET.XMLSyntaxError:
        element = None
    if element is not None:
        members = [(kind[0], ref, role)
                   for kind, ref, role in relation_members(element)]
    else:
        members = []
        for ref in obj.refs:
            kind, _, value = ref.partition(":")
            members.append((kind[0], int(value), ""))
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
                "INSERT INTO relation_member (rel_id, pos, type, ref, role)"
                " VALUES (%s, %s, %s, %s, %s)",
                [(obj.object_id, i, t, r, role) for i, (t, r, role) in enumerate(members)],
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


def _relation_ids_with_ancestors(conn: psycopg.Connection, rel_ids: Sequence[int]) -> list[int]:
    """The given relations plus every relation containing them, transitively.

    A superroute holds no nodes or ways of its own, so the only way its extent
    changes is through a member relation. Rebuilding just the relations named by
    a diff would leave every ancestor holding a stale bbox.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH RECURSIVE up(id) AS (
                SELECT unnest(%s::bigint[])
                UNION
                SELECT m.rel_id FROM relation_member m
                JOIN up ON m.type = 'r' AND m.ref = up.id
            )
            SELECT id FROM up
            """,
            (list(rel_ids),),
        )
        return [r[0] for r in cur.fetchall()]


def rebuild_relation_geometry(conn: psycopg.Connection, rel_ids: Sequence[int] | None = None) -> int:
    """Recompute relation centres and extents from all their members.

    Members may be nodes, ways or other relations, so this is a fixed point
    rather than one pass: a superroute cannot be measured until its routes have
    been. Within a pass Postgres sees the pre-statement snapshot, which is why
    the loop exists.

    A relation is measured only when *every* member resolves with a geometry.
    Measuring the subset that happens to resolve would give a bbox that is too
    small, so the relation would answer some bbox queries and not others -- a
    wrong answer, where NULL is merely an absent one. Geometry is cleared up
    front so an object that has just become incomplete stops being served.
    """
    if rel_ids is not None:
        if not rel_ids:
            return 0
        ids: list[int] | None = _relation_ids_with_ancestors(conn, rel_ids)
    else:
        ids = None

    scope = "" if ids is None else "AND rm.rel_id = ANY(%s)"
    params: tuple = () if ids is None else (list(ids),) * 3

    clear = "UPDATE osm_relation SET geom = NULL, bbox = NULL"
    if ids is not None:
        clear += " WHERE id = ANY(%s)"

    fill = f"""
        UPDATE osm_relation r SET geom = s.g, bbox = s.b
        FROM (
          SELECT a.rel_id, ST_Centroid(a.parts) AS g,
                 -- Built from the extent corners rather than ST_Envelope or a
                 -- box2d cast: both keep the degenerate type, so a relation
                 -- whose members collapse to one point yields a POINT, which
                 -- cannot be stored in a Polygon column.
                 ST_MakeEnvelope(ST_XMin(a.extent), ST_YMin(a.extent),
                                 ST_XMax(a.extent), ST_YMax(a.extent), 4326) AS b
          FROM (
            SELECT m.rel_id, ST_Collect(m.g) AS parts, ST_Extent(m.g) AS extent
            FROM (
              SELECT rm.rel_id, ST_SetSRID(ST_MakePoint(n.lon, n.lat), 4326) AS g
              FROM relation_member rm JOIN osm_node n ON rm.type='n' AND n.id = rm.ref
              {scope}
              UNION ALL
              SELECT rm.rel_id, w.geom
              FROM relation_member rm JOIN osm_way w ON rm.type='w' AND w.id = rm.ref
              WHERE w.geom IS NOT NULL {scope}
              UNION ALL
              SELECT rm.rel_id, c.bbox
              FROM relation_member rm JOIN osm_relation c ON rm.type='r' AND c.id = rm.ref
              WHERE c.bbox IS NOT NULL {scope}
            ) m
            GROUP BY m.rel_id
          ) a
        ) s
        WHERE r.id = s.rel_id
          AND r.geom IS NULL
          -- Every present row resolving is not enough: if the row set is short
          -- of the members upstream says the relation has, the remaining rows
          -- all resolve and the extent is measured from an incomplete set.
          AND r.member_count = (SELECT count(*) FROM relation_member rm WHERE rm.rel_id = r.id)
          AND NOT EXISTS (
              SELECT 1 FROM relation_member rm
              LEFT JOIN osm_node n ON rm.type='n' AND n.id = rm.ref
              LEFT JOIN osm_way  w ON rm.type='w' AND w.id = rm.ref
              LEFT JOIN osm_relation c ON rm.type='r' AND c.id = rm.ref
              WHERE rm.rel_id = r.id
                AND (   (rm.type = 'n' AND n.id IS NULL)
                     OR (rm.type = 'w' AND (w.id IS NULL OR w.geom IS NULL))
                     OR (rm.type = 'r' AND (c.id IS NULL OR c.bbox IS NULL))
                     OR rm.type NOT IN ('n','w','r'))
          )
    """

    with conn.cursor() as cur:
        cur.execute(clear, () if ids is None else (list(ids),))
        total = 0
        while True:
            cur.execute(fill, params)
            n = cur.rowcount or 0
            if not n:
                return total
            total += n


# --- queue / held ---------------------------------------------------------

def enqueue(conn: psycopg.Connection, obj: DiffObject, sequence: int,
            *, due_immediately: bool = True) -> None:
    """Queue an object, recording the update sequence that first needed it.

    ``due_immediately`` resets an existing row's retry schedule (the normal case
    for a new minutely diff). Dependency discovery during a resolution passes
    False: a child already retrying should keep its backoff instead of being
    made due again by every parent that mentions it.
    """
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO enrichment_queue (key, version, first_seen)
               VALUES (%s, %s, %s)
               ON CONFLICT (key) DO UPDATE SET
                 version = GREATEST(enrichment_queue.version, EXCLUDED.version),
                 first_seen = LEAST(enrichment_queue.first_seen, EXCLUDED.first_seen),
                 next_try_at = CASE WHEN %s THEN now()
                                    ELSE enrichment_queue.next_try_at END""",
            (obj.key, obj.version, sequence, due_immediately),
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


# --- update statistics ----------------------------------------------------

def _update_stats(conn: psycopg.Connection, writable: list[DiffObject],
                  root_keys: set[str], existing: set[str],
                  payload_keys: set[str]) -> dict[str, int]:
    """What this diff changes, counted against the state before it is written.

    Two distinctions carry all of it:

    * **entity vs dependency** -- a root carries the filter tag and is the reason
      the dataset exists; everything else is there because something refers to
      it.
    * **new vs updated** -- whether the row was already present. An update to a
      row we already hold is applied exactly like a new one (`upsert` is an
      `ON CONFLICT DO UPDATE`), and until this table existed there was no record
      that it had happened at all.

    ``dependencies_*`` are asked of the entities written by this diff -- their
    distinct references, minus any that are themselves entities here, because a
    tagged sibling is not a dependency. Of those references:

    ``identified``  how many the update needed;
    ``present``     how many the database already held, asked *now*, because
                    once the writes land every one of them exists and the
                    question can no longer be answered;
    ``fetched``     the ones obtained out of band -- written by this diff but
                    absent from its own payload, i.e. produced by the resolver.

    A reference that was neither held nor resolvable is queued instead, and the
    worker credits it here when it is finally retrieved. So
    ``identified = present + fetched + still queued``, and the last term is the
    one that makes this a moving number.
    """
    counts = {"new_entities": 0, "updated_entities": 0,
              "new_dependencies": 0, "updated_dependencies": 0}
    entities: list[DiffObject] = []
    dependencies: list[DiffObject] = []
    for obj in writable:
        is_entity = obj.key in root_keys
        known = obj.key in existing
        if is_entity:
            entities.append(obj)
            counts["updated_entities" if known else "new_entities"] += 1
        else:
            dependencies.append(obj)
            counts["updated_dependencies" if known else "new_dependencies"] += 1

    entity_keys = {o.key for o in entities}
    needed = {r for o in entities for r in o.refs} - entity_keys
    identified = len(needed)
    present = identified
    if needed:
        present = identified - len(missing_refs(conn, sorted(needed)))
    counts["dependencies_identified"] = identified
    counts["dependencies_present"] = present
    counts["dependencies_fetched"] = sum(
        1 for o in dependencies
        if o.key in needed and o.key not in existing and o.key not in payload_keys
    )
    return counts


def _record_update(conn: psycopg.Connection, sequence: int, timestamp: str,
                   stats: dict[str, int], deleted: int) -> None:
    """Insert this diff's row. Called inside the write transaction, before the
    cursor, so a rolled-back diff leaves no claim about having been applied.

    ``dependencies_fetched`` is seeded with whatever this apply resolved out of
    band, and the worker increments it afterwards as the queue drains. A retry
    of the same sequence therefore keeps the larger of the two: writing the
    apply-time number unconditionally would erase minutes of attribution.
    """
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO update_log
                 (sequence, observed_at, new_entities, updated_entities,
                  new_dependencies, updated_dependencies,
                  dependencies_identified, dependencies_present,
                  dependencies_fetched, deleted)
               VALUES (%s, %s::timestamptz, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (sequence) DO UPDATE SET
                 observed_at = EXCLUDED.observed_at,
                 applied_at = now(),
                 new_entities = EXCLUDED.new_entities,
                 updated_entities = EXCLUDED.updated_entities,
                 new_dependencies = EXCLUDED.new_dependencies,
                 updated_dependencies = EXCLUDED.updated_dependencies,
                 dependencies_identified = EXCLUDED.dependencies_identified,
                 dependencies_present = EXCLUDED.dependencies_present,
                 dependencies_fetched = GREATEST(
                   update_log.dependencies_fetched, EXCLUDED.dependencies_fetched),
                 deleted = EXCLUDED.deleted""",
            (sequence, timestamp, stats["new_entities"], stats["updated_entities"],
             stats["new_dependencies"], stats["updated_dependencies"],
             stats["dependencies_identified"], stats["dependencies_present"],
             stats["dependencies_fetched"], deleted),
        )


# --- the entry point ------------------------------------------------------

def apply_diff(
    conn: psycopg.Connection,
    prefix: str,
    objects: list[DiffObject],
    sequence: int,
    timestamp: str,
    resolve: Resolver | None = None,
    target: str | None = None,
    queue_sequence: int | None = None,
    queue_due_now: bool = True,
) -> ApplyResult:
    """Apply one diff. Either the whole thing lands or none of it does.

    The planning phase decides what may be written; the write phase performs it.
    They are separated because the completeness rule needs to know what *will*
    exist, which is only answerable after resolution and after dropping objects
    that cannot be completed.

    When resolving a queued ``target``, ``queue_sequence`` is the update that
    originally needed it. Objects discovered to be missing are queued with that
    sequence so the dependency-fetch cost stays attributed to the right update,
    and with ``queue_due_now=False`` so a child already backing off keeps its
    schedule.
    """
    result = ApplyResult()
    deleted = deletes(objects)
    candidate_roots = roots(objects, prefix)
    known_roots = _retained_keys(conn, [o.key for o in objects])
    demoted = list(demotions(objects, prefix, known_roots))

    # Boundary: keep objects we already hold or that something references, and
    # anything a root in this diff needs. Everything else is planet-wide noise
    # and is dropped here -- that is why the database stays small.
    live_keys = [o.key for o in objects if o.action != "delete"]
    existing = _existing_keys(conn, live_keys)
    referenced = _referenced_keys(conn, live_keys)
    needed_by_roots = {r for o in candidate_roots for r in o.refs}
    # ``target`` is the object the caller explicitly resolved. Its whole
    # closure within the payload is writable, even when nothing in the database
    # references it yet: a queued dependency's payload carries no root, so the
    # boundary rule alone would discard the entire answer and the queue entry
    # would be retried forever, one API call at a time.
    wanted = set()
    if target is not None:
        payload = {o.key: o for o in objects if o.action != "delete"}
        wanted = {target}
        frontier = [target]
        while frontier:
            current = payload.get(frontier.pop())
            for ref in (current.refs if current is not None else ()):
                if ref in payload and ref not in wanted:
                    wanted.add(ref)
                    frontier.append(ref)

    candidates_to_write: list[DiffObject] = [
        o for o in objects
        if o.action != "delete"
        and o not in candidate_roots
        and (o.key in existing or o.key in referenced or o.key in needed_by_roots
             or o.key in wanted)
    ]

    # What will exist after this diff, so completeness can be judged without
    # writing first. A ref satisfied by an object in this same payload must not
    # be looked up in the database: it is not there yet, and treating it as
    # missing drops the object that needed it and re-queues it on every pass --
    # an enrichment loop that never converges while spending an API call a
    # minute. The ordered write loop below adds each object's key as it lands,
    # so an object that is itself dropped still fails its dependents.
    payload_keys = {o.key for o in candidates_to_write}
    referenced_anywhere = ({r for o in candidate_roots for r in o.refs}
                           | {r for o in candidates_to_write for r in o.refs})
    from_db = sorted(referenced_anywhere - payload_keys)
    missing_from_db = missing_refs(conn, from_db)
    will_exist: set[str] = (set(from_db) - set(missing_from_db))

    roots_unresolved: list[DiffObject] = []

    # Roots may need enrichment. A failure here is transient: hold and retry.
    # The resolver's output is *not* treated as available here: whether it can
    # actually be written is decided below, together with everything else.
    # For the fetch decision only: a ref carried by this payload counts as
    # answerable, because the fetch is what produced it. Whether it can actually
    # be written is still decided by the fixed-point loop below.
    available_for_fetch: set[str] = set(will_exist) | payload_keys

    for obj in candidate_roots:
        missing = [r for r in obj.refs if r not in available_for_fetch]
        if not missing:
            candidates_to_write.append(obj)
            continue
        if resolve is None:
            roots_unresolved.append(obj)
            continue
        try:
            resolved = resolve(missing)
        except Exception as exc:
            result.held.append(obj.key)
            hold(conn, obj.key, sequence, f"{type(exc).__name__}: {exc}")
            continue
        candidates_to_write.extend(resolved)
        available_for_fetch.update(o.key for o in resolved)
        candidates_to_write.append(obj)

    # Decide what is writable against what will actually exist.
    #
    # Order by dependency, not by kind then id: relations contain relations, and
    # a superroute sorted before its own members would be judged incomplete
    # every time it was resolved -- re-queued forever, one API call at a time.
    # Repeated passes over the remaining objects, adding each to the available
    # set as it becomes writable, is the fixed point.
    writable: list[DiffObject] = []
    remaining = list(candidates_to_write)
    while remaining:
        progressed = False
        deferred: list[DiffObject] = []
        for obj in remaining:
            if obj.kind == "node" or not [r for r in obj.refs if r not in will_exist]:
                writable.append(obj)
                will_exist.add(obj.key)
                progressed = True
            else:
                deferred.append(obj)
        remaining = deferred
        if not progressed:
            break

    queued_keys: set[str] = set()
    queue_seq = sequence if queue_sequence is None else queue_sequence

    def queue(obj: DiffObject) -> None:
        """Queue once, however many reasons to."""
        will_exist.discard(obj.key)              # it will not exist after this
        if obj.key in queued_keys:
            return
        queued_keys.add(obj.key)
        enqueue(conn, obj, queue_seq, due_immediately=queue_due_now)
        result.queued.append(obj.key)

    for obj in remaining:
        if obj.key in existing:
            result.held.append(obj.key)          # keep the stale-but-whole version
        queue(obj)
    for obj in roots_unresolved:
        queue(obj)

    writable_keys = {o.key for o in writable}
    result.applied = [o.key for o in candidate_roots if o.key in writable_keys]

    # Statistics for the update log, computed here because the question "was
    # this already in the database?" only has one honest answer before the
    # writes happen. A resolution pass is not a diff and does not get a row.
    stats = (None if target is not None
             else _update_stats(conn, writable, {o.key for o in candidate_roots},
                                existing, payload_keys))

    # Capture what could be orphaned *before* anything is mutated: the previous
    # members of every object this diff touches. Afterwards the edge rows are
    # gone and the question is unanswerable.
    orphan_candidates = _orphan_candidates(conn, deleted, demoted, writable,
                                           candidates_to_write)

    try:
        for obj in deleted:
            delete_object(conn, obj.kind, obj.object_id)
            result.deleted.append(obj.key)

        for obj in writable:
            upsert(conn, obj, prefix)

        for obj in demoted:
            _set_retained(conn, obj.kind, obj.object_id, False)
            result.demoted.append(obj.key)

        way_ids, rel_ids = _touched(conn, writable)
        rebuild_geometry(conn, way_ids)
        rebuild_relation_geometry(conn, rel_ids)
        if orphan_candidates is not None:
            result.collected = collect_mod.collect_candidates(conn, **orphan_candidates)
        if stats is not None:
            _record_update(conn, sequence, timestamp, stats, len(deleted))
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

    # Objects this diff writes are not candidates: they were written because
    # something references them. What can become unreachable are the *former*
    # members of anything whose references changed, plus deleted objects.
    for obj in deleted:
        {"node": node_ids, "way": way_ids, "relation": rel_ids}[obj.kind].add(obj.object_id)
    # Deleted objects count too: their members must be read now, because the
    # delete cascades the edge rows away before collection runs.
    touched_ways = {o.object_id for o in written if o.kind == "way"}
    touched_ways.update(o.object_id for o in deleted if o.kind == "way")
    touched_rels = {o.object_id for o in written if o.kind == "relation"}
    touched_rels.update(o.object_id for o in deleted if o.kind == "relation")
    for obj in demoted:
        {"node": node_ids, "way": way_ids, "relation": rel_ids}[obj.kind].add(obj.object_id)

    # Previous members of every way and relation this diff touches.
    if touched_ways:
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT node_id FROM way_node WHERE way_id = ANY(%s)",
                        (sorted(touched_ways),))
            node_ids.update(r[0] for r in cur.fetchall())
    if touched_rels:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT type, ref FROM relation_member WHERE rel_id = ANY(%s)",
                (sorted(touched_rels),),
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
