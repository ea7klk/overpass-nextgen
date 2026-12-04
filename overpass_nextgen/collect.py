"""Dependency collection: remove objects no root can reach any more.

Collecting too little leaks disk and breaks the "only radio objects and their
closures" contract. Collecting too much destroys data that will never come back,
because the object may never appear in another diff.

Order is load-bearing. Relations may contain relations, so that pass iterates to
a fixed point. Ways and nodes then need one pass each: nothing lower in the
dependency order can orphan something above it.
"""

from __future__ import annotations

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
    return out
