"""SQLite -> MongoDB migration tool. Every test runs twice: [fake-mock] = tests/fakemongo.py (TESTED AGAINST MOCK) and [REAL_MONGODB] = a real replica set
from MONGODB_TEST_URI (BLOCKED/skipped when unset; never reported as passed)."""
import hashlib
import os
import sqlite3
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "tools"))

import sqlite_to_mongo as m

from app import credits, db, integrity, mongo_sql
from tests import fakemongo
from tests.mongo_real_support import REAL_PARAM, RealDb

mongo_sql.register_client_factory("fakemongo://", fakemongo.client_for)


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def build_source(path, n_users=4):
    db.migrate(path)
    with db.tx(path) as c:
        for i in range(n_users):
            c.execute("INSERT INTO users(id,email,email_canonical,password_hash,credits,credits_period_start,created_at,plan_source) VALUES (?,?,?,?,?,?,?,?)",
                      (f"u{i}", f"u{i}@x.com", None if i == 3 else f"u{i}@x.com", "h", 10 * (i + 1), 1000 + i, 1000 + i, "payment" if i == 1 else None))
            c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,status,note,created_at) VALUES (?,?,?,?,?,?,?)", (f"u{i}", f"g{i}", "grant", 10 * (i + 1), "complete", "free", 1000 + i))
        c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,model,status,created_at) VALUES (?,?,?,?,?,?,?)", ("u0", "r1", "reserve", -4, "m", "complete", 2000))
        c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,model,status,created_at) VALUES (?,?,?,?,?,?,?)", ("u0", "r1", "refund", 3, "m", "refunded", 2001))
        c.execute("INSERT INTO projects(id,user_id,name,created_at) VALUES (?,?,?,?)", ("p1", "u0", "P", 5))
        c.execute("INSERT INTO conversations(id,user_id,project_id,title,created_at,updated_at) VALUES (?,?,?,?,?,?)", ("c1", "u0", "p1", "T", 5, 6))
        for k in range(7):
            c.execute("INSERT INTO messages(id,conversation_id,user_id,role,content,created_at) VALUES (?,?,?,?,?,?)", (f"m{k}", "c1", "u0", "user", f"hello {k} ünï", 7))
        c.execute("INSERT INTO usage_events(user_id,request_id,model,credits,status,created_at,cost_micros) VALUES (?,?,?,?,?,?,?)", ("u0", "r1", "m", 1, "complete", 2001, 1234))
        c.execute("INSERT INTO webhook_events(event_id,received_at) VALUES (?,?)", ("evt1", 3))
        c.execute("INSERT INTO model_settings(model_id,enabled) VALUES (?,?)", ("mm", 0))
    return path


@pytest.fixture
def src(tmp_path):
    return build_source(str(tmp_path / "src.db"))


@pytest.fixture(params=["fake-mock", REAL_PARAM])
def uri(request, monkeypatch):
    if request.param == "fake-mock":
        monkeypatch.setenv("MONGODB_DB", "mosaic")
        yield f"fakemongo://{uuid.uuid4().hex}"
        return
    r = RealDb(monkeypatch)   # sets MONGODB_DB to a unique throw-away database, dropped afterwards
    yield r.uri
    r.drop()


def run(src, uri, mode="migrate", **kw):
    lines = []
    rc = m.run(src, uri, mode, confirm_database=kw.pop("confirm", os.environ["MONGODB_DB"]), out=lines.append, **kw)
    return rc, "\n".join(lines)


def state(uri):
    d = mongo_sql.database(uri)
    return {n: (d[n].count_documents({}), sorted(d[n].index_information())) for n in d.list_collection_names()}


def test_dry_run_performs_no_writes_at_all_not_even_collections_indexes_or_metadata(src, uri):
    before = state(uri)
    rc, out = run(src, uri, "dry-run", confirm=None)
    assert rc == 0 and "nothing was written" in out
    assert state(uri) == before == {}, "no collection, index or marker may be created"


def test_dry_run_on_a_nonempty_unmarked_target_is_refused_and_still_writes_nothing(src, uri):
    db.migrate(uri)
    with db.tx(uri) as c:
        c.execute("INSERT INTO users(id,email,password_hash,credits_period_start,created_at) VALUES (?,?,?,?,?)", ("prod", "prod@x.com", "h", 1, 1))
    before = state(uri)
    rc, out = run(src, uri, "dry-run", confirm=None)
    assert rc == 2 and "not empty" in out and state(uri) == before


def test_full_migration_is_verified_and_leaves_the_source_byte_identical(src, uri):
    h = sha(src)
    rc, out = run(src, uri)
    assert rc == 0 and "complete and verified" in out, out
    assert sha(src) == h, "source file must be untouched"
    rc2, out2 = run(src, uri, "verify", confirm=None)
    assert rc2 == 0 and "per-user balances: 4 users identical" in out2
    d = mongo_sql.database(uri)
    assert d["_meta"].find_one({"_id": "migration"})["state"] == "complete"
    with db.read(uri) as c:
        assert c.execute("SELECT credits FROM users WHERE id=?", ("u2",)).fetchone()[0] == 30
        assert integrity.check(c) == {}
    assert credits.reserve(uri, "u1", "after", 5, "m") == 15  # app works on migrated data; new ids continue past the copied maximum
    with db.read(uri) as c:
        assert c.execute("SELECT MAX(id) FROM ledger").fetchone()[0] == 7  # 6 copied rows + 1 new


def test_a_second_run_against_a_completed_target_is_refused(src, uri):
    assert run(src, uri)[0] == 0
    rc, out = run(src, uri)
    assert rc == 2 and "already complete" in out


def test_wrong_database_confirmation_writes_nothing(src, uri):
    rc, out = run(src, uri, confirm="some-other-db")
    assert rc == 2 and "confirm-database" in out and state(uri) == {}


def test_unrelated_data_in_the_target_is_never_overwritten_or_mixed(src, uri):
    db.migrate(uri)
    with db.tx(uri) as c:
        c.execute("INSERT INTO users(id,email,password_hash,credits,credits_period_start,created_at) VALUES (?,?,?,?,?,?)", ("prod", "prod@x.com", "h", 999, 1, 1))
    before = state(uri)
    rc, out = run(src, uri)
    assert rc == 2 and "no migration marker" in out and state(uri) == before
    with db.read(uri) as c:
        assert c.execute("SELECT credits FROM users WHERE id=?", ("prod",)).fetchone()[0] == 999


def test_crash_midway_then_resume_completes_without_duplicates(src, uri):
    with pytest.raises(RuntimeError, match="simulated crash"):
        run(src, uri, batch=3, _crash_after_rows=5)
    d = mongo_sql.database(uri)
    assert d["_meta"].find_one({"_id": "migration"})["state"] == "in_progress"
    partial = sum(d[t].count_documents({}) for t in m.ORDER)
    assert 0 < partial < 40
    rc, out = run(src, uri)  # a plain re-run must not blindly continue
    assert rc == 2 and "--resume" in out
    rc, out = run(src, uri, "resume", batch=3)
    assert rc == 0 and "complete and verified" in out, out
    s = sqlite3.connect(src)
    for t in m.ORDER:
        assert d[t].count_documents({}) == s.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0], t
    assert run(src, uri, "verify", confirm=None)[0] == 0


def test_resume_refuses_when_the_source_changed_since_the_interrupted_run(src, uri):
    with pytest.raises(RuntimeError):
        run(src, uri, batch=3, _crash_after_rows=5)
    with db.tx(src) as c:
        c.execute("UPDATE users SET credits=credits+1 WHERE id=?", ("u0",))
    rc, out = run(src, uri, "resume")
    assert rc == 2 and "DIFFERENT source" in out


def test_resume_refuses_to_overwrite_a_copied_row_that_was_altered(src, uri):
    with pytest.raises(RuntimeError):
        run(src, uri, batch=3, _crash_after_rows=5)
    d = mongo_sql.database(uri)
    t = next(t for t in m.ORDER if d[t].count_documents({}))
    first = d[t].find_one({})
    d[t].update_one({"_rowid": first["_rowid"]}, {"$set": {next(iter(m.TABLES[t]["cols"])): "TAMPERED"}})
    rc, out = run(src, uri, "resume")
    assert rc == 2 and "DIFFERENT; refusing to overwrite" in out


def test_verify_detects_a_changed_balance_a_missing_row_and_a_lost_unique_index(src, uri):
    assert run(src, uri)[0] == 0
    d = mongo_sql.database(uri)
    d["users"].update_one({"id": "u1"}, {"$set": {"credits": 999}})
    rc, out = run(src, uri, "verify", confirm=None)
    assert rc == 1 and "user balances differ" in out and "users: 4 rows but content digest differs" in out
    d["users"].update_one({"id": "u1"}, {"$set": {"credits": 20}})
    d["ledger"].delete_many({"request_id": "g2"})
    rc, out = run(src, uri, "verify", confirm=None)
    assert rc == 1 and "ledger: row count" in out and "per-user ledger" in out
    for name, info in list(d["users"].index_information().items()):
        if info.get("unique") and [k for k, _ in info["key"]] == ["email"]:
            d["users"].drop_index(name)
    rc, out = run(src, uri, "verify", confirm=None)
    assert "unique index on ['email'] is missing" in out


def test_source_modified_during_the_run_fails_and_leaves_the_marker_in_progress(src, uri, monkeypatch):
    real, calls = m.source_fingerprint, []

    def changing(c):
        calls.append(1)
        fp = real(c)
        if len(calls) >= 2:
            fp["users"]["sha256"] = "changed"
        return fp
    monkeypatch.setattr(m, "source_fingerprint", changing)
    rc, out = run(src, uri)
    assert rc == 3 and "changed while it was being migrated" in out
    assert mongo_sql.database(uri)["_meta"].find_one({"_id": "migration"})["state"] == "in_progress"


def test_rollback_wipes_only_a_marked_migration_and_the_source_stays_usable(src, uri):
    h = sha(src)
    assert run(src, uri)[0] == 0
    rc, out = run(src, uri, "rollback", confirm="wrong")
    assert rc == 2
    rc, out = run(src, uri, "rollback")
    assert rc == 0
    d = mongo_sql.database(uri)
    assert all(d[t].count_documents({}) == 0 for t in m.ORDER) and d["_meta"].find_one({"_id": "migration"}) is None
    assert sha(src) == h
    assert credits.reserve(src, "u0", "still-works", 1, "m") >= 0  # the SQLite database of record is still fully usable


def _total(uri):
    d = mongo_sql.database(uri)
    return sum(d[t].count_documents({}) for t in m.ORDER)


def _snapshot(uri):
    d = mongo_sql.database(uri)
    return {t: sorted(map(repr, d[t].find({}))) for t in m.ORDER}


@pytest.fixture
def migrated(src, uri):
    assert run(src, uri)[0] == 0
    return src, uri


def _refused_and_untouched(src, uri, expect):
    h, snap = sha(src), _snapshot(uri)
    rc, out = run(src, uri, "rollback")
    assert rc == 2, out
    assert expect in out, out
    assert _snapshot(uri) == snap, "a refused rollback must not delete or change anything"
    assert mongo_sql.database(uri)["_meta"].find_one({"_id": "migration"})["state"] == "complete"
    assert sha(src) == h
    return out


def test_rollback_refuses_after_a_record_was_inserted_after_cutover(migrated):
    src, uri = migrated
    credits.reserve(uri, "u1", "post-cutover", 2, "m")
    _refused_and_untouched(src, uri, "ledger: 1 inserted")


def test_rollback_refuses_after_an_existing_record_was_updated_after_cutover(migrated):
    src, uri = migrated
    with db.tx(uri) as c:
        c.execute("UPDATE users SET credits = credits + 1 WHERE id=?", ("u2",))  # same row count, one value changed
    out = _refused_and_untouched(src, uri, "users: 0 inserted, 1 updated, 0 deleted")


def test_rollback_refuses_after_an_existing_record_was_deleted_after_cutover(migrated):
    src, uri = migrated
    with db.tx(uri) as c:
        c.execute("DELETE FROM users WHERE id=?", ("u3",))
    _refused_and_untouched(src, uri, "0 inserted, 0 updated, 1 deleted")


def test_rollback_refuses_one_delete_plus_one_insert_with_an_unchanged_count(migrated):
    """The reported P0: collection counts are equal, content is not."""
    src, uri = migrated
    before = mongo_sql.database(uri)["users"].count_documents({})
    with db.tx(uri) as c:
        c.execute("DELETE FROM users WHERE id=?", ("u3",))
        c.execute("INSERT INTO users(id,email,email_canonical,password_hash,credits,credits_period_start,created_at) VALUES (?,?,?,?,?,?,?)",
                  ("new", "new@x.com", "new@x.com", "h", 5, 1, 1))
    assert mongo_sql.database(uri)["users"].count_documents({}) == before
    out = _refused_and_untouched(src, uri, "users: 1 inserted, 0 updated, 1 deleted")
    assert "would delete" in out


def test_rollback_refuses_after_a_ledger_amount_was_modified(migrated):
    src, uri = migrated
    mongo_sql.database(uri)["ledger"].update_one({"request_id": "g1"}, {"$set": {"amount": 11}})  # direct tamper, counts identical
    _refused_and_untouched(src, uri, "ledger: 0 inserted, 1 updated, 0 deleted")


def test_rollback_refuses_when_the_sqlite_source_changed_after_migration(migrated):
    src, uri = migrated
    with db.tx(src) as c:
        c.execute("UPDATE users SET credits = credits + 1 WHERE id=?", ("u0",))
    h, snap = sha(src), _snapshot(uri)
    rc, out = run(src, uri, "rollback")
    assert rc == 2 and "SQLITE SOURCE DIFFERS" in out and _snapshot(uri) == snap
    assert sha(src) == h


def test_rollback_with_wrong_database_confirmation_refuses_even_with_force(migrated):
    src, uri = migrated
    snap = _snapshot(uri)
    rc, out = run(src, uri, "rollback", confirm="not-this-db", force_discard_new_data=True)
    assert rc == 2 and "--confirm-database" in out and _snapshot(uri) == snap


def test_rollback_without_any_confirmation_refuses(migrated):
    src, uri = migrated
    rc, out = run(src, uri, "rollback", confirm=None)
    assert rc == 2 and _total(uri) > 0


def test_forced_rollback_prints_exactly_what_is_destroyed_and_removes_only_application_data(migrated):
    src, uri = migrated
    d = mongo_sql.database(uri)
    d["unrelated"].insert_one({"keep": "me"})            # someone else's collection in the same database
    credits.reserve(uri, "u1", "post-cutover", 2, "m")
    with db.tx(uri) as c:
        c.execute("DELETE FROM users WHERE id=?", ("u3",))
    h = sha(src)
    plan_rc, plan = run(src, uri, "rollback-plan", confirm=None)
    assert plan_rc == 0 and "REFUSED without --force-discard-new-data" in plan and _total(uri) > 0
    rc, out = run(src, uri, "rollback", force_discard_new_data=True)
    assert rc == 0, out
    assert "WARNING --force-discard-new-data" in out and "deletions are simply not restored" in out and "ledger: 1 inserted" in out and "users: 0 inserted, 1 updated, 1 deleted" in out
    assert _total(uri) == 0 and d["_meta"].find_one({"_id": "migration"}) is None
    assert d["unrelated"].count_documents({}) == 1, "collections that are not application tables must never be touched"
    assert sha(src) == h


def test_rollback_plan_never_writes(migrated):
    src, uri = migrated
    snap = _snapshot(uri)
    assert run(src, uri, "rollback-plan", confirm=None)[0] == 0
    assert _snapshot(uri) == snap


def test_clean_rollback_when_the_target_exactly_matches_the_source(migrated):
    src, uri = migrated
    h = sha(src)
    plan_rc, plan = run(src, uri, "rollback-plan", confirm=None)
    assert "Rollback is clean" in plan
    rc, out = run(src, uri, "rollback")
    assert rc == 0 and "WARNING" not in out
    assert _total(uri) == 0 and sha(src) == h


def test_a_half_finished_interrupted_migration_can_be_rolled_back_without_force(src, uri):
    with pytest.raises(RuntimeError):
        run(src, uri, batch=3, _crash_after_rows=5)
    assert 0 < _total(uri)
    rc, out = run(src, uri, "rollback")
    assert rc == 0, out
    assert _total(uri) == 0


def test_a_crash_in_the_middle_of_rollback_can_be_finished_by_running_it_again(migrated, monkeypatch):
    src, uri = migrated
    d = mongo_sql.database(uri)
    d["_meta"].update_one({"_id": "migration"}, {"$set": {"state": "rolling_back"}})
    d["ledger"].delete_many({})                          # as if the first attempt had already deleted some collections
    rc, out = run(src, uri, "rollback")
    assert rc == 0, out
    assert _total(uri) == 0


def test_rollback_does_not_delete_the_counters_of_unrelated_collections(migrated):
    src, uri = migrated
    d = mongo_sql.database(uri)
    d["_counters"].insert_one({"_id": "someone_elses_collection", "n": 7})
    assert run(src, uri, "rollback")[0] == 0
    assert d["_counters"].find_one({"_id": "someone_elses_collection"})["n"] == 7


def test_rollback_without_a_marker_refuses_to_touch_foreign_data(src, uri):
    db.migrate(uri)
    with db.tx(uri) as c:
        c.execute("INSERT INTO users(id,email,password_hash,credits_period_start,created_at) VALUES (?,?,?,?,?)", ("prod", "p@x.com", "h", 1, 1))
    rc, out = run(src, uri, "rollback")
    assert rc == 2 and "no migration marker" in out
    with db.read(uri) as c:
        assert c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1


def test_source_with_a_different_schema_version_is_refused(tmp_path, uri):
    p = str(tmp_path / "old.db")
    db.migrate(p)
    c = sqlite3.connect(p); c.execute("PRAGMA user_version=3"); c.commit(); c.close()
    rc, out = run(p, uri, "dry-run", confirm=None)
    assert rc == 2 and "schema version" in out
