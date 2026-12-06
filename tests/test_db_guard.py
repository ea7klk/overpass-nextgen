"""The destructive path checks where it is pointed.

The test database lives on the same PostGIS server as production — the same
service, a different database name. A `TEST_DATABASE_URL` with `_test` missing
therefore points at the system of record, and the first test that uses the
`conn` fixture would truncate 6.7M objects. There is no way back from that
except a re-bootstrap, and the local planet PBF was deleted on 2026-12-06.

This file deliberately has no `requires_db` mark: the guard is a pure function
and must be checked even where no database is reachable.
"""
import pytest

from overpass_nextgen.db import NotATestDatabase, check_test_database


@pytest.mark.parametrize("name", ["nextgen", "nextgen_prod", "postgres", "nextgen_test2"])
def test_refuses_anything_not_named_as_a_test_database(name):
    with pytest.raises(NotATestDatabase, match="refusing to empty"):
        check_test_database(name)


@pytest.mark.parametrize("name", ["nextgen_test", "nextgen_2_test", "overpass_test"])
def test_allows_test_databases(name):
    check_test_database(name)
