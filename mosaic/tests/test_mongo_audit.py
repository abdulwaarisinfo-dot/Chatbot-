"""Regression tests for the MongoDB-migration audit. Run on BOTH backends where the behaviour is backend-neutral
(the 'fake' backend is tests/fakemongo.py, a MOCK; the SQLite backend is real SQLite)."""
import ast
import sys
import threading
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from conftest import Client, balance, make_admin

from app import credits, db, integrity, mongo_sql, security
from tests import fakemongo
from tests.mongo_real_support import REAL_PARAM, RealDb

mongo_sql.register_client_factory("fakemongo://", fakemongo.client_for)
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(params=["sqlite", "fake-mock", REAL_PARAM])
def path(request, tmp_path, monkeypatch):
    if request.param == "REAL_MONGODB":
        r = RealDb(monkeypatch)
        db.migrate(r.uri)
        yield r.uri
        r.drop()
        return
    p = str(tmp_path / "a.db") if request.param == "sqlite" else f"fakemongo://{uuid.uuid4().hex}"
    db.migrate(p)
    yield p


def uadd(c, uid, email=None, cr=10, canon=None, **kw):
    c.execute("INSERT INTO users(id,email,email_canonical,password_hash,credits,credits_period_start,created_at) VALUES (?,?,?,?,?,?,?)",
              (uid, email or f"{uid}@x.com", canon, "x", cr, 1, 1))


# ---------------------------------------------------------------- every statement the app contains is supported
def _sql_literals():
    out = []
    for f in sorted((ROOT / "app").glob("*.py")):
        if f.name in ("mongo_sql.py", "mongo_schema.py", "db.py"):
            continue
        for n in ast.walk(ast.parse(f.read_text())):
            if isinstance(n, ast.Constant) and isinstance(n.value, str):
                v = " ".join(n.value.split())
                if v.startswith(("SELECT ", "INSERT ", "UPDATE ", "DELETE ")) and any(k in v for k in (" FROM ", " INTO ", " SET ")):
                    out.append((f.name, v))
    return out


def test_every_sql_statement_in_the_app_is_in_the_supported_mongodb_dialect():
    lits = _sql_literals()
    assert len(lits) > 100, "scanner found suspiciously few statements"
    u = f"fakemongo://{uuid.uuid4().hex}"
    db.migrate(u)
    unsupported = []
    for fname, sql in lits:
        conn = mongo_sql.connect(u)
        try:
            conn.execute(sql, [1] * sql.count("?"))
        except mongo_sql.NotSupported as e:
            unsupported.append((fname, str(e)[:160]))
        except db.IntegrityError:
            pass  # e.g. NOT NULL with dummy parameters: the statement parsed, which is what this test checks
    assert not unsupported, unsupported


# ---------------------------------------------------------------- NULL semantics must match SQL three-valued logic
def test_null_semantics_match_sql(path):
    with db.tx(path) as c:
        uadd(c, "a"); uadd(c, "b"); uadd(c, "c")
        c.execute("UPDATE users SET plan_source='payment' WHERE id=?", ("a",))
        c.execute("UPDATE users SET plan_source='admin' WHERE id=?", ("b",))   # c keeps NULL
    with db.read(path) as c:
        ids = lambda sql, *a: sorted(r[0] for r in c.execute(sql, a))
        assert ids("SELECT id FROM users WHERE plan_source != ?", "payment") == ["b"], "NULL != 'x' is unknown, so c must be excluded"
        assert ids("SELECT id FROM users WHERE plan_source NOT IN ('payment')") == ["b"]
        assert ids("SELECT id FROM users WHERE plan_source IS NOT 'payment'") == ["b", "c"], "IS NOT is null-safe"
        assert ids("SELECT id FROM users WHERE plan_source = ?", None) == [], "= NULL never matches"
        assert ids("SELECT id FROM users WHERE plan_source != ?", None) == []
        assert ids("SELECT id FROM users WHERE plan_source IS NULL") == ["c"]
        assert ids("SELECT id FROM users WHERE plan_source IN (?,?)", "payment", None) == ["a"]


def test_keyset_pagination_is_stable_when_many_rows_share_a_timestamp(path):
    with db.tx(path) as c:
        uadd(c, "u")
        for i in range(25):
            c.execute("INSERT INTO conversations(id,user_id,title,created_at,updated_at) VALUES (?,?,?,?,?)", (f"c{i:02d}", "u", "t", 1, 5))
    seen, before = [], None
    for _ in range(10):
        with db.read(path) as c:
            sql, args = "SELECT id,updated_at FROM conversations WHERE user_id=?", ["u"]
            if before:
                sql += " AND (updated_at<? OR (updated_at=? AND id<?))"; args += [before[0], before[0], before[1]]
            rows = c.execute(sql + " ORDER BY updated_at DESC, id DESC LIMIT 10", args).fetchall()
        if not rows:
            break
        seen += [r["id"] for r in rows]
        before = (rows[-1]["updated_at"], rows[-1]["id"])
    assert seen == sorted((f"c{i:02d}" for i in range(25)), reverse=True), "no duplicates, no gaps"


# ---------------------------------------------------------------- races
def test_rate_limit_never_over_admits_under_concurrency(path):
    out, lock = [], threading.Lock()

    def hit():
        r = security.rate_limit(path, "k", 10, 60)
        with lock:
            out.append(r)
    ts = [threading.Thread(target=hit) for _ in range(40)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert out.count(True) <= 10, out.count(True)
    assert out.count(True) >= 1


def test_rate_limit_allows_up_to_the_limit_sequentially(path):
    res = [security.rate_limit(path, "seq", 3, 60) for _ in range(5)]
    assert res == [True, True, True, False, False]
    assert security.rate_limit(path, "other-key", 3, 60) is True


def test_concurrent_user_creation_with_the_same_email_creates_exactly_one(path):
    out, lock = [], threading.Lock()

    def make(i):
        try:
            with db.tx(path) as c:
                uadd(c, f"u{i}", "same@x.com", canon="same@x.com")
            r = "ok"
        except db.IntegrityError:
            r = "dup"
        with lock:
            out.append(r)
    ts = [threading.Thread(target=make, args=(i,)) for i in range(12)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert out.count("ok") == 1 and out.count("dup") == 11
    with db.read(path) as c:
        assert c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1


def test_concurrent_reserve_refund_settle_never_creates_or_loses_credits(path):
    with db.tx(path) as c:
        uadd(c, "u", cr=100)
    ok_ids = []

    def work(i):
        try:
            credits.reserve(path, "u", f"r{i}", 5, "m")
        except credits.InsufficientCredits:
            return
        ok_ids.append(i)
        if i % 3 == 0:
            credits.refund(path, "u", f"r{i}", "x"); credits.refund(path, "u", f"r{i}", "x")
        else:
            credits.settle_to(path, "u", f"r{i}", 2); credits.settle_to(path, "u", f"r{i}", 5)
    ts = [threading.Thread(target=work, args=(i,)) for i in range(30)]
    [t.start() for t in ts]; [t.join() for t in ts]
    kept = sum(0 if i % 3 == 0 else 2 for i in ok_ids)
    with db.read(path) as c:
        assert c.execute("SELECT credits FROM users WHERE id=?", ("u",)).fetchone()[0] == 100 - kept
        assert c.execute("SELECT COUNT(*) FROM ledger WHERE kind='refund'").fetchone()[0] == len(ok_ids)
        assert integrity.check(c) == {}


def test_grant_is_idempotent_per_request_and_floors_at_zero(path):
    with db.tx(path) as c:
        uadd(c, "u", cr=5)
    assert credits.grant(path, "u", "k1", -9, "admin_adjust", "clawback") is True
    assert credits.grant(path, "u", "k1", -9, "admin_adjust", "clawback") is False
    with db.read(path) as c:
        assert c.execute("SELECT credits FROM users WHERE id=?", ("u",)).fetchone()[0] == 0


def test_period_reset_applies_once_even_when_called_concurrently(path):
    plans = {"free": {"monthly_credits": 30}}
    with db.tx(path) as c:
        uadd(c, "u", cr=1)
    user = {"id": "u", "plan": "free", "credits_period_start": 1}
    ts = [threading.Thread(target=credits.refresh_period, args=(path, user, plans)) for _ in range(8)]
    [t.start() for t in ts]; [t.join() for t in ts]
    with db.read(path) as c:
        assert c.execute("SELECT credits FROM users WHERE id=?", ("u",)).fetchone()[0] == 30
        assert c.execute("SELECT COUNT(*) FROM ledger WHERE kind='period_reset'").fetchone()[0] == 1


# ---------------------------------------------------------------- app-level money/token flows (both backends via the suite switch)
def test_admin_credit_adjustment_with_an_idempotency_key_applies_once(env, app):
    c = Client(app)
    with c:
        c.signup("adm@example.com"); make_admin(app, "adm@example.com")
    with Client(app) as t:
        t.signup("tgt@example.com")
    with db.read(app.state.settings.db_path) as cx:
        tid = cx.execute("SELECT id FROM users WHERE email=?", ("tgt@example.com",)).fetchone()[0]
    with Client(app) as a:
        a.login("adm@example.com")
        body = {"user_id": tid, "amount": 7, "reason": "goodwill", "idempotency_key": "adj-0001-abcd"}
        r1 = a.post("/api/admin/credits", body); r2 = a.post("/api/admin/credits", body)
        assert r1.json()["applied"] is True and r2.json()["applied"] is False
    assert balance(app, "tgt@example.com") == 30 + 7


def test_concurrent_duplicate_webhook_deliveries_grant_once(env, app):
    from tests.test_authz_files_billing import hook, uid_of
    with Client(app) as a:
        a.signup("w@example.com")
        uid = uid_of(app, "w@example.com")
        before = balance(app, "w@example.com")
        out = []
        ts = [threading.Thread(target=lambda: out.append(hook(a, event_id="evt_race0001", uid=uid).status_code)) for _ in range(6)]
        [t.start() for t in ts]; [t.join() for t in ts]
        assert set(out) <= {200}, out
        assert balance(app, "w@example.com") == before + 600


# ---------------------------------------------------------------- retry plumbing (fake only: it injects the failures)
class _Labelled(Exception):
    def __init__(self, label):
        self.label = label

    def has_error_label(self, l):
        return l == self.label


def test_run_tx_retries_transient_conflicts_then_succeeds():
    u = f"fakemongo://{uuid.uuid4().hex}"
    db.migrate(u)
    tries = []

    def body(c):
        tries.append(1)
        if len(tries) < 3:
            raise _Labelled("TransientTransactionError")
        return "done"
    assert mongo_sql.run_tx(u, body) == "done" and len(tries) == 3


def test_run_tx_does_not_retry_application_errors():
    u = f"fakemongo://{uuid.uuid4().hex}"
    db.migrate(u)
    tries = []

    def body(c):
        tries.append(1)
        raise ValueError("business rule")
    with pytest.raises(ValueError):
        mongo_sql.run_tx(u, body)
    assert len(tries) == 1


def test_commit_with_unknown_result_is_retried(monkeypatch):
    u = f"fakemongo://{uuid.uuid4().hex}"
    db.migrate(u)
    real, calls = fakemongo.FakeSession.commit_transaction, []

    def flaky(self):
        calls.append(1)
        if len(calls) < 3:
            raise _Labelled("UnknownTransactionCommitResult")
        real(self)
    monkeypatch.setattr(fakemongo.FakeSession, "commit_transaction", flaky)
    with db.tx(u) as c:
        uadd(c, "u")
    assert len(calls) == 3
    with db.read(u) as c:
        assert c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1


def test_integrity_checker_reports_orphans_and_bad_refunds():
    u = f"fakemongo://{uuid.uuid4().hex}"
    db.migrate(u)
    with db.tx(u) as c:
        uadd(c, "u")
        c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,status,created_at) VALUES (?,?,?,?,?,?)", ("u", "rr", "refund", 3, "refunded", 1))
    mongo_sql.database(u)["messages"].insert_one({"id": "m", "conversation_id": "ghost", "user_id": "u", "role": "user", "content": "x", "created_at": 1, "_rowid": 99})  # as left by a racing delete
    with db.read(u) as c:
        rep = integrity.check(c)
    assert "orphan:messages.conversation_id->conversations" in rep and "refund_without_matching_reserve" in rep
