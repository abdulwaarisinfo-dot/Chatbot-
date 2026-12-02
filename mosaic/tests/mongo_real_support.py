"""Shared helpers for tests that need a REAL MongoDB replica set (env MONGODB_TEST_URI).
Safety: every test gets its own database named mosaic_test_<random> (the tests set MONGODB_DB themselves), and that database is dropped afterwards.
The URI's own default database is never used, so an existing database cannot be touched. Never point this at production."""
import os
import uuid

import pytest

REAL_URI = os.environ.get("MONGODB_TEST_URI", "")
BLOCKED = "BLOCKED: MONGODB_TEST_URI is not set, so no real MongoDB replica set is available; these tests have NOT run (not passed, not failed)"
needs_real = pytest.mark.skipif(not REAL_URI, reason=BLOCKED)
REAL_PARAM = pytest.param("REAL_MONGODB", marks=needs_real, id="REAL_MONGODB")


class RealDb:
    def __init__(self, monkeypatch):
        self.name = f"mosaic_test_{uuid.uuid4().hex[:12]}"
        monkeypatch.setenv("MONGODB_DB", self.name)
        self.uri = REAL_URI
        from app import mongo_sql
        self.client = mongo_sql._client(REAL_URI)
        hello = self.client.admin.command("hello")
        assert hello.get("setName") or hello.get("msg") == "isdbgrid", "MONGODB_TEST_URI must point at a replica set (or mongos): transactions need one"

    def drop(self):
        self.client.drop_database(self.name)


@pytest.fixture
def real_db(monkeypatch):
    if not REAL_URI:
        pytest.skip(BLOCKED)
    from app import db
    r = RealDb(monkeypatch)
    db.migrate(r.uri)
    yield r
    r.drop()
