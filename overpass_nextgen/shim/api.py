"""Overpass-compatible HTTP surface over PostGIS.

Kept deliberately small. The supported grammar is what the two deployed
consumers emit (see parser.py); anything else returns 400 with the construct
named. An empty result set for unsupported input would look like a valid answer
and leave the real cause undiscoverable.
"""

from __future__ import annotations

import math
from typing import Any

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from ..db import get_state
from ..inventory import database_report, queue_report
from ..usage import as_csv, daily as daily_usage, recent as recent_usage, summary as usage_summary
from . import dashboard, pages
from .parser import QueryError, parse
from . import sql as sqlmod

COPYRIGHT = (
    "The data included in this document is from www.openstreetmap.org. "
    "The data is made available under ODbL."
)
GENERATOR = "overpass-nextgen 1.0"
MAX_AREA_KM2 = 50_000_000


def _bbox_area_km2(bbox: tuple[float, float, float, float]) -> float:
    south, west, north, east = bbox
    height = 111.32 * abs(north - south)
    mid = math.radians((north + south) / 2)
    width = 111.32 * max(0.03, math.cos(mid)) * abs(east - west)
    return height * width


def _check_area(query) -> str | None:
    for selector in query.selectors:
        if selector.bbox and _bbox_area_km2(selector.bbox) > MAX_AREA_KM2:
            return (
                f"query rejected: bbox area exceeds {MAX_AREA_KM2:,} km2. "
                "Narrow the bounding box."
            )
    return None


def _envelope(state) -> dict[str, Any]:
    timestamp = ""
    if state:
        timestamp = state[1].strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"timestamp_osm_base": timestamp, "copyright": COPYRIGHT}


def _element(kind: str, row) -> dict[str, Any]:
    object_id, tags, lat, lon, minlat, minlon, maxlat, maxlon = row
    element: dict[str, Any] = {"type": kind, "id": object_id, "tags": tags or {}}
    if kind == "node":
        element["lat"] = lat
        element["lon"] = lon
    else:
        element["center"] = {"lat": lat, "lon": lon}
        element["bounds"] = {
            "minlat": minlat, "minlon": minlon, "maxlat": maxlat, "maxlon": maxlon,
        }
    return element


def create_app(database_url: str) -> FastAPI:
    app = FastAPI(title="overpass-nextgen shim")

    def connect():
        return psycopg.connect(database_url, autocommit=True)

    async def interpret(request: Request):
        data = request.query_params.get("data")
        if not data:
            form = await request.form()
            data = form.get("data")
        if not data:
            return JSONResponse(
                {"remark": "missing 'data' parameter"}, status_code=400
            )
        try:
            query = parse(data)
        except QueryError as exc:
            return JSONResponse({"remark": f"parse error: {exc}"}, status_code=400)

        area_error = _check_area(query)
        if area_error:
            return JSONResponse({"remark": area_error}, status_code=400)

        try:
            with connect() as conn:
                state = get_state(conn)
                envelope = _envelope(state)
                if query.output == "count":
                    return JSONResponse(_count_body(conn, query, envelope))
                return JSONResponse(_elements_body(conn, query, envelope))
        except psycopg.Error as exc:
            return JSONResponse(
                {"remark": f"database error: {type(exc).__name__}"}, status_code=503
            )

    def _count_body(conn, query, envelope):
        totals = {"node": 0, "way": 0, "relation": 0}
        for statement in sqlmod.build_count(query):
            with conn.cursor() as cur:
                cur.execute(statement.sql, statement.params)
                totals[statement.kind] = int(cur.fetchone()[0])
        total = sum(totals.values())
        return {
            "version": 0.6,
            "generator": GENERATOR,
            "osm3s": envelope,
            "elements": [
                {
                    "type": "count",
                    "id": 0,
                    "tags": {
                        "nodes": str(totals["node"]),
                        "ways": str(totals["way"]),
                        "relations": str(totals["relation"]),
                        "total": str(total),
                    },
                }
            ],
        }

    def _elements_body(conn, query, envelope):
        elements = []
        for statement in sqlmod.build_elements(query):
            with conn.cursor() as cur:
                cur.execute(statement.sql, statement.params)
                for row in cur.fetchall():
                    elements.append(_element(statement.kind, row))
        if query.limit is not None:
            elements = elements[: query.limit]
        return {
            "version": 0.6,
            "generator": GENERATOR,
            "osm3s": envelope,
            "elements": elements,
        }

    @app.get("/api/interpreter")
    async def interpret_get(request: Request):
        return await interpret(request)

    @app.post("/api/interpreter")
    async def interpret_post(request: Request):
        return await interpret(request)

    @app.get("/healthz")
    async def healthz():
        try:
            with connect() as conn:
                get_state(conn)
            return PlainTextResponse("ok")
        except Exception:
            return PlainTextResponse("database unavailable", status_code=503)

    def _usage():
        with connect() as conn:
            return usage_summary(conn), daily_usage(conn), recent_usage(conn, limit=500)

    @app.get("/dashboard")
    async def dashboard_page():
        try:
            summary, per_day, rows = _usage()
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)
        return HTMLResponse(dashboard.render(summary, per_day, rows))

    def _report(collector):
        with connect() as conn:
            return collector(conn)

    @app.get("/queue")
    async def queue_page():
        try:
            return HTMLResponse(pages.render_queue(_report(queue_report)))
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)

    @app.get("/database")
    async def database_page():
        try:
            return HTMLResponse(pages.render_database(_report(database_report)))
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)

    @app.get("/api/queue.json")
    async def queue_json():
        try:
            return JSONResponse(_report(queue_report))
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)

    @app.get("/api/database.json")
    async def database_json():
        try:
            return JSONResponse(_report(database_report))
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)

    @app.get("/api/usage")
    async def usage_json():
        try:
            summary, per_day, _ = _usage()
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)
        return JSONResponse({"summary": summary, "daily": per_day})

    @app.get("/api/usage.json")
    async def usage_json_alias():
        return await usage_json()

    @app.get("/api/usage.csv")
    async def usage_csv():
        try:
            _, _, rows = _usage()
        except psycopg.Error:
            return PlainTextResponse("database unavailable", status_code=503)
        return PlainTextResponse(
            as_csv(rows),
            headers={"Content-Disposition": 'attachment; filename="osm-api-usage.csv"'},
            media_type="text/csv",
        )

    @app.get("/api/status")
    async def status():
        try:
            with connect() as conn:
                state = get_state(conn)
            if not state:
                return PlainTextResponse("no replication state", status_code=503)
            sequence, timestamp = state
            body = (
                f"Connected as: overpass-nextgen\n"
                f"Current time: {timestamp:%Y-%m-%dT%H:%M:%SZ}\n"
                f"Sequence: {sequence}\n"
            )
            return PlainTextResponse(body)
        except Exception:
            return PlainTextResponse("database unavailable", status_code=503)

    return app
