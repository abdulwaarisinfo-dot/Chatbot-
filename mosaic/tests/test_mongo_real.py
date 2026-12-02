"""REAL MongoDB integration tests. They run only when MONGODB_TEST_URI points at a real replica set (or mongos); otherwise every test here is
SKIPPED and reported as BLOCKED (the reason string says so). Nothing in this file has been executed in the authoring environment: no mongod existed.
No result from this file may be claimed until it has actually run. Each test uses its own throw-away database (mosaic_test_<random>), dropped afterwards.

  MONGODB_TEST_URI="mongodb://localhost:27017/?replicaSet=rs0" python3 -m pytest tests/test_mongo_real.py tests/test_mongo_backend.py tests/test_mongo_audit.py -v -rs
(The backend and audit test files also run all their parametrized tests against the real server when the variable is set.)"""
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "tools"))

from tests.mongo_real_support import REAL_URI, needs_real, real_db  # noqa: F401

pytestmark = needs_real

from app import credits, db, integrity, mongo_sql


def coll(r, name):
    return r.client[r.name][name]


def add_user(c, uid, email=None, cr=10, canon="UNSET"):
    e = email or f"{uid}@x.com"
    c.execute("INSERT INTO users(id,email,email_canonical,password_hash,credits,credits_period_start,created_at) VALUES (?,?,?,?,?,?,?)",
              (uid, e, e if canon == "UNSET" else canon, "x", cr, 1, 1))


def test_server_is_a_replica_set_or_mongos_and_recent_enough(real_db):
    hello = real_db.client.admin.command("hello")
    assert hello.get("setName") or hello.get("msg") == "isdbgrid"
    major, minor = (int(x) for x in real_db.client.server_info()["version"].split(".")[:2])
    assert (major, minor) >= (4, 4), "multi-document transactions with explicit collection creation need MongoDB >= 4.4 (6.0+ recommended)"


def test_all_expected_indexes_exist_with_correct_uniqueness_and_are_idempotent(real_db):
    db.migrate(real_db.uri)  # second run must be a no-op
    from app.mongo_schema import TABLES
    for t, meta in TABLES.items():
        info = coll(real_db, t).index_information()
        have = {(tuple(k for k, _ in v["key"]), bool(v.get("unique"))) for v in info.values()}
        for cols in meta["unique"]:
            assert (tuple(cols), True) in have, (t, cols)
        assert (("_rowid",), True) in have, t
    info = coll(real_db, "users").index_information()
    canon = next(v for v in info.values() if [k for k, _ in v["key"]] == ["email_canonical"])
    assert canon["unique"] and "partialFilterExpression" in canon, "email_canonical must be a PARTIAL unique index (NULLs allowed many times)"


def test_partial_unique_index_allows_many_nulls_but_rejects_duplicate_values(real_db):
    with db.tx(real_db.uri) as c:
        add_user(c, "a", canon=None); add_user(c, "b", canon=None)
    with pytest.raises(db.IntegrityError):
        with db.tx(real_db.uri) as c:
            add_user(c, "c", canon="same"); add_user(c, "d", canon="same")
    with pytest.raises(db.IntegrityError):
        with db.tx(real_db.uri) as c:
            add_user(c, "e", email="a@x.com")  # unique email


def test_transaction_rolls_back_every_collection_it_touched(real_db):
    with db.tx(real_db.uri) as c:
        add_user(c, "u", cr=10)
    with pytest.raises(RuntimeError):
        with db.tx(real_db.uri) as c:
            c.execute("UPDATE users SET credits = credits - 5 WHERE id=?", ("u",))
            c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,status,created_at) VALUES (?,?,?,?,?,?)", ("u", "x", "reserve", -5, "pending", 1))
            raise RuntimeError("abort")
    with db.read(real_db.uri) as c:
        assert c.execute("SELECT credits FROM users WHERE id=?", ("u",)).fetchone()[0] == 10
        assert c.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 0


def test_write_conflict_between_two_transactions_is_labelled_transient_and_run_tx_resolves_it(real_db):
    from pymongo.errors import OperationFailure
    with db.tx(real_db.uri) as c:
        add_user(c, "u", cr=10)
    users = coll(real_db, "users")
    s1, s2 = real_db.client.start_session(), real_db.client.start_session()
    s1.start_transaction(); s2.start_transaction()
    users.update_one({"id": "u"}, {"$inc": {"credits": 1}}, session=s1)
    with pytest.raises(OperationFailure) as ei:
        users.update_one({"id": "u"}, {"$inc": {"credits": 1}}, session=s2)
    assert ei.value.has_error_label("TransientTransactionError"), "run_tx relies on this label to retry"
    s2.abort_transaction(); s1.commit_transaction(); s1.end_session(); s2.end_session()
    # Many concurrent run_tx writers on one document must all eventually apply exactly once.

    def bump(c):
        c.execute("UPDATE users SET credits = credits + 1 WHERE id=?", ("u",))
    ts = [threading.Thread(target=mongo_sql.run_tx, args=(real_db.uri, bump)) for _ in range(20)]
    [t.start() for t in ts]; [t.join() for t in ts]
    with db.read(real_db.uri) as c:
        assert c.execute("SELECT credits FROM users WHERE id=?", ("u",)).fetchone()[0] == 10 + 1 + 20


def test_a_duplicate_key_error_aborts_the_whole_transaction_on_the_real_server(real_db):
    """The design assumption behind the pre-checks / conn.dead / TxRetry machinery. If this FAILS the credit code is over-defensive, not unsafe."""
    from pymongo.errors import DuplicateKeyError, PyMongoError
    with db.tx(real_db.uri) as c:
        add_user(c, "u")
    users = coll(real_db, "users")
    s = real_db.client.start_session(); s.start_transaction()
    with pytest.raises(DuplicateKeyError):
        users.insert_one({"id": "u", "email": "dup@x.com", "password_hash": "x", "_rowid": 999}, session=s)
    with pytest.raises(PyMongoError):
        users.find_one({"id": "u"}, session=s)  # the transaction is already aborted
    s.end_session()


def test_100_threads_race_for_25_credits_exactly_25_win_and_the_ledger_balances(real_db):
    with db.tx(real_db.uri) as c:
        add_user(c, "u", cr=25)
    res, lock = [], threading.Lock()

    def work(i):
        try:
            credits.reserve(real_db.uri, "u", f"r{i}", 1, "m"); r = 1
        except credits.InsufficientCredits:
            r = 0
        with lock:
            res.append(r)
    ts = [threading.Thread(target=work, args=(i,)) for i in range(100)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert sum(res) == 25
    with db.read(real_db.uri) as c:
        assert c.execute("SELECT credits FROM users WHERE id=?", ("u",)).fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM ledger WHERE kind='reserve'").fetchone()[0] == 25
        assert integrity.check(c) == {}


def test_settle_and_refund_race_on_the_same_request_resolves_to_one_outcome(real_db):
    for n in range(10):
        with db.tx(real_db.uri) as c:
            add_user(c, f"u{n}", cr=10)
        rid = f"race{n}"
        credits.reserve(real_db.uri, f"u{n}", rid, 6, "m")
        out = []
        fns = [lambda: credits.settle_to(real_db.uri, f"u{n}", rid, 2), lambda: credits.refund(real_db.uri, f"u{n}", rid, "x"),
               lambda: credits.settle_to(real_db.uri, f"u{n}", rid, 6), lambda: credits.refund(real_db.uri, f"u{n}", rid, "y")]
        ts = [threading.Thread(target=lambda f=f: out.append(f())) for f in fns]
        [t.start() for t in ts]; [t.join() for t in ts]
        with db.read(real_db.uri) as c:
            assert c.execute("SELECT COUNT(*) FROM ledger WHERE request_id=? AND kind='refund'", (rid,)).fetchone()[0] <= 1
            bal = c.execute("SELECT credits FROM users WHERE id=?", (f"u{n}",)).fetchone()[0]
        assert bal in (10 - 2, 10, 10 - 6), bal  # settled to 2, fully refunded, or fully charged: exactly one of them


WORKER = textwrap.dedent("""
    import sys
    sys.path.insert(0, sys.argv[1])
    from app import credits
    uri, wid, n = sys.argv[2], sys.argv[3], int(sys.argv[4])
    ok = 0
    for i in range(n):
        try:
            credits.reserve(uri, "u", f"{wid}-{i}", 1, "m"); ok += 1
        except credits.InsufficientCredits:
            pass
    print(ok)
""")


def test_four_separate_application_processes_cannot_double_spend(real_db):
    with db.tx(real_db.uri) as c:
        add_user(c, "u", cr=30)
    procs = [subprocess.Popen([sys.executable, "-c", WORKER, str(ROOT), real_db.uri, f"p{i}", "20"], stdout=subprocess.PIPE, text=True) for i in range(4)]
    won = sum(int(p.communicate(timeout=120)[0].strip()) for p in procs)
    assert all(p.returncode == 0 for p in procs)
    assert won == 30
    with db.read(real_db.uri) as c:
        assert c.execute("SELECT credits FROM users WHERE id=?", ("u",)).fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM ledger WHERE kind='reserve'").fetchone()[0] == 30
        assert integrity.check(c) == {}


def test_rate_limit_is_shared_between_processes_and_never_over_admits(real_db):
    code = ("import sys\nsys.path.insert(0, sys.argv[1])\nfrom app import security\n"
            "print(sum(security.rate_limit(sys.argv[2], 'k', 10, 60) for _ in range(10)))")
    procs = [subprocess.Popen([sys.executable, "-c", code, str(ROOT), real_db.uri], stdout=subprocess.PIPE, text=True) for _ in range(4)]
    assert sum(int(p.communicate(timeout=120)[0].strip()) for p in procs) <= 10


# Migration, dry-run, crash/resume and every rollback-safety scenario run against the real server through tests/test_mongo_migration.py ([REAL_MONGODB] parameter).


# ---------------------------------------------------------------- the whole application on a real replica set
def test_application_flow_signup_chat_billing_export_and_account_deletion(real_db, env, monkeypatch):
    sys.path.insert(0, str(ROOT / "tests"))
    from conftest import Client, balance, upgrade
    from test_costs_retries import make, ok_openai
    monkeypatch.setenv("MONGODB_URI", real_db.uri)  # Settings prefers it over DATABASE_PATH
    app = make(env, monkeypatch, lambda r: ok_openai(prompt=11, completion=5))
    assert app.state.settings.db_path == real_db.uri
    with Client(app) as c:
        assert c.signup().status_code == 201
        upgrade(app, "a@example.com", "pro", credits=100)
        assert c.post("/api/chat", {"model": "openai:gpt-main", "content": "hello"}).status_code == 200
        assert balance(app, "a@example.com") == 97
        assert c.get("/api/account/export").status_code == 200
        assert c.get("/api/usage").status_code == 200 and c.get("/api/health").json() == {"ok": True}
        assert c.delete("/api/account", {"password": "correct-horse-battery"}).status_code == 200
    with db.read(real_db.uri) as cx:
        for t in ("users", "conversations", "messages", "ledger", "usage_events", "sessions"):
            assert cx.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0, t
