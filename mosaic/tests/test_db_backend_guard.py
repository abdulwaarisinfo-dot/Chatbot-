"""MongoDB is the production database and SQLite never silently takes over. TESTED LOCALLY. The Mongo side uses the in-memory MOCK (tests/fakemongo.py) because no real server is reachable here,
so these tests prove the APP never falls back to SQLite; they say nothing about a real MongoDB server (that is the 71-case real-Mongo suite)."""
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import httpx2 as httpx
from conftest import Client, handler
from starlette.testclient import TestClient
from test_prod_config import prod

from app import db, mongo_sql
from app.config import Settings
from app.main import create_app
from tests import fakemongo


def _start(settings):
    with TestClient(create_app(settings)):
        pass


def test_production_with_a_sqlite_path_refuses_to_start(monkeypatch, tmp_path):
    s = prod(monkeypatch, tmp_path, MONGODB_URI=None, DATABASE_PATH=str(tmp_path / "x.db"))
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "x.db")); s = Settings()
    with pytest.raises(RuntimeError, match="requires MONGODB_URI"):
        _start(s)
    assert not (tmp_path / "x.db").exists(), "a SQLite file must not even be created"


def test_production_with_nothing_configured_refuses_instead_of_defaulting_to_sqlite(monkeypatch, tmp_path):
    s = prod(monkeypatch, tmp_path, MONGODB_URI=None)
    assert s.db_path.endswith("mosaic.db"), "the unconfigured default is SQLite, so the guard must catch it"
    with pytest.raises(RuntimeError, match="requires MONGODB_URI"):
        _start(s)


def test_when_both_are_set_mongodb_wins_and_sqlite_is_ignored(monkeypatch, tmp_path):
    s = prod(monkeypatch, tmp_path, MONGODB_URI="mongodb://127.0.0.1:1/mosaic_test")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "ignored.db")); s = Settings()
    assert s.db_path.startswith("mongodb://") and mongo_sql.is_mongo_uri(s.db_path)


def test_an_unreachable_mongodb_stops_start_up_and_never_creates_a_sqlite_file(monkeypatch, tmp_path):
    s = prod(monkeypatch, tmp_path, MONGODB_URI="mongodb://127.0.0.1:1/mosaic_test?serverSelectionTimeoutMS=300")
    with pytest.raises(Exception) as ei:  # RuntimeError here (pymongo absent); pymongo's ServerSelectionTimeoutError on a machine that has it. Either way the app does not start
        _start(s)
    assert not isinstance(ei.value, AssertionError)
    assert list(tmp_path.glob("*.db")) == [] and not (Path(s.db_path).exists() if not s.db_path.startswith("mongodb") else False)


def test_a_fakemongo_uri_is_not_accepted_as_a_production_database(monkeypatch, tmp_path):
    """The test double is registered only by test code; production must never be able to run on it."""
    monkeypatch.setattr(mongo_sql, "_factories", {})
    assert not mongo_sql.is_mongo_uri("fakemongo://anything")


def test_a_whole_user_journey_on_the_mongo_path_never_touches_sqlite(monkeypatch, tmp_path):
    mongo_sql.register_client_factory("fakemongo://", fakemongo.client_for)
    for p in ("OPENAI", "ANTHROPIC", "GEMINI", "DEEPSEEK"):
        monkeypatch.setenv(f"{p}_API_KEY", "k"); monkeypatch.setenv(f"{p}_MODEL_MAIN", "m")
    monkeypatch.setenv("DATABASE_PATH", f"fakemongo://noSQLite-{tmp_path.name}"); monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "up")); monkeypatch.setenv("REQUIRE_EMAIL_VERIFICATION", "false")
    monkeypatch.setenv("BILLING_WEBHOOK_SECRET", "w" * 32)
    for k in ("REAPER_INTERVAL_S", "RECONCILE_INTERVAL_S", "STORAGE_CLEANUP_INTERVAL_S", "ORPHAN_SWEEP_INTERVAL_S"):
        monkeypatch.setenv(k, "0")
    monkeypatch.setenv("MOSAIC_STRICT_LOOP", "1")
    calls = []

    def boom(*a, **k):
        calls.append(a)
        raise AssertionError("SQLite was used on the MongoDB path")
    monkeypatch.setattr(sqlite3, "connect", boom)
    monkeypatch.setattr(db, "sqlite_connect", boom)
    app = create_app(Settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with Client(app) as c:
        h = c.c.get("/api/health"); assert h.status_code == 200 and h.json()["database"] == "mongodb", h.text
        assert c.signup("nosql@example.com").status_code == 201
        r = c.post("/api/chat", {"model": c.c.get("/api/models").json()["models"][0]["id"], "content": "hello"}); assert r.status_code == 200 and "says" in r.text, r.text[:200]
        assert c.c.get("/api/conversations").json()["items"], "history must be stored in MongoDB"
        assert c.c.get("/api/usage").json()["items"]
        assert c.c.get("/api/account/export").status_code == 200
        d = c.c.request("DELETE", "/api/account", json={"password": "correct-horse-battery"}, headers={"X-CSRF-Token": c.csrf}); assert d.status_code == 200, d.text
    assert calls == [], "sqlite3.connect was called"


def test_health_reports_the_engine_in_use(env):
    with Client(create_app(Settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))) as c:
        j = c.c.get("/api/health").json()
        assert j["ok"] is True and j["database"] in ("sqlite", "mongodb")
