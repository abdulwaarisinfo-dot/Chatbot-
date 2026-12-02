"""Transaction retry policy on the application routes. Backend: tests/fakemongo.py, a MOCK. Conflicts and unknown commits are INJECTED at commit time;
this proves the retry/no-retry policy and exactly-once effect, not real MongoDB conflict behaviour (see tests/test_mongo_real.py for that, BLOCKED here).
Policy under test:  TransientTransactionError -> body re-run (bounded, jittered), nothing was committed;
                    UnknownTransactionCommitResult -> only the commit is retried; if still unknown -> 503 'outcome_unknown', body NEVER re-run;
                    retries exhausted -> 503 'busy' + Retry-After, nothing committed."""
import random
import sys
import threading
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from conftest import Client, upgrade
from test_costs_retries import make, ok_openai

from app import db, metrics, mongo_sql
from tests import fakemongo
from tests.test_mongo_audit import _Labelled

mongo_sql.register_client_factory("fakemongo://", fakemongo.client_for)


@pytest.fixture
def app(env, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", f"fakemongo://{uuid.uuid4().hex}")
    monkeypatch.setattr(mongo_sql, "_pause", lambda *a, **k: None)  # no real sleeping in tests
    metrics.reset()
    return make(env, monkeypatch, lambda r: ok_openai())


def projects(app):
    with db.read(app.state.settings.db_path) as c:
        return c.execute("SELECT COUNT(*) FROM projects").fetchone()[0]


def inject(monkeypatch, behaviour):
    """behaviour(n, real, self) is called for every commit; it either calls real(self), aborts + raises, etc."""
    real, n = fakemongo.FakeSession.commit_transaction, [0]

    def commit(self):
        n[0] += 1
        return behaviour(n[0], real, self)
    monkeypatch.setattr(fakemongo.FakeSession, "commit_transaction", commit)
    return n


def conflict(self):
    self.abort_transaction()  # a server-side transient failure aborts the transaction: nothing committed
    raise _Labelled("TransientTransactionError")


def test_a_route_that_hits_two_write_conflicts_succeeds_once(app, monkeypatch):
    with Client(app) as c:
        assert c.signup().status_code == 201
        upgrade(app, "a@example.com", "pro", credits=100)
        inject(monkeypatch, lambda n, real, s: conflict(s) if n <= 2 else real(s))
        r = c.post("/api/projects", {"name": "P"})
        assert r.status_code in (200, 201), r.text
    assert projects(app) == 1, "retries must not duplicate the effect"
    assert "db_tx_retries_total" in metrics.prometheus()


def test_exhausted_retries_return_503_busy_and_commit_nothing(app, monkeypatch):
    with Client(app) as c:
        assert c.signup().status_code == 201
        upgrade(app, "a@example.com", "pro", credits=100)
        n = inject(monkeypatch, lambda n, real, s: conflict(s))
        r = c.post("/api/projects", {"name": "P"})
        assert r.status_code == 503 and r.json()["error"]["code"] == "busy" and r.headers["retry-after"] == "1"
    assert projects(app) == 0
    assert n[0] == 6, "bounded: exactly the configured number of attempts, no storm"
    assert "db_tx_exhausted_total" in metrics.prometheus()


def test_unknown_commit_result_is_never_rerun_and_returns_503_outcome_unknown(app, monkeypatch):
    bodies = []
    real_exec = mongo_sql.MongoConn.execute

    def spy(self, sql, params=()):
        if sql.startswith("INSERT INTO projects"):
            bodies.append(1)
        return real_exec(self, sql, params)
    monkeypatch.setattr(mongo_sql.MongoConn, "execute", spy)
    with Client(app) as c:
        assert c.signup().status_code == 201
        upgrade(app, "a@example.com", "pro", credits=100)
        done = []

        def applied_but_unconfirmed(n, real, s):
            if not done:
                real(s); done.append(1)  # the first commit really happened; the client just never heard back
            raise _Labelled("UnknownTransactionCommitResult")
        inject(monkeypatch, applied_but_unconfirmed)
        r = c.post("/api/projects", {"name": "P"})
        assert r.status_code == 503 and r.json()["error"]["code"] == "outcome_unknown"
    assert len(bodies) == 1, "the body must run exactly once"
    assert projects(app) == 1, "applied once, not duplicated by a retry"


def test_unknown_commit_that_resolves_on_commit_retry_succeeds_without_rerunning(app, monkeypatch):
    runs = []
    real_exec = mongo_sql.MongoConn.execute
    monkeypatch.setattr(mongo_sql.MongoConn, "execute", lambda self, sql, params=(): (runs.append(1) if sql.startswith("INSERT INTO projects") else None, real_exec(self, sql, params))[1])
    with Client(app) as c:
        assert c.signup().status_code == 201
        upgrade(app, "a@example.com", "pro", credits=100)
        inject(monkeypatch, lambda n, real, s: (_ for _ in ()).throw(_Labelled("UnknownTransactionCommitResult")) if n == 1 else real(s))
        assert c.post("/api/projects", {"name": "P"}).status_code in (200, 201)
    assert len(runs) == 1 and projects(app) == 1


def test_non_transient_errors_are_not_retried(app, monkeypatch):
    with Client(app) as c:
        assert c.signup().status_code == 201
        upgrade(app, "a@example.com", "pro", credits=100)
        n = inject(monkeypatch, lambda n, real, s: (_ for _ in ()).throw(RuntimeError("disk on fire")))
        assert c.post("/api/projects", {"name": "P"}).status_code == 500
    assert n[0] == 1


def test_business_errors_inside_a_retried_body_are_not_swallowed_as_conflicts(app):
    with Client(app) as c:
        assert c.signup().status_code == 201
        upgrade(app, "a@example.com", "pro", credits=100)
        r = c.c.patch("/api/projects/nope", json={"name": "x"}, headers={"X-CSRF-Token": c.csrf})
        assert r.status_code in (200, 404)  # a missing project is an application answer, never a retry


def test_concurrent_creates_under_random_conflicts_apply_each_effect_exactly_once(app, monkeypatch):
    rng = random.Random(7)
    lock = threading.Lock()

    def flaky(n, real, s):
        with lock:
            fail = rng.random() < 0.4
        return conflict(s) if fail else real(s)
    with Client(app) as c:
        assert c.signup().status_code == 201
        upgrade(app, "a@example.com", "pro", credits=100)
        inject(monkeypatch, flaky)
        statuses = []

        def work(i):
            statuses.append(c.post("/api/projects", {"name": f"P{i}"}).status_code)
        ts = [threading.Thread(target=work, args=(i,)) for i in range(16)]
        [t.start() for t in ts]; [t.join() for t in ts]
    ok = sum(s in (200, 201) for s in statuses)
    assert ok == projects(app), "every 2xx corresponds to exactly one row; every 503 to none"
    assert all(s in (200, 201, 503) for s in statuses)
    assert ok >= 12, "with 40% injected conflicts and 6 attempts nearly all requests succeed"


def test_attempts_helper_reruns_only_on_transient_and_stops_after_success(monkeypatch):
    monkeypatch.setattr(mongo_sql, "_pause", lambda *a, **k: None)
    u = f"fakemongo://{uuid.uuid4().hex}"
    db.migrate(u)
    ran = []
    for a in db.attempts(u):
        with a as c:
            ran.append(1)
            c.execute("INSERT INTO model_settings(model_id,enabled) VALUES (?,?)", (f"m{len(ran)}", 1))
            if len(ran) < 3:
                raise _Labelled("TransientTransactionError")
    assert len(ran) == 3
    with db.read(u) as c:
        assert [r[0] for r in c.execute("SELECT model_id FROM model_settings")] == ["m3"], "aborted attempts left nothing behind"


def test_sqlite_attempts_runs_the_body_once(tmp_path):
    p = str(tmp_path / "a.db"); db.migrate(p)
    ran = []
    for a in db.attempts(p):
        with a as c:
            ran.append(1)
            c.execute("INSERT INTO model_settings(model_id,enabled) VALUES (?,?)", ("m", 1))
    assert ran == [1]
