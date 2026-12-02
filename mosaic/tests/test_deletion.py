"""Account/file deletion, deferred object deletion, interrupted cleanup and audit retention. SQLite and tests/fakemongo.py (MOCK); LocalStorage on a temp
directory (S3 is mocked elsewhere). Nothing here proves behaviour on a real MongoDB or a real bucket."""
import os
import sys
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from conftest import Client, sign, upgrade
from test_costs_retries import make, ok_openai

from app import alerts, db, integrity, maintenance, metrics, mongo_sql, tombstones
from tests import fakemongo

mongo_sql.register_client_factory("fakemongo://", fakemongo.client_for)
PW = "correct-horse-battery"


@pytest.fixture(params=["sqlite", "fake-mock"])
def app(request, env, monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "d.db") if request.param == "sqlite" else f"fakemongo://{uuid.uuid4().hex}")
    metrics.reset()
    alerts.reset([alerts.MemorySink()])
    a = make(env, monkeypatch, lambda r: ok_openai())
    a.state.backend = request.param
    yield a
    alerts.reset()


def q(app, sql, a=()):
    with db.read(app.state.settings.db_path) as c:
        return [tuple(r) for r in c.execute(sql, a)]


def objects(app):
    root = Path(app.state.settings.upload_dir)
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def setup_user(app, email="a@example.com", files=2):
    c = Client(app); c.__enter__(); c.signup(email)
    upgrade(app, email, "pro", credits=100)
    ids = [c.post("/api/files", files={"file": (f"n{i}.txt", b"alpha beta gamma %d" % i, "text/plain")}).json()["id"] for i in range(files)]
    cp = c.post("/api/conversations", {"title": "t"}) if False else None
    return c, ids


def delete_account(c, pw=PW):
    return c.delete("/api/account", {"password": pw})


def uid_of(app, email="a@example.com"):
    return q(app, "SELECT id FROM users WHERE email=?", (email,))[0][0]


# ------------------------------------------------------------------ access after deletion
def test_a_deleted_account_has_no_residual_access_and_no_data_outside_the_audit_trail(app):
    c, ids = setup_user(app)
    uid = uid_of(app)
    sid = c.c.cookies.get("sid")
    assert delete_account(c).status_code == 200
    assert c.c.get("/api/me").status_code == 401
    c.c.cookies.set("sid", sid)  # replay the old cookie
    assert c.c.get("/api/me").status_code == 401 and c.c.get("/api/files").status_code == 401
    assert c.login("a@example.com").status_code == 401
    from app import mongo_schema
    for t, meta in mongo_schema.TABLES.items():
        cols = meta["cols"]
        if t in ("audit_log", "users"):
            continue
        for col in ("user_id", "actor_id"):
            if col in cols:
                assert q(app, f"SELECT COUNT(*) FROM {t} WHERE {col}=?", (uid,))[0][0] == 0, (t, col)
    assert q(app, "SELECT COUNT(*) FROM users WHERE id=?", (uid,))[0][0] == 0


def test_a_wrong_password_deletes_nothing(app):
    c, ids = setup_user(app)
    assert delete_account(c, "wrong-password-123").status_code == 403
    assert q(app, "SELECT COUNT(*) FROM files")[0][0] == 2 and len(objects(app)) == 2 and q(app, "SELECT COUNT(*) FROM storage_tombstones")[0][0] == 0


# ------------------------------------------------------------------ order of operations / interruption
def test_if_the_database_deletion_fails_nothing_is_lost_files_and_objects_stay(app, monkeypatch):
    c, ids = setup_user(app)
    monkeypatch.setattr(tombstones, "add", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("store down")))  # fails inside the deleting transaction
    assert delete_account(c).status_code == 500
    assert q(app, "SELECT COUNT(*) FROM users")[0][0] == 1 and q(app, "SELECT COUNT(*) FROM files")[0][0] == 2, "rolled back as a whole"
    assert len(objects(app)) == 2, "objects are removed only after the database commit, never before"
    assert c.c.get("/api/files").status_code == 200


def test_deletion_commits_tombstones_with_the_account_and_deletes_objects_eventually_when_storage_is_down(app, monkeypatch):
    c, ids = setup_user(app)
    st = app.state.storage
    monkeypatch.setattr(st, "delete", lambda k: (_ for _ in ()).throw(OSError("bucket unreachable")))
    assert delete_account(c).status_code == 200, "an outage in object storage must not block the erasure request"
    assert c.c.get("/api/me").status_code == 401
    assert q(app, "SELECT COUNT(*) FROM storage_tombstones")[0][0] == 2 and len(objects(app)) == 2, "eventual, not immediate: the objects still exist"
    ts = q(app, "SELECT attempts, last_error FROM storage_tombstones")
    assert all(a == 1 and e == "OSError" for a, e in ts), "error class only: no key, path or credential is stored"
    monkeypatch.undo()
    r = maintenance.run_storage_cleanup(app)
    assert r == {"deleted": 2, "failed": 0} and objects(app) == [] and q(app, "SELECT COUNT(*) FROM storage_tombstones")[0][0] == 0
    assert "storage_tombstones_pending 0" in metrics.prometheus()


def test_cleanup_is_bounded_repeatable_and_resumes_after_a_partial_failure(app, monkeypatch):
    c, ids = setup_user(app, files=5)
    real = app.state.storage.delete
    calls = []

    def flaky(k):
        calls.append(k)
        if len(calls) == 3:
            raise OSError("blip")
        return real(k)
    monkeypatch.setattr(app.state.storage, "delete", flaky)
    delete_account(c)  # deletes some, one fails
    left = q(app, "SELECT storage_key, attempts FROM storage_tombstones")
    assert len(left) == 1 and left[0][1] == 1 and len(objects(app)) == 1
    assert tombstones.process(app.state.settings.db_path, app.state.storage, limit=10) == {"deleted": 1, "failed": 0}
    assert tombstones.process(app.state.settings.db_path, app.state.storage, limit=10) == {"deleted": 0, "failed": 0}, "idempotent: nothing left to do"
    assert objects(app) == []
    # bounded: with 5 pending and limit 2 a run touches only 2
    for i in range(5):
        db.run_tx(app.state.settings.db_path, lambda cx, i=i: tombstones.add(cx, [f"ghost/{i}"], "test"))
    assert tombstones.process(app.state.settings.db_path, app.state.storage, limit=2)["deleted"] == 2
    assert q(app, "SELECT COUNT(*) FROM storage_tombstones")[0][0] == 3


def test_a_stalled_cleanup_is_reported_not_silent(app, monkeypatch):
    setup_user(app, files=0)  # starts the app (migrations, storage)
    db.run_tx(app.state.settings.db_path, lambda cx: cx.execute("INSERT INTO storage_tombstones(storage_key,reason,created_at,attempts) VALUES (?,?,?,?)",
                                                                  ("stuck/1", "test", db.now() - 7200, 6)))
    monkeypatch.setattr(app.state.storage, "delete", lambda k: (_ for _ in ()).throw(OSError("still down")))
    maintenance.run_storage_cleanup(app)
    assert [a.name for a in alerts._sinks[0].sent] == ["storage_cleanup_stalled"]
    assert "storage_tombstones_oldest_age_seconds" in metrics.prometheus() and tombstones.stats(app.state.settings.db_path)["stalled"] is True
    monkeypatch.setattr(db, "read", lambda p: (_ for _ in ()).throw(ConnectionError("db down")))
    assert maintenance.run_storage_cleanup(app) is None and app.state.maint["storage_cleanup"]["failures"] == 1


def test_single_file_deletion_uses_the_same_deferred_path(app, monkeypatch):
    c, ids = setup_user(app)
    monkeypatch.setattr(app.state.storage, "delete", lambda k: (_ for _ in ()).throw(OSError("down")))
    assert c.delete(f"/api/files/{ids[0]}").status_code == 200
    assert q(app, "SELECT COUNT(*) FROM files")[0][0] == 1 and q(app, "SELECT COUNT(*) FROM storage_tombstones")[0][0] == 1 and len(objects(app)) == 2
    monkeypatch.undo()
    assert maintenance.run_storage_cleanup(app)["deleted"] == 1 and len(objects(app)) == 1


# ------------------------------------------------------------------ orphans (MongoDB has no foreign keys)
def test_children_left_by_an_overlapping_transaction_never_authenticate_and_the_sweep_removes_them(app, monkeypatch):
    if app.state.backend != "fake-mock":
        pytest.skip("SQLite enforces foreign keys: an orphan child cannot exist")
    c, ids = setup_user(app)
    uid = uid_of(app)
    monkeypatch.setattr(integrity, "purge_children", lambda *a, **k: (_ for _ in ()).throw(ConnectionError("purge interrupted")))
    assert delete_account(c).status_code == 200, "a failed second pass is logged, not an error to the user"
    monkeypatch.undo()
    from app import security
    tok = security.new_token()
    mongo_sql.database(app.state.settings.db_path)["sessions"].insert_one({"token_hash": security.token_hash(tok), "user_id": uid, "csrf": "x", "expires_at": db.now() + 999, "created_at": 1, "_rowid": 990001})
    mongo_sql.database(app.state.settings.db_path)["messages"].insert_one({"id": "m1", "conversation_id": "ghost", "user_id": uid, "role": "user", "content": "private", "created_at": 1, "_rowid": 990002})
    c.c.cookies.set("sid", tok)
    assert c.c.get("/api/me").status_code == 401, "a session row without its user row never authenticates"
    integrity.purge_children(app.state.settings.db_path, "users", uid)
    assert q(app, "SELECT COUNT(*) FROM sessions WHERE user_id=?", (uid,))[0][0] == 0 and q(app, "SELECT COUNT(*) FROM messages WHERE user_id=?", (uid,))[0][0] == 0
    assert integrity.purge_children(app.state.settings.db_path, "users", uid) == 0, "idempotent"


# ------------------------------------------------------------------ audit retention
def test_retained_audit_rows_hold_no_email_and_no_admin_free_text(app):
    from app import cli
    c, ids = setup_user(app)
    uid = uid_of(app)
    cli_env = app.state.settings
    os.environ["DATABASE_PATH"] = cli_env.db_path
    try:
        assert cli.main(["x", "make-admin", "a@example.com"]) == 0
    finally:
        os.environ.pop("DATABASE_PATH", None)
    from app import credits
    with db.tx(cli_env.db_path) as cx:
        cx.execute("INSERT INTO audit_log(actor_id,action,target,detail,created_at) VALUES (?,?,?,?,?)", ("admin1", "adjust_credits", uid, "25: refund for a@example.com complaint", db.now()))
        cx.execute("INSERT INTO audit_log(actor_id,action,target,created_at) VALUES (?,?,?,?)", ("cli", "make-admin", "a@example.com", db.now()))  # an older row that used the e-mail
    credits  # noqa: B018
    delete_account(c)
    rows = q(app, "SELECT actor_id, action, target, detail FROM audit_log")
    dump = " ".join(" ".join(str(x) for x in r) for r in rows)
    assert "a@example.com" not in dump and "complaint" not in dump
    assert any(r[1] == "adjust_credits" and r[3].startswith("25:") and "reason removed" in r[3] for r in rows), "the amount is kept for accounting, the free text is not"
    assert any(r[1] == "account_deleted" and r[2] == uid for r in rows) and any(r[1] == "make-admin" and r[2] == uid for r in rows)


def test_billing_audit_rows_survive_deletion_with_ids_and_amounts_only(app):
    c, ids = setup_user(app)
    uid = uid_of(app)
    body = {"event_id": "evt_del_0001", "type": "subscription.activated", "user_id": uid, "plan": "pro", "period_end": int(time.time()) + 86400 * 30,
            "timestamp": int(time.time()), "payment_id": "pay_del_0001", "subscription_id": "sub_del_001"}
    raw, sig = sign(body, "whsec_test")
    assert c.c.post("/api/billing/webhook", content=raw, headers={"X-Signature": sig, "content-type": "application/json"}).status_code == 200
    delete_account(c)
    rows = q(app, "SELECT detail FROM audit_log WHERE action='webhook:subscription.activated'")
    assert len(rows) == 1 and "pay_del_0001" in rows[0][0] and "@" not in rows[0][0]
