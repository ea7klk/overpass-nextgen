"""Dependency collection: remove objects no root can reach any more.

Collecting too little leaks disk and breaks the "only radio objects and their
closures" contract. Collecting too much destroys data that will never come back,
because the object may never appear in another diff.

Order is load-bearing. Relations may contain relations, so that pass iterates to
a fixed point. Ways and nodes then need one pass each: nothing lower in the
dependency order can orphan something above it.
"""

from __future__ import annotations

from typing import Iterable

import psycopg

MAX_RELATION_ROUNDS = 32


def collect_relations(conn: psycopg.Connection) -> int:
    """Delete orphaned relations, iterating until a fixed point. Returns count."""
    total = 0
    with conn.cursor() as cur:
        for _ in range(MAX_RELATION_ROUNDS):
            cur.execute(
                """DELETE FROM osm_relation r
                   WHERE NOT r.retained
                     AND NOT EXISTS (SELECT 1 FROM relation_member m
                                     WHERE m.type = 'r' AND m.ref = r.id)"""
            )
            deleted = cur.rowcount or 0
            total += deleted
            if deleted == 0:
                return total
    raise RuntimeError(
        f"relation collection did not reach a fixed point in {MAX_RELATION_ROUNDS} rounds"
    )


def collect_ways(conn: psycopg.Connection) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """DELETE FROM osm_way w
               WHERE NOT w.retained
                 AND NOT EXISTS (SELECT 1 FROM relation_member m
                                 WHERE m.type = 'w' AND m.ref = w.id)"""
        )
        return cur.rowcount or 0


def collect_nodes(conn: psycopg.Connection) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """DELETE FROM osm_node n
               WHERE NOT n.retained
                 AND NOT EXISTS (SELECT 1 FROM way_node wn WHERE wn.node_id = n.id)
                 AND NOT EXISTS (SELECT 1 FROM relation_member m
                                 WHERE m.type = 'n' AND m.ref = n.id)"""
        )
        return cur.rowcount or 0


def collect(conn: psycopg.Connection) -> dict[str, int]:
    """Collect in reverse dependency order. Call inside the writing transaction."""
    return {
        "relations": collect_relations(conn),
        "ways": collect_ways(conn),
        "nodes": collect_nodes(conn),
    }


# --- sweep: a safety net, never the mechanism ----------------------------

def sweep(conn: psycopg.Connection) -> dict[str, int]:
    """Count unreachable objects and dangling references. Must all be zero."""
    out: dict[str, int] = {}
    with conn.cursor() as cur:
        cur.execute(
            """SELECT count(*) FROM osm_node n
               WHERE NOT n.retained
                 AND NOT EXISTS (SELECT 1 FROM way_node w WHERE w.node_id = n.id)
                 AND NOT EXISTS (SELECT 1 FROM relation_member m
                                 WHERE m.type='n' AND m.ref = n.id)"""
        )
        out["orphan_nodes"] = int(cur.fetchone()[0])
        cur.execute(
            """SELECT count(*) FROM osm_way w
               WHERE NOT w.retained
                 AND NOT EXISTS (SELECT 1 FROM relation_member m
                                 WHERE m.type='w' AND m.ref = w.id)"""
        )
        out["orphan_ways"] = int(cur.fetchone()[0])
        cur.execute(
            """SELECT count(*) FROM osm_relation r
               WHERE NOT r.retained
                 AND NOT EXISTS (SELECT 1 FROM relation_member m
                                 WHERE m.type='r' AND m.ref = r.id)"""
        )
        out["orphan_relations"] = int(cur.fetchone()[0])
        cur.execute(
            """SELECT count(*) FROM way_node wn
               LEFT JOIN osm_node n ON n.id = wn.node_id WHERE n.id IS NULL"""
        )
        out["dangling_node_refs"] = int(cur.fetchone()[0])
        cur.execute(
            """SELECT count(*) FROM osm_way w
               WHERE w.retained AND w.geom IS NULL"""
        )
        out["retained_ways_without_geometry"] = int(cur.fetchone()[0])
        # relation_member.ref is polymorphic (type + ref), so no foreign key can
        # enforce it: deleting a way leaves its member rows pointing at nothing
        # unless they are cleared. This is corruption wherever it appears.
        cur.execute(
            """SELECT count(*) FROM relation_member m
               LEFT JOIN osm_node n ON m.type='n' AND n.id = m.ref
               LEFT JOIN osm_way  w ON m.type='w' AND w.id = m.ref
               LEFT JOIN osm_relation r ON m.type='r' AND r.id = m.ref
               WHERE (m.type='n' AND n.id IS NULL)
                  OR (m.type='w' AND w.id IS NULL)
                  OR (m.type='r' AND r.id IS NULL)
                  OR m.type NOT IN ('n','w','r')"""
        )
        out["dangling_relation_members"] = int(cur.fetchone()[0])
        # A retained root with no geometry is not corruption -- it is a root
        # whose closure is still outstanding, and it is deliberately invisible
        # rather than served with a bbox measured from the wrong member set.
        cur.execute("SELECT count(*) FROM osm_relation r WHERE r.retained AND r.geom IS NULL")
        out["unresolved_retained_relations"] = int(cur.fetchone()[0])
    return out


# --- incremental collection ----------------------------------------------
#
# The full scan above costs ~4.5 s on the real dataset because it checks every
# row. It is the right tool for the daily audit and the wrong tool for a diff.
#
# For a diff, only objects that could have lost their *last* referrer need
# checking: the previous members of whatever was deleted or whose references
# changed. That set is bounded by the diff, not by the database.
#
# The cascade still has to run in dependency order, and deleting a relation can
# orphan its member ways, whose deletion can orphan their nodes -- so candidates
# are expanded as the pass proceeds.


def collect_candidates(
    conn: psycopg.Connection,
    *,
    node_ids: Iterable[int] = (),
    way_ids: Iterable[int] = (),
    rel_ids: Iterable[int] = (),
) -> dict[str, int]:
    """Collect among the given candidates only. Call inside the write transaction."""
    nodes = set(node_ids)
    ways = set(way_ids)
    rels = set(rel_ids)
    deleted = {"relations": 0, "ways": 0, "nodes": 0}

    # Relations first, iterating: an orphaned relation orphans its members.
    frontier = set(rels)
    while frontier:
        # Members must be read *before* the delete: relation_member rows cascade
        # away with their relation, so afterwards there is nothing left to read.
        doomed_ways = _members_of(conn, frontier, "w")
        doomed_rels = _members_of(conn, frontier, "r")
        gone = _delete_relations(conn, frontier)
        deleted["relations"] += len(gone)
        if not gone:
            break
        ways.update(doomed_ways)
        frontier = doomed_rels - gone

    if ways:
        doomed = _delete_ways(conn, ways)      # captures node ids before edges cascade
        deleted["ways"] += len(doomed)
        for member_nodes in doomed.values():
            nodes.update(member_nodes)

    if nodes:
        deleted["nodes"] += len(_delete_nodes(conn, nodes))

    return deleted


def _members_of(conn, rel_ids, kind: str) -> set[int]:
    if not rel_ids:
        return set()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT ref FROM relation_member WHERE type = %s AND rel_id = ANY(%s)",
            (kind, sorted(rel_ids)),
        )
        return {row[0] for row in cur.fetchall()}


def _delete_relations(conn, candidates) -> set[int]:
    candidates = list(candidates)
    if not candidates:
        return set()
    with conn.cursor() as cur:
        cur.execute(
            """DELETE FROM osm_relation r
               WHERE r.id = ANY(%s) AND NOT r.retained
                 AND NOT EXISTS (SELECT 1 FROM relation_member m
                                 WHERE m.type = 'r' AND m.ref = r.id)
               RETURNING r.id""",
            (candidates,),
        )
        return {row[0] for row in cur.fetchall()}


def _delete_ways(conn, candidates) -> dict[int, set[int]]:
    """Delete orphaned candidate ways, returning their node ids before the edges go."""
    candidates = list(candidates)
    if not candidates:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """SELECT w.id, array_agg(wn.node_id)
               FROM osm_way w JOIN way_node wn ON wn.way_id = w.id
               WHERE w.id = ANY(%s) AND NOT w.retained
                 AND NOT EXISTS (SELECT 1 FROM relation_member m
                                 WHERE m.type = 'w' AND m.ref = w.id)
               GROUP BY w.id""",
            (candidates,),
        )
        doomed = {row[0]: set(row[1]) for row in cur.fetchall()}
        if doomed:
            cur.execute("DELETE FROM osm_way WHERE id = ANY(%s)", (list(doomed),))
    return doomed


def _delete_nodes(conn, candidates) -> set[int]:
    candidates = list(candidates)
    if not candidates:
        return set()
    with conn.cursor() as cur:
        cur.execute(
            """DELETE FROM osm_node n
               WHERE n.id = ANY(%s) AND NOT n.retained
                 AND NOT EXISTS (SELECT 1 FROM way_node wn WHERE wn.node_id = n.id)
                 AND NOT EXISTS (SELECT 1 FROM relation_member m
                                 WHERE m.type = 'n' AND m.ref = n.id)
               RETURNING n.id""",
            (candidates,),
        )
        return {row[0] for row in cur.fetchall()}
