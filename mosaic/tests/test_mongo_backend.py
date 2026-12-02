"""MongoDB backend tests. EVERY test here runs against tests/fakemongo.py, an in-memory MOCK of pymongo.
They prove the adapter's logic and the app's call sites; they do NOT prove behaviour on a real mongod
(index semantics, transaction isolation, write conflicts, replica-set requirements). See docs/MONGODB_MIGRATION_PLAN.md."""
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

from app import credits, db, mongo_sql
from tests import fakemongo
from tests.mongo_real_support import REAL_PARAM, RealDb

mongo_sql.register_client_factory("fakemongo://", fakemongo.client_for)


@pytest.fixture(params=["fake-mock", REAL_PARAM])
def uri(request, monkeypatch):
    """'fake-mock' = tests/fakemongo.py (a MOCK). 'REAL_MONGODB' = a real replica set from MONGODB_TEST_URI (BLOCKED/skipped when absent)."""
    if request.param == "fake-mock":
        u = f"fakemongo://{uuid.uuid4().hex}"
        db.migrate(u)
        yield u
        return
    r = RealDb(monkeypatch)
    db.migrate(r.uri)
    yield r.uri
    r.drop()


def add_user(c, uid="u1", email="a@x.com", credits_=10, canon="UNSET"):
    c.execute("INSERT INTO users(id,email,email_canonical,password_hash,credits,credits_period_start,created_at) VALUES (?,?,?,?,?,?,?)",
              (uid, email, email if canon == "UNSET" else canon, "x", credits_, 1, 1))


def test_defaults_and_row_access(uri):
    with db.tx(uri) as c:
        add_user(c)
    with db.read(uri) as c:
        r = c.execute("SELECT * FROM users WHERE id=?", ("u1",)).fetchone()
        assert r["role"] == "user" and r["plan"] == "free" and r["disabled"] == 0 and r["prompt_cache"] == 1
        assert r[0] == "u1" and dict(r)["email"] == "a@x.com" and "prompt_cache" in r.keys()
        n_files, n_bytes = c.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM files WHERE user_id=?", ("u1",)).fetchone()
        assert (n_files, n_bytes) == (0, 0)


def test_not_null_and_unique_violations_raise_integrity_error(uri):
    with db.tx(uri) as c:
        add_user(c)
    with pytest.raises(db.IntegrityError):
        with db.tx(uri) as c:
            add_user(c, uid="u2")  # same email
    with pytest.raises(db.IntegrityError):
        with db.tx(uri) as c:
            c.execute("INSERT INTO users(id,email) VALUES (?,?)", ("u3", "q@x.com"))  # password_hash NOT NULL


def test_null_canonical_emails_do_not_collide_like_sql_unique(uri):
    with db.tx(uri) as c:
        add_user(c, "a", "a@x.com", canon=None)
        add_user(c, "b", "b@x.com", canon=None)  # two NULLs are fine in SQL UNIQUE; the partial index must allow it
    with pytest.raises(db.IntegrityError):
        with db.tx(uri) as c:
            add_user(c, "c", "c@x.com", canon="dup")
            add_user(c, "d", "d@x.com", canon="dup")


def test_where_dialect(uri):
    with db.tx(uri) as c:
        add_user(c)
        for i, (t, content) in enumerate([("a", "100% sure"), ("b", "a_b"), ("c", "other")]):
            c.execute("INSERT INTO conversations(id,user_id,title,created_at,updated_at) VALUES (?,?,?,?,?)", (t, "u1", t, i, i))
            c.execute("INSERT INTO messages(id,conversation_id,user_id,role,content,created_at) VALUES (?,?,?,?,?,?)", (f"m{i}", t, "u1", "user", content, i))
    with db.read(uri) as c:
        q = lambda sql, *a: [r[0] for r in c.execute(sql, a)]
        assert q("SELECT id FROM conversations WHERE user_id=? AND (updated_at<? OR (updated_at=? AND id<?)) ORDER BY updated_at DESC, id DESC LIMIT ?", "u1", 2, 2, "z", 2) == ["c", "b"]
        assert q("SELECT id FROM messages WHERE content LIKE ? ESCAPE '\\'", "%100\\%%") == ["m0"]  # escaped % is literal
        assert q("SELECT id FROM messages WHERE content LIKE ? ESCAPE '\\'", "%a\\_b%") == ["m1"]  # escaped _ is literal
        assert q("SELECT id FROM messages WHERE content LIKE ?", "%OTHER%") == ["m2"]  # case-insensitive like SQLite
        assert q("SELECT id FROM conversations WHERE id IN (?,?) AND project_id IS NULL ORDER BY id", "a", "c") == ["a", "c"]
        assert q("SELECT id FROM users WHERE plan_source IS NOT 'payment'") == ["u1"]  # null-safe IS NOT
        assert q("SELECT id FROM messages WHERE user_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1", "u1") == ["m2"]
        assert c.execute("SELECT COUNT(DISTINCT user_id) FROM messages").fetchone()[0] == 1
        assert c.execute("SELECT COALESCE(SUM(-created_at),0) FROM messages").fetchone()[0] == -3
        assert c.execute("SELECT 1").fetchone()[0] == 1


def test_update_inc_and_floor_zero_and_rowcount(uri):
    with db.tx(uri) as c:
        add_user(c, credits_=5)
    with db.tx(uri) as c:
        assert c.execute("UPDATE users SET credits = credits - ? WHERE id=? AND credits >= ? AND disabled=0", (3, "u1", 3)).rowcount == 1
        assert c.execute("UPDATE users SET credits = credits - ? WHERE id=? AND credits >= ? AND disabled=0", (3, "u1", 3)).rowcount == 0  # guard: 2 left
        c.execute("UPDATE users SET credits = MAX(0, credits + ?) WHERE id=?", (-10, "u1"))
    with db.read(uri) as c:
        assert c.execute("SELECT credits FROM users WHERE id=?", ("u1",)).fetchone()[0] == 0


def test_upsert_and_insert_or_ignore(uri):
    with db.tx(uri) as c:
        add_user(c)
        c.execute("INSERT INTO model_settings(model_id,enabled) VALUES (?,?) ON CONFLICT(model_id) DO UPDATE SET enabled=excluded.enabled", ("m", 1))
        c.execute("INSERT INTO model_settings(model_id,enabled) VALUES (?,?) ON CONFLICT(model_id) DO UPDATE SET enabled=excluded.enabled", ("m", 0))
        assert c.execute("INSERT OR IGNORE INTO webhook_events(event_id,received_at) VALUES (?,?)", ("e", 1)).rowcount == 1
        assert c.execute("INSERT OR IGNORE INTO webhook_events(event_id,received_at) VALUES (?,?)", ("e", 2)).rowcount == 0
    with db.read(uri) as c:
        assert c.execute("SELECT enabled FROM model_settings WHERE model_id=?", ("m",)).fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM model_settings").fetchone()[0] == 1


def test_autoincrement_ids_are_unique_and_monotonic_across_threads(uri):
    with db.tx(uri) as c:
        add_user(c)
    ids, lock = [], threading.Lock()

    def work(n):
        with db.tx(uri) as c:
            cur = c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,status,created_at) VALUES (?,?,?,?,?,?)", ("u1", f"r{n}", "grant", 1, "complete", n))
            with lock:
                ids.append(cur.lastrowid)
    ts = [threading.Thread(target=work, args=(i,)) for i in range(20)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert len(set(ids)) == 20
    with db.read(uri) as c:
        assert [r[0] for r in c.execute("SELECT id FROM ledger ORDER BY id DESC LIMIT 3")] == sorted(ids, reverse=True)[:3]


def test_delete_user_cascades_and_project_delete_sets_null(uri):
    with db.tx(uri) as c:
        add_user(c)
        c.execute("INSERT INTO projects(id,user_id,name,created_at) VALUES (?,?,?,?)", ("p", "u1", "P", 1))
        c.execute("INSERT INTO conversations(id,user_id,project_id,title,created_at,updated_at) VALUES (?,?,?,?,?,?)", ("c", "u1", "p", "t", 1, 1))
        c.execute("INSERT INTO messages(id,conversation_id,user_id,role,content,created_at) VALUES (?,?,?,?,?,?)", ("m", "c", "u1", "user", "hi", 1))
        c.execute("INSERT INTO files(id,user_id,original_name,kind,storage_key,size,created_at) VALUES (?,?,?,?,?,?,?)", ("f", "u1", "a.txt", "txt", "k1", 3, 1))
        c.execute("INSERT INTO chunks(file_id,user_id,idx,text) VALUES (?,?,?,?)", ("f", "u1", 0, "x"))
        c.execute("INSERT INTO sessions(token_hash,user_id,csrf,expires_at,created_at) VALUES (?,?,?,?,?)", ("t", "u1", "c", 9, 1))
    with db.tx(uri) as c:
        c.execute("DELETE FROM projects WHERE id=? AND user_id=?", ("p", "u1"))
    with db.read(uri) as c:
        assert c.execute("SELECT project_id FROM conversations WHERE id=?", ("c",)).fetchone()[0] is None
    with db.tx(uri) as c:
        c.execute("DELETE FROM users WHERE id=?", ("u1",))
    with db.read(uri) as c:
        for t in ("conversations", "messages", "files", "chunks", "sessions", "ledger"):
            assert c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0, t


def test_transaction_rolls_back_on_exception(uri):
    with db.tx(uri) as c:
        add_user(c)
    with pytest.raises(RuntimeError):
        with db.tx(uri) as c:
            c.execute("UPDATE users SET credits = credits + 100 WHERE id=?", ("u1",))
            raise RuntimeError("boom")
    with db.read(uri) as c:
        assert c.execute("SELECT credits FROM users WHERE id=?", ("u1",)).fetchone()[0] == 10


def test_double_spend_20_threads_one_user_exactly_balance_succeeds(uri):
    with db.tx(uri) as c:
        add_user(c, credits_=10)
    res, lock = [], threading.Lock()

    def work(i):
        try:
            credits.reserve(uri, "u1", f"r{i}", 1, "m")
            r = "ok"
        except credits.InsufficientCredits:
            r = "no"
        with lock:
            res.append(r)
    ts = [threading.Thread(target=work, args=(i,)) for i in range(20)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert res.count("ok") == 10 and res.count("no") == 10
    with db.read(uri) as c:
        assert c.execute("SELECT credits FROM users WHERE id=?", ("u1",)).fetchone()[0] == 0


def test_credit_lifecycle_on_mongo_backend(uri):
    with db.tx(uri) as c:
        add_user(c, credits_=10)
    assert credits.reserve(uri, "u1", "a", 6, "m") == 4
    with pytest.raises(ValueError):
        credits.reserve(uri, "u1", "a", 6, "m")  # duplicate request id
    assert credits.settle_to(uri, "u1", "a", 2) == 2
    assert credits.settle_to(uri, "u1", "a", 6) == 2  # replay returns the first outcome
    assert credits.refund(uri, "u1", "a", "x") is False
    credits.reserve(uri, "u1", "b", 3, "m")
    assert credits.refund(uri, "u1", "b", "fail") is True and credits.refund(uri, "u1", "b", "fail") is False
    assert credits.grant(uri, "u1", "g1", 5, "grant", "n") is True and credits.grant(uri, "u1", "g1", 5, "grant", "n") is False
    with db.read(uri) as c:
        assert c.execute("SELECT credits FROM users WHERE id=?", ("u1",)).fetchone()[0] == 10 - 2 + 5


def test_duplicate_key_race_inside_transaction_triggers_a_retry_that_sees_the_winner(uri, monkeypatch):
    """Real MongoDB aborts a transaction on a duplicate-key error. Simulate losing the race after the pre-check: the first
    attempt must be retried (not committed half-way) and the second attempt must find the winner's row and return cleanly."""
    with db.tx(uri) as c:
        add_user(c, credits_=10)
    credits.reserve(uri, "u1", "r", 4, "m")
    real_next = mongo_sql.MongoConn._next
    state = {"injected": False}

    def racing_next(self, table):
        if table == "ledger" and not state["injected"]:
            state["injected"] = True
            # a concurrent request commits the same refund after our pre-check passed
            other = mongo_sql.MongoConn(self.db, None, self.client)
            other.execute("INSERT INTO ledger(user_id,request_id,kind,amount,model,status,created_at) VALUES (?,?,?,?,?,?,?)", ("u1", "r", "refund", 4, "m", "refunded", 1))
            other.execute("UPDATE users SET credits = credits + 4 WHERE id=?", ("u1",))
        return real_next(self, table)
    monkeypatch.setattr(mongo_sql.MongoConn, "_next", racing_next)
    assert credits.refund(uri, "u1", "r", "late") is False  # lost the race; must not refund twice
    monkeypatch.setattr(mongo_sql.MongoConn, "_next", real_next)
    with db.read(uri) as c:
        assert c.execute("SELECT credits FROM users WHERE id=?", ("u1",)).fetchone()[0] == 10
        assert c.execute("SELECT COUNT(*) FROM ledger WHERE kind='refund'").fetchone()[0] == 1


def test_migrate_is_idempotent_records_version_and_refuses_newer_schema(uri):
    db.migrate(uri)
    d = mongo_sql.database(uri)
    assert d["_meta"].find_one({"_id": "schema"})["version"] == mongo_sql.SCHEMA_VERSION
    d["_meta"].update_one({"_id": "schema"}, {"$set": {"version": 999}})
    with pytest.raises(RuntimeError, match="newer"):
        db.migrate(uri)


def test_unsupported_sql_fails_loudly(uri):
    with db.read(uri) as c:
        with pytest.raises(mongo_sql.NotSupported):
            c.execute("SELECT u.id FROM users u JOIN sessions s ON s.user_id=u.id")
        with pytest.raises(mongo_sql.NotSupported):
            c.execute("SELECT plan, COUNT(*) FROM users GROUP BY plan")


def test_production_refuses_sqlite_and_needs_mongodb_uri(env, monkeypatch):
    from starlette.testclient import TestClient

    from app.config import Settings
    from app.main import create_app
    monkeypatch.setenv("APP_ENV", "production")
    s = Settings()
    s.db_path = str(env / "p.db")
    app = create_app(s)
    with pytest.raises(RuntimeError):
        with TestClient(app):
            pass


def test_generated_schema_matches_the_sqlite_ddl(tmp_path):
    """app/mongo_schema.py is generated; this fails if the SQLite DDL/migrations change without regenerating it."""
    out = subprocess.run([sys.executable, str(Path(__file__).resolve().parent.parent / "tools" / "gen_mongo_schema.py")], capture_output=True, text=True, check=True).stdout
    assert out.strip() == (Path(__file__).resolve().parent.parent / "app" / "mongo_schema.py").read_text().strip(), "run tools/gen_mongo_schema.py"
