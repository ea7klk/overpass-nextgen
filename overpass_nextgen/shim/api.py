"""Overpass-compatible HTTP surface over PostGIS.

Kept deliberately small. The supported grammar is what the two deployed
consumers emit (see parser.py); anything else returns 400 with the construct
named. An empty result set for unsupported input would look like a valid answer
and leave the real cause undiscoverable.
"""

from __future__ import annotations

import math
from contextlib import contextmanager
from typing import Any

import psycopg
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from psycopg_pool import ConnectionPool

from pathlib import Path

from ..db import get_state
from ..inventory import (database_report, growth_report, queue_report,
                         record_sample, updates_report)
from ..usage import (as_csv, daily as daily_usage, recent as recent_usage,
                     summary as usage_summary)
from ..overpass_usage import (as_csv as overpass_csv,
                              daily as daily_overpass,
                              recent as recent_overpass,
                              summary as overpass_summary)
from . import dashboard, pages
from .compression import MIN_SIZE, choose_encoding, compress
from .geojson import build as build_geojson
from .ql import Out, QueryError, Recurse, Select, SetRef, Union, parse
from .serialise import (count_json, count_xml, run as run_program, select_ids,
                        to_json, to_xml)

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


def open_pool(database_url: str) -> ConnectionPool:
    """One pool per process.

    Opening a connection per request cost 9 ms and, worse, meant every request
    paid TCP and authentication to the database for a query that takes 28 ms.
    The pool is created once and shared; ``min_size`` keeps a few warm.
    """
    # Opened eagerly here rather than in a startup hook. A pool that only opens
    # on the ASGI lifespan event turns every request into PoolClosed if the app
    # is served without one -- a 503 that looks like a database outage and is
    # not. Opening in the constructor makes the ordering irrelevant.
    #
    # min_size is 0 so constructing the app does not reserve connections it may
    # never use -- a test suite that builds dozens of apps would otherwise
    # exhaust Postgres's connection limit before running a single query. A
    # request that needs a connection gets one, and the pool keeps it after.
    pool = ConnectionPool(
        database_url,
        min_size=0,
        max_size=32,
        timeout=30,
        open=True,
        kwargs={"autocommit": True},
    )
    return pool


class CompressionMiddleware:
    """Compress JSON and XML responses the client can decode.

    Starlette's own GZipMiddleware only does gzip. Brotli is measurably better
    on this payload -- 2.08 MiB against 2.23 MiB, in 190 ms against 272 ms -- so
    it is offered first and gzip kept as the fallback.

    Written as raw ASGI rather than a BaseHTTPMiddleware because the body has to
    be buffered anyway to know its size, and BaseHTTPMiddleware adds a task and
    an extra copy per response -- on a 12 MiB body that is real.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        encoding = choose_encoding(headers.get("accept-encoding"))

        start: Message | None = None
        chunks: list[bytes] = []

        async def capture(message: Message) -> None:
            nonlocal start
            if message["type"] == "http.response.start":
                start = message
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if message.get("more_body"):
                    return
                await self._finish(start, chunks, encoding, send)

        await self.app(scope, receive, capture)

    async def _finish(self, start, chunks, encoding, send) -> None:
        body = b"".join(chunks)
        response_headers = Headers(raw=start["headers"]) if start else Headers()
        already = response_headers.get("content-encoding")
        compressible = (
            encoding is not None
            and already is None
            and len(body) >= MIN_SIZE
            and not response_headers.get("content-disposition")
        )

        if compressible:
            # Off the event loop: 190 ms of brotli inline would serialise the
            # whole shim, which is the defect the threadpool already fixed for
            # database work.
            packed = await run_in_threadpool(compress, encoding, body)
            if len(packed) < len(body):
                body = packed
            else:
                compressible = False

        raw = [(b"content-length", str(len(body)).encode())]
        for key, value in (start["headers"] if start else []):
            lowered = key.lower()
            if lowered in (b"content-length", b"transfer-encoding", b"content-encoding"):
                continue
            raw.append((key, value))
        if compressible:
            raw.append((b"content-encoding", encoding.encode()))
        # Appended to whatever Vary already says -- CORS sets Vary: Origin, and
        # there may be several. A shared cache that sees only Origin can hand a
        # brotli body to a client that cannot decode it, which presents as a
        # blank page rather than an error.
        existing = [v for k, v in raw if k.lower() == b"vary"]
        raw = [(k, v) for k, v in raw if k.lower() != b"vary"]
        joined = b", ".join(existing + [b"Accept-Encoding"])
        raw.append((b"vary", joined))

        await send({"type": "http.response.start",
                    "status": start["status"] if start else 200,
                    "headers": raw})
        await send({"type": "http.response.body", "body": body})


FAVICON_PATH = Path(__file__).with_name("static") / "favicon.ico"


def create_app(database_url: str) -> FastAPI:
    app = FastAPI(title="overpass-nextgen shim")

    # The map is served from a different hostname than the shim, so every
    # request it makes is cross-origin. Without this the browser discards the
    # response: the page renders, the map stays empty, and the failure is
    # invisible to the server. Matches what Overpass itself sends -- the data is
    # public and read-only, and no credentials are involved.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
        max_age=600,
    )

    # Responses are megabytes of coordinates; compress them. A middleware rather
    # than per-endpoint code because every JSON and XML answer benefits and the
    # rule is the same everywhere: compress when the client said it can decode
    # the result, and never below MIN_SIZE.
    app.add_middleware(CompressionMiddleware)

    pool = open_pool(database_url)
    app.state.pool = pool

    @app.on_event("shutdown")
    async def _close_pool() -> None:
        pool.close()

    # The icon is read once, at startup, and held in memory: it is 15 KB and
    # every page load asks for it. Read eagerly so a packaging mistake (the file
    # missing from an image) fails at boot rather than as a 500 on a favicon.
    icon_bytes = FAVICON_PATH.read_bytes()

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        # Cached hard: the bytes never change within a release, and browsers ask
        # for this on every navigation.
        return Response(icon_bytes, media_type="image/x-icon",
                        headers={"Cache-Control": "public, max-age=604800"})

    @contextmanager
    def connect():
        with pool.connection() as conn:
            yield conn

    def blocking(fn):
        """Run a blocking database function off the event loop.

        psycopg is synchronous. Calling it directly inside an ``async def``
        blocks the loop, so the server serves exactly one request at a time --
        measured at ~36 req/s flat from 10 to 100 concurrent users. Starlette's
        threadpool gives each request its own thread, and the pool bounds how
        many of those can be inside the database at once.
        """
        return run_in_threadpool(fn)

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

        def work():
            with connect() as conn:
                state = get_state(conn)
                timestamp = state[1].strftime("%Y-%m-%dT%H:%M:%SZ") if state else ""
                return timestamp, run_program(conn, program)

        try:
            timestamp, result = await run_in_threadpool(work)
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

    async def geojson(request: Request):
        """The same query, answered as a GeoJSON FeatureCollection.

        A rendering format rather than a document format: the client hands it
        straight to Leaflet. The Overpass JSON shape has to be converted first,
        and the converter both maps use is quadratic in relation member count --
        113 s for the Germany view, against 143 ms to parse the equivalent
        GeoJSON. See geojson.py.
        """
        data = request.query_params.get("data")
        if not data:
            form = await request.form()
            data = form.get("data")
        if not data:
            return JSONResponse({"remark": "missing 'data' parameter"}, status_code=400)
        try:
            program = parse(data)
        except QueryError as exc:
            return JSONResponse({"remark": f"parse error: {exc}"}, status_code=400)

        if any(isinstance(st, Out) and "count" in st.modes for st in program.statements):
            # There is nothing to draw in a count. Saying so is better than
            # returning an empty FeatureCollection that looks like "no results".
            return JSONResponse(
                {"remark": "out count has no geometry; ask /api/interpreter for counts"},
                status_code=400)

        area_error = _check_area(program)
        if area_error:
            return JSONResponse({"remark": area_error}, status_code=400)

        def work():
            with connect() as conn:
                state = get_state(conn)
                timestamp = state[1].strftime("%Y-%m-%dT%H:%M:%SZ") if state else ""
                modes, ids, extent = select_ids(conn, program)
                return timestamp, build_geojson(conn, ids, modes or ("geom",), extent, timestamp)

        try:
            timestamp, body = await run_in_threadpool(work)
        except psycopg.Error as exc:
            return JSONResponse(
                {"remark": f"database error: {type(exc).__name__}"}, status_code=503
            )
        return Response(body, media_type="application/geo+json")

    @app.get("/api/geojson")
    async def geojson_get(request: Request):
        return await geojson(request)

    @app.post("/api/geojson")
    async def geojson_post(request: Request):
        return await geojson(request)

    # Overpass Turbo takes the server as a base URL and appends "interpreter"
    # itself (fetch(`${server}interpreter`)). A user who pastes the complete
    # interpreter endpoint into Turbo's Server field therefore asks for
    # /api/interpreterinterpreter (or /api/interpreter/interpreter with a
    # trailing slash), which used to be a 404. Serve those common spellings as
    # aliases of the interpreter; the canonical path stays /api/interpreter and
    # Turbo's documented server value is https://overpass-next.ea7klk.es/api/.
    @app.get("/api/interpreter")
    @app.get("/api/interpreter/")
    @app.get("/api/interpreter/interpreter")
    @app.get("/api/interpreterinterpreter")
    @app.get("/apiinterpreter")
    @app.get("/interpreter")
    async def interpret_get(request: Request):
        return await interpret(request)

    @app.post("/api/interpreter")
    @app.post("/api/interpreter/")
    @app.post("/api/interpreter/interpreter")
    @app.post("/api/interpreterinterpreter")
    @app.post("/apiinterpreter")
    @app.post("/interpreter")
    async def interpret_post(request: Request):
        return await interpret(request)

    @app.get("/healthz")
    async def healthz():
        try:
            await run_in_threadpool(lambda: _probe())
            return PlainTextResponse("ok")
        except Exception:
            return PlainTextResponse("database unavailable", status_code=503)

    def _probe():
        with connect() as conn:
            get_state(conn)

    def _usage_old():
        with connect() as conn:
            return usage_summary(conn), daily_usage(conn), recent_usage(conn, limit=500)

    def _usage_overpass():
        with connect() as conn:
            return (overpass_summary(conn), daily_overpass(conn),
                    recent_overpass(conn, limit=500))

    @app.get("/dashboard")
    async def dashboard_page():
        try:
            summary, per_day, rows = await run_in_threadpool(_usage_overpass)
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)
        return HTMLResponse(dashboard.render_overpass(summary, per_day, rows))

    @app.get("/usage-old")
    async def usage_old_page():
        try:
            summary, per_day, rows = await run_in_threadpool(_usage_old)
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)
        return HTMLResponse(dashboard.render_old(summary, per_day, rows))

    def _report(collector):
        def go():
            with connect() as conn:
                return collector(conn)
        return go

    def _range_key(request: Request) -> str:
        """A range a stranger can type. Unknown means "all", not a 500."""
        allowed = {"all", "30d", "7d", "24h"}
        value = request.query_params.get("range", "all")
        return value if value in allowed else "all"

    def _database_with_growth(range_key: str):
        def go():
            with connect() as conn:
                report = database_report(conn)
                # Sampling here as well as in the worker keeps the graph alive
                # while the worker is stopped -- during a bootstrap, or between a
                # merge and a rollout -- and makes each page view a second pair
                # of eyes on the size. The insert is throttled, so a burst of
                # readers costs an index probe each, not a sample each.
                try:
                    record_sample(conn, "page", min_interval_seconds=600)
                    conn.commit()
                except psycopg.Error:
                    conn.rollback()
                report["growth"] = growth_report(conn, range_key)
                return report
        return go

    @app.get("/queue")
    async def queue_page():
        try:
            return HTMLResponse(pages.render_queue(
                await run_in_threadpool(_report(queue_report))))
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)

    @app.get("/database")
    async def database_page(request: Request):
        try:
            return HTMLResponse(pages.render_database(
                await run_in_threadpool(_database_with_growth(_range_key(request)))))
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)

    def _page_number(request: Request) -> int:
        """A page argument a stranger can type. Junk means page one, not a 500."""
        try:
            return max(1, int(request.query_params.get("page", "1")))
        except (TypeError, ValueError):
            return 1

    @app.get("/updates")
    async def updates_page(request: Request):
        page = _page_number(request)

        def read():
            with connect() as conn:
                return updates_report(conn, page=page)
        try:
            return HTMLResponse(pages.render_updates(await run_in_threadpool(read)))
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)

    @app.get("/api/updates.json")
    async def updates_json(request: Request):
        page = _page_number(request)

        def read():
            with connect() as conn:
                return updates_report(conn, page=page)
        try:
            return JSONResponse(await run_in_threadpool(read))
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)

    @app.get("/api/queue.json")
    async def queue_json():
        try:
            return JSONResponse(await run_in_threadpool(_report(queue_report)))
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)

    @app.get("/api/database.json")
    async def database_json(request: Request):
        try:
            return JSONResponse(await run_in_threadpool(
                _database_with_growth(_range_key(request))))
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)

    @app.get("/api/growth.json")
    async def growth_json(request: Request):
        def read():
            with connect() as conn:
                return growth_report(conn, _range_key(request))
        try:
            return JSONResponse(await run_in_threadpool(read))
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)

    @app.get("/api/usage")
    async def usage_json():
        try:
            summary, per_day, _ = await run_in_threadpool(_usage_overpass)
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)
        return JSONResponse({"summary": summary, "daily": per_day})

    @app.get("/api/usage.json")
    async def usage_json_alias():
        return await usage_json()

    @app.get("/api/usage.csv")
    async def usage_csv():
        try:
            _, _, rows = await run_in_threadpool(_usage_overpass)
        except psycopg.Error:
            return PlainTextResponse("database unavailable", status_code=503)
        return PlainTextResponse(
            overpass_csv(rows),
            headers={"Content-Disposition": 'attachment; filename="overpass-usage.csv"'},
            media_type="text/csv",
        )

    @app.get("/api/usage-old.json")
    async def usage_old_json():
        try:
            summary, per_day, _ = await run_in_threadpool(_usage_old)
        except psycopg.Error:
            return JSONResponse({"remark": "database unavailable"}, status_code=503)
        return JSONResponse({"summary": summary, "daily": per_day})

    @app.get("/api/usage-old.csv")
    async def usage_old_csv():
        try:
            _, _, rows = await run_in_threadpool(_usage_old)
        except psycopg.Error:
            return PlainTextResponse("database unavailable", status_code=503)
        return PlainTextResponse(
            as_csv(rows),
            headers={"Content-Disposition": 'attachment; filename="osm-api-usage.csv"'},
            media_type="text/csv",
        )

    @app.get("/api/status")
    async def status():
        def read_state():
            with connect() as conn:
                return get_state(conn)
        try:
            state = await run_in_threadpool(read_state)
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
