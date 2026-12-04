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
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from ..db import get_state
from ..inventory import database_report, queue_report
from ..usage import as_csv, daily as daily_usage, recent as recent_usage, summary as usage_summary
from . import dashboard, pages
from .ql import Out, QueryError, Recurse, Select, SetRef, Union, parse
from .serialise import count_json, count_xml, run as run_program, to_json, to_xml

COPYRIGHT = (
    "The data included in this document is from www.openstreetmap.org. "
    "The data is made available under ODbL."
)
MAX_AREA_KM2 = 50_000_000


def _bbox_area_km2(bbox: tuple[float, float, float, float]) -> float:
    south, west, north, east = bbox
    height = 111.32 * abs(north - south)
    mid = math.radians((north + south) / 2)
    width = 111.32 * max(0.03, math.cos(mid)) * abs(east - west)
    return height * width


def _bboxes(statements) -> list:
    """Every explicit bounding box in the program, at any nesting depth."""
    found = []
    for statement in statements:
        if isinstance(statement, Select) and statement.bbox:
            found.append(statement.bbox)
        elif isinstance(statement, Union):
            found.extend(_bboxes(statement.branches))
    return found


def _check_area(program) -> str | None:
    for bbox in _bboxes(program.statements):
        if _bbox_area_km2(bbox) > MAX_AREA_KM2:
            return (
                f"query rejected: bbox area exceeds {MAX_AREA_KM2:,} km2. "
                "Narrow the bounding box."
            )
    return None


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
            program = parse(data)
        except QueryError as exc:
            return JSONResponse({"remark": f"parse error: {exc}"}, status_code=400)

        area_error = _check_area(program)
        if area_error:
            return JSONResponse({"remark": area_error}, status_code=400)

        try:
            with connect() as conn:
                state = get_state(conn)
                timestamp = state[1].strftime("%Y-%m-%dT%H:%M:%SZ") if state else ""
                result = run_program(conn, program)
        except psycopg.Error as exc:
            return JSONResponse(
                {"remark": f"database error: {type(exc).__name__}"}, status_code=503
            )

        if program.out_format == "xml":
            body = (count_xml(result.counts, timestamp) if result.count
                    else to_xml(result.elements, timestamp, result.modes))
            return Response(body, media_type="application/osm3s+xml")
        if result.count:
            return JSONResponse(count_json(result.counts, timestamp))
        return JSONResponse(to_json(result.elements, timestamp, result.modes))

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
