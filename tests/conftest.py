import os
import pytest

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")


def db_available() -> bool:
    if not DATABASE_URL:
        return False
    try:
        import psycopg
        with psycopg.connect(DATABASE_URL, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


requires_db = pytest.mark.skipif(
    not db_available(),
    reason="set TEST_DATABASE_URL to a PostGIS database to run database tests",
)


@pytest.fixture()
def conn():
    import psycopg
    from overpass_nextgen.db import reset_schema
    with psycopg.connect(DATABASE_URL, autocommit=True) as c:
        reset_schema(c)
        yield c


def shim_client(database_url: str | None = None):
    """A TestClient for the shim, used as a context manager.

    `TestClient(create_app(...))` on its own never runs the app's lifespan, so
    the connection pool it opens is never closed. With ~50 app instances across
    this suite that exhausted Postgres's 100-connection limit late in the run --
    surfacing as one unrelated test failing with "sorry, too many clients
    already", which looks like flakiness and is not.

    Entering the client runs startup and leaving it runs shutdown, where
    `api.create_app` closes the pool. Anything that needs a client should use
    this rather than constructing one directly.
    """
    from fastapi.testclient import TestClient
    from overpass_nextgen.shim.api import create_app

    return TestClient(create_app(database_url or DATABASE_URL))


@pytest.fixture()
def client(conn):
    """A shim client on the freshly truncated database, with the pool closed."""
    from overpass_nextgen.db import set_state
    set_state(conn, 7401202, "2026-12-04T22:14:33Z")
    conn.commit()
    with shim_client() as c:
        yield c
