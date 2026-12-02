"""Account deletion privacy, orphan-sweep safety guards, maintenance observability. Backend: SQLite and tests/fakemongo.py (MOCK)."""
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from conftest import Client, make_admin
from test_costs_retries import make, ok_openai

from app import credits, db, integrity, maintenance, metrics, mongo_sql
from tests import fakemongo

mongo_sql.register_client_factory("fakemongo://", fakemongo.client_for)


@pytest.fixture(params=["sqlite", "fake-mock"])
def app(request, env, monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "m.db") if request.param == "sqlite" else f"fakemongo://{uuid.uuid4().hex}")
    metrics.reset()
    return make(env, monkeypatch, lambda r: ok_openai())


import itertools

_ids = itertools.count(900000)


def raw(app, table, doc):
    """Insert a row bypassing FK checks, as left behind by a transaction that overlapped a deletion (MongoDB only; SQLite enforces FKs)."""
    d = mongo_sql.database(app.state.settings.db_path)
    d[table].insert_one({**doc, "_rowid": next(_ids)})


def mongo(app):
    return mongo_sql.is_mongo_uri(app.state.settings.db_path)


def test_a_deleted_account_cannot_be_reached_through_a_surviving_session_or_residual_rows(app):
    with Client(app) as c:
        assert c.signup().status_code == 201
        c.post("/api/projects", {"name": "x"})
        assert c.delete("/api/account", {"password": "correct-horse-battery"}).status_code == 200
        stale_cookie = c.c.cookies.get("sid")
    if mongo(app):  # residual rows from an overlapping transaction
        with db.read(app.state.settings.db_path) as cx:
            pass
        raw(app, "sessions", {"token_hash": "x", "user_id": "gone", "csrf": "c", "created_at": 1, "expires_at": 9999999999})
    with Client(app) as c2:
        c2.c.cookies.set("sid", stale_cookie or "bogus")
        for path in ("/api/me", "/api/conversations", "/api/files", "/api/projects", "/api/usage", "/api/account/export"):
            assert c2.c.get(path).status_code == 401, path


def test_a_session_row_whose_user_is_gone_never_authenticates(app):
    if not mongo(app):
        pytest.skip("SQLite enforces the foreign key, so such a row cannot exist")
    import hashlib
    token = "straggler-token"
    from app import security
    raw(app, "sessions", {"token_hash": security.token_hash(token), "user_id": "deleted-user", "csrf": "c", "created_at": 1, "expires_at": 9999999999})
    with Client(app) as c:
        c.c.cookies.set("sid", token)
        assert c.c.get("/api/me").status_code == 401 and c.c.get("/api/conversations").status_code == 401
    assert hashlib  # (kept for readability of the scenario)


def test_the_sweep_aborts_instead_of_deleting_when_the_parent_collection_looks_wrong(app):
    if not mongo(app):
        pytest.skip("FK-enforced backend")
    d = mongo_sql.database(app.state.settings.db_path)
    for i in range(80):  # 80 sessions whose users do not exist at all (e.g. the users collection was lost or this is the wrong database)
        d["sessions"].insert_one({"token_hash": f"t{i}", "user_id": f"u{i}", "csrf": "c", "created_at": 1, "expires_at": 2, "_rowid": 5000 + i})
    with pytest.raises(integrity.SweepAborted):
        integrity.sweep_orphans(app.state.settings.db_path)
    assert d["sessions"].count_documents({}) == 80, "nothing deleted"
    assert integrity.sweep_orphans(app.state.settings.db_path, force=True)  # an operator can force it deliberately


def test_a_few_ordinary_orphans_are_swept_while_live_data_is_untouched(app):
    if not mongo(app):
        pytest.skip("FK-enforced backend")
    with Client(app) as c:
        c.signup()
        c.post("/api/projects", {"name": "x"})
    for i in range(3):
        raw(app, "messages", {"id": f"o{i}", "conversation_id": "ghost", "user_id": "ghost-user", "role": "user", "content": "x", "created_at": 1})
    fixed = integrity.sweep_orphans(app.state.settings.db_path)
    assert fixed
    with db.read(app.state.settings.db_path) as cx:
        assert cx.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
        assert cx.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_maintenance_failure_is_visible_in_metrics_state_and_the_admin_ops_endpoint(app, monkeypatch):
    with Client(app) as a:
        a.signup("adm@example.com"); make_admin(app, "adm@example.com")
        a.login("adm@example.com")
        assert maintenance.run_reaper(app) == 0
        monkeypatch.setattr(integrity, "sweep_orphans", lambda *a_, **k: (_ for _ in ()).throw(integrity.SweepAborted("looks systemic")))
        assert maintenance.run_sweep(app) is None
        r = a.c.get("/api/admin/ops")
        assert r.status_code == 200
        m = r.json()["maintenance"]
        assert m["reaper"]["last_ok"] and m["reaper"]["failures"] == 0
        assert m["orphan_sweep"]["failures"] == 1 and "SweepAborted" in m["orphan_sweep"]["last_error"] and m["orphan_sweep"]["last_ok"] is None
        assert r.json()["database"]["backend"] in ("sqlite", "mongodb")
    prom = metrics.prometheus()
    assert 'mosaic_maintenance_failures_total{job="orphan_sweep"} 1' in prom
    assert 'mosaic_maintenance_last_success_timestamp{job="reaper"}' in prom


def test_the_ops_endpoint_is_admin_only(app):
    with Client(app) as c:
        assert c.c.get("/api/admin/ops").status_code == 401
        c.signup()
        assert c.c.get("/api/admin/ops").status_code == 403


def test_the_periodic_reaper_refunds_stale_reservations_without_a_restart(app):
    with Client(app) as c:
        c.signup()
        uid = c.c.get("/api/me").json()["user"]["id"] if "user" in c.c.get("/api/me").json() else None
    with db.read(app.state.settings.db_path) as cx:
        uid = cx.execute("SELECT id FROM users").fetchone()[0]
    credits.reserve(app.state.settings.db_path, uid, "stale-x", 3, "m")
    with db.tx(app.state.settings.db_path) as cx:
        cx.execute("UPDATE ledger SET created_at = created_at - 7200 WHERE request_id=?", ("stale-x",))
    assert maintenance.run_reaper(app) == 1 and maintenance.run_reaper(app) == 0
