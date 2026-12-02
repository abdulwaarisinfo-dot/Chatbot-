"""Hardening round 2: foreign keys, orphan repair, cascade-delete race, transaction-retry semantics, stale-reserve reaper, indexes.
Fixtures: sqlite (real SQLite), fake-mock (tests/fakemongo.py, a MOCK) and REAL_MONGODB (skipped as BLOCKED without MONGODB_TEST_URI)."""
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import credits, db, integrity, mongo_sql
from tests import fakemongo
from tests.mongo_real_support import REAL_PARAM, RealDb
from tests.test_mongo_audit import _Labelled, uadd

mongo_sql.register_client_factory("fakemongo://", fakemongo.client_for)


def _make(request, tmp_path, monkeypatch, kinds):
    if request.param == "REAL_MONGODB":
        r = RealDb(monkeypatch); db.migrate(r.uri); yield r.uri; r.drop(); return
    p = str(tmp_path / "a.db") if request.param == "sqlite" else f"fakemongo://{uuid.uuid4().hex}"
    db.migrate(p); yield p


@pytest.fixture(params=["sqlite", "fake-mock", REAL_PARAM])
def path(request, tmp_path, monkeypatch):
    yield from _make(request, tmp_path, monkeypatch, None)


@pytest.fixture(params=["fake-mock", REAL_PARAM])
def mpath(request, tmp_path, monkeypatch):
    yield from _make(request, tmp_path, monkeypatch, None)


def count(p, t, where=None, args=()):
    with db.read(p) as c:
        return c.execute(f"SELECT COUNT(*) FROM {t}" + (f" WHERE {where}" if where else ""), args).fetchone()[0]


def conv(c, cid, uid):
    c.execute("INSERT INTO conversations(id,user_id,title,created_at,updated_at) VALUES (?,?,?,?,?)", (cid, uid, "t", 1, 1))


def msg(c, mid, cid, uid):
    c.execute("INSERT INTO messages(id,conversation_id,user_id,role,content,created_at) VALUES (?,?,?,?,?,?)", (mid, cid, uid, "user", "hello", 1))


# ---------------------------------------------------------------- foreign keys
def test_a_child_of_a_deleted_or_missing_parent_is_refused_on_every_backend(path):
    with db.tx(path) as c:
        uadd(c, "u"); conv(c, "c1", "u")
    with pytest.raises(db.IntegrityError):
        with db.tx(path) as c:
            msg(c, "m1", "no-such-conversation", "u")
    with db.tx(path) as c:
        c.execute("DELETE FROM users WHERE id=?", ("u",))
    with pytest.raises(db.IntegrityError):  # the exact shape of the cascade race: insert after the parent's delete committed
        with db.tx(path) as c:
            msg(c, "m2", "c1", "u")
    assert count(path, "messages") == 0 and count(path, "conversations") == 0


def test_child_with_a_valid_parent_and_a_null_optional_fk_is_accepted(path):
    with db.tx(path) as c:
        uadd(c, "u"); conv(c, "c1", "u")  # conversations.project_id is NULL
        msg(c, "m1", "c1", "u")
    assert count(path, "messages") == 1


# ---------------------------------------------------------------- cascade-delete race
def test_cascade_delete_leaves_no_straggler_after_purge_children(mpath):
    """A transaction that overlapped the deletion can commit a child the cascade never saw. purge_children (run after commit) removes it."""
    with db.tx(mpath) as c:
        uadd(c, "u"); uadd(c, "keep"); conv(c, "c1", "u"); msg(c, "m1", "c1", "u"); conv(c, "ck", "keep"); msg(c, "mk", "ck", "keep")
    with db.tx(mpath) as c:
        c.execute("DELETE FROM users WHERE id=?", ("u",))
    d = mongo_sql.database(mpath)  # the straggler: committed by a transaction whose snapshot predated the delete
    d["messages"].insert_one({"id": "late", "conversation_id": "c1", "user_id": "u", "role": "user", "content": "x", "created_at": 1, "_rowid": 10_000})
    d["sessions"].insert_one({"token_hash": "late", "user_id": "u", "csrf": "c", "created_at": 1, "expires_at": 2, "_rowid": 10_001})
    assert count(mpath, "messages", "user_id=?", ("u",)) == 1
    n = integrity.purge_children(mpath, "users", "u")
    assert n >= 2
    assert count(mpath, "messages", "user_id=?", ("u",)) == 0 and count(mpath, "sessions", "user_id=?", ("u",)) == 0
    assert count(mpath, "messages", "user_id=?", ("keep",)) == 1, "other users' rows are never touched"
    assert integrity.purge_children(mpath, "users", "u") == 0  # idempotent


def test_purge_children_does_nothing_while_the_parent_still_exists(mpath):
    with db.tx(mpath) as c:
        uadd(c, "u"); conv(c, "c1", "u"); msg(c, "m1", "c1", "u")
    assert integrity.purge_children(mpath, "users", "u") == 0
    assert count(mpath, "messages") == 1


def test_sweep_orphans_repairs_all_foreign_keys_and_never_touches_live_rows(mpath):
    with db.tx(mpath) as c:
        uadd(c, "u"); conv(c, "c1", "u"); msg(c, "m-live", "c1", "u")
    d = mongo_sql.database(mpath)
    d["messages"].insert_one({"id": "m-orphan", "conversation_id": "ghost", "user_id": "u", "role": "user", "content": "x", "created_at": 1, "_rowid": 9001})
    d["conversations"].insert_one({"id": "c-orphan", "user_id": "ghost-user", "title": "t", "created_at": 1, "updated_at": 1, "_rowid": 9002})
    with db.read(mpath) as c:
        assert any(k.startswith("orphan:") for k in integrity.check(c))
    fixed = integrity.sweep_orphans(mpath)
    assert fixed.get("messages.conversation_id", 0) >= 1 and fixed.get("conversations.user_id", 0) >= 1
    assert count(mpath, "messages", "id=?", ("m-live",)) == 1 and count(mpath, "conversations", "id=?", ("c1",)) == 1
    with db.read(mpath) as c:
        assert integrity.check(c) == {}
    assert integrity.sweep_orphans(mpath) == {}  # idempotent


def test_sweep_reads_children_before_parents_so_a_new_parent_is_never_mistaken_for_a_missing_one(mpath, monkeypatch):
    """A parent+child created while the sweep runs (after its child read) must survive: the child read happens first, the parent lookup second."""
    with db.tx(mpath) as c:
        uadd(c, "u")
    real = mongo_sql.MongoConn.execute
    fired = []

    def racy(self, sql, params=()):
        out = real(self, sql, params)
        if sql.startswith("SELECT rowid, user_id FROM sessions") and not fired:
            fired.append(1)
            with db.tx(mpath) as c:  # a brand-new user with a session appears right after the sweep listed session owners
                uadd(c, "newbie")
                c.execute("INSERT INTO sessions(token_hash,user_id,csrf,created_at,expires_at) VALUES (?,?,?,?,?)", ("t-new", "newbie", "c", 1, 99))
        return out
    monkeypatch.setattr(mongo_sql.MongoConn, "execute", racy)
    integrity.sweep_orphans(mpath)
    assert fired and count(mpath, "sessions", "user_id=?", ("newbie",)) == 1 and count(mpath, "users", "id=?", ("newbie",)) == 1


# ---------------------------------------------------------------- transaction-retry semantics
def test_unknown_commit_result_is_never_treated_as_safe_to_rerun(monkeypatch):
    """PyMongo's contract: only TransientTransactionError means 'nothing committed, run the body again'. After exhausting commit retries the
    error must surface, not re-run a body whose commit might already have applied."""
    u = f"fakemongo://{uuid.uuid4().hex}"
    db.migrate(u)
    ran = []

    def flaky(self):
        raise _Labelled("UnknownTransactionCommitResult")
    monkeypatch.setattr(fakemongo.FakeSession, "commit_transaction", flaky)

    def body(c):
        ran.append(1); uadd(c, "u")
    with pytest.raises(db.CommitUnknown):
        mongo_sql.run_tx(u, body)
    assert len(ran) == 1, "body must not be re-run after an unknown commit result"


def test_transient_error_reruns_the_body_and_the_effect_lands_exactly_once(monkeypatch):
    u = f"fakemongo://{uuid.uuid4().hex}"
    db.migrate(u)
    with db.tx(u) as c:
        uadd(c, "u", cr=10)
    n = []

    def body(c):
        n.append(1)
        c.execute("UPDATE users SET credits = credits - 1 WHERE id=?", ("u",))
        if len(n) < 3:
            raise _Labelled("TransientTransactionError")
    mongo_sql.run_tx(u, body)
    assert len(n) == 3
    assert count(u, "users", "credits=?", (9,)) == 1, "aborted attempts must roll back"


def test_a_duplicate_key_loser_is_retried_and_sees_the_winners_row(mpath):
    with db.tx(mpath) as c:
        uadd(c, "u", cr=5)
    credits.reserve(mpath, "u", "same-request", 2, "m")
    with pytest.raises(ValueError, match="duplicate request_id"):
        credits.reserve(mpath, "u", "same-request", 2, "m")  # a replay is refused, never charged twice
    assert count(mpath, "users", "credits=?", (3,)) == 1
    assert count(mpath, "ledger", "request_id=?", ("same-request",)) == 1


# ---------------------------------------------------------------- stale-reserve reaper and indexes
def test_reaper_refunds_only_stale_pending_reserves_and_never_reads_the_whole_refund_history(path, monkeypatch):
    with db.tx(path) as c:
        uadd(c, "u", cr=100)
    for i in range(30):  # settled history that must not be re-read: refunded reserves
        credits.reserve(path, "u", f"old{i}", 1, "m"); credits.refund(path, "u", f"old{i}", "failed")
    credits.reserve(path, "u", "stale1", 3, "m"); credits.reserve(path, "u", "stale2", 4, "m"); credits.reserve(path, "u", "fresh", 5, "m")
    with db.tx(path) as c:
        c.execute("UPDATE ledger SET created_at = created_at - 7200 WHERE request_id IN (?,?)", ("stale1", "stale2"))
    seen = []
    real = mongo_sql.MongoConn.execute if path.startswith(("fakemongo", "mongodb")) else None
    if real:
        def spy(self, sql, params=()):
            seen.append(sql); return real(self, sql, params)
        monkeypatch.setattr(mongo_sql.MongoConn, "execute", spy)
    assert credits.reap_stale_reserves(path) == 2
    if real:
        assert not any("kind='refund'" in q and "request_id IN" not in q and "request_id=?" not in q for q in seen), "must not scan every refund"
    with db.read(path) as c:
        bal = c.execute("SELECT credits FROM users WHERE id=?", ("u",)).fetchone()[0]
        assert bal == 95, "only the fresh 5-credit reservation stays charged"
        assert integrity.check(c, stale_after_s=1800) == {}
    assert credits.reap_stale_reserves(path) == 0  # idempotent


def test_a_refunded_reserve_leaves_the_pending_range_and_legacy_rows_are_healed(path):
    with db.tx(path) as c:
        uadd(c, "u", cr=10)
    credits.reserve(path, "u", "r1", 3, "m"); credits.refund(path, "u", "r1", "x")
    assert count(path, "ledger", "request_id=? AND kind='reserve' AND status='pending'", ("r1",)) == 0
    with db.tx(path) as c:  # a row refunded before the marker existed
        c.execute("UPDATE ledger SET status='pending', created_at = created_at - 7200 WHERE request_id=? AND kind='reserve'", ("r1",))
    assert credits.reap_stale_reserves(path) == 0, "already refunded: no second refund"
    assert count(path, "ledger", "request_id=? AND kind='reserve' AND status='pending'", ("r1",)) == 0
    with db.read(path) as c:
        assert c.execute("SELECT credits FROM users WHERE id=?", ("u",)).fetchone()[0] == 10


def test_access_path_indexes_for_the_reaper_and_message_search_exist_on_mongo(mpath):
    d = mongo_sql.database(mpath)
    def keys(t): return {tuple(k for k, _ in v["key"]) for v in d[t].index_information().values()}
    assert ("kind", "status", "created_at") in keys("ledger"), "stale-reserve reaper"
    assert ("request_id", "kind") in keys("ledger"), "refund lookup by request"
    assert ("user_id", "conversation_id") in keys("messages"), "per-user message search"
    assert ("conversation_id", "created_at") in keys("messages")
