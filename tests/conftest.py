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
