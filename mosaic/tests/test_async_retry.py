"""Database writes and their retry back-off run in worker threads, never on the asyncio event loop. Backend: tests/fakemongo.py (MOCK) and SQLite.
Conflicts / unknown commits are INJECTED, so this proves scheduling and the retry/no-rerun policy, not real MongoDB conflict behaviour (BLOCKED here)."""
import asyncio
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from conftest import Client, upgrade
from test_costs_retries import make, ok_openai
from test_tx_retry import conflict, inject

from app import credits, db, engine, metrics, mongo_sql
from app.providers.base import Delta
from tests import fakemongo
from tests.test_mongo_audit import _Labelled

mongo_sql.register_client_factory("fakemongo://", fakemongo.client_for)


@pytest.fixture
def mongo(monkeypatch, tmp_path):
    uri = f"fakemongo://{uuid.uuid4().hex}"
    db.migrate(uri)
    metrics.reset()
    return uri


def slow_pause(monkeypatch, secs=0.3):
    monkeypatch.setattr(mongo_sql, "_pause", lambda *a, **k: time.sleep(secs))


async def lag_probe(stop: asyncio.Event, out: list):
    last = time.monotonic()
    while not stop.is_set():
        await asyncio.sleep(0.01)
        now = time.monotonic()
        out.append(now - last)
        last = now


def test_retry_backoff_does_not_block_the_event_loop(mongo, monkeypatch):
    slow_pause(monkeypatch)
    inject(monkeypatch, lambda n, real, s: conflict(s) if n <= 2 else real(s))
    runs = []

    def body(c):
        runs.append(1)
        c.execute("INSERT INTO audit_log(actor_id,action,target,detail,created_at) VALUES (?,?,?,?,?)", (None, "t", "", "", db.now()))

    async def go():
        stop, gaps = asyncio.Event(), []
        probe = asyncio.create_task(lag_probe(stop, gaps))
        t0 = time.monotonic()
        await db.atx(mongo, body)
        took = time.monotonic() - t0
        stop.set(); await probe
        return took, max(gaps)
    took, worst = asyncio.run(go())
    assert len(runs) == 3 and took >= 0.55, "two conflicts, two real back-off pauses, third attempt commits"
    assert worst < 0.1, f"the event loop stalled {worst:.3f}s during back-off"
    with db.read(mongo) as c:
        assert c.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 1


def test_a_request_in_back_off_does_not_delay_other_requests(env, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", f"fakemongo://{uuid.uuid4().hex}")
    app = make(env, monkeypatch, lambda r: ok_openai())
    slow_pause(monkeypatch, 0.4)
    with Client(app) as cl:
        cl.signup(); upgrade(app, "a@example.com", "pro", credits=100)
        armed = [0]

        def behaviour(n, real, s):
            if armed[0] and armed[0] <= 2:
                armed[0] += 1
                return conflict(s)
            return real(s)
        inject(monkeypatch, behaviour)
        slow = {}

        def slow_request():
            t = time.monotonic()
            slow["r"] = cl.post("/api/projects", {"name": "P"}); slow["t"] = time.monotonic() - t
        armed[0] = 1
        th = threading.Thread(target=slow_request); th.start()
        time.sleep(0.1)
        fast = []
        while th.is_alive():
            t = time.monotonic(); r = cl.c.get("/api/health"); fast.append((time.monotonic() - t, r.status_code))
        th.join()
        assert slow["r"].status_code in (200, 201) and slow["t"] >= 0.7, "the slow request really backed off twice"
        assert fast and all(code == 200 for _, code in fast)
        assert max(t for t, _ in fast) < 0.3, f"other requests were delayed by another request's back-off: {max(t for t, _ in fast):.3f}s"
    assert "db_tx_on_event_loop_total" not in metrics.prometheus() or " 0" in metrics.prometheus().split("db_tx_on_event_loop_total")[1][:6]


def test_exhausted_retries_raise_txexhausted_and_commit_nothing(mongo, monkeypatch):
    monkeypatch.setattr(mongo_sql, "_pause", lambda *a, **k: None)
    inject(monkeypatch, lambda n, real, s: conflict(s))
    runs = []

    async def go():
        with pytest.raises(db.TxExhausted):
            await db.atx(mongo, lambda c: (runs.append(1), c.execute("INSERT INTO audit_log(actor_id,action,target,detail,created_at) VALUES (?,?,?,?,?)",
                                                                          (None, "x", "", "", 1))), attempts=4)
    asyncio.run(go())
    assert len(runs) == 4
    with db.read(mongo) as c:
        assert c.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0


def test_unknown_commit_result_is_never_rerun_even_through_atx(mongo, monkeypatch):
    monkeypatch.setattr(mongo_sql, "_pause", lambda *a, **k: None)
    runs = []

    def unknown(n, real, s):
        raise _Labelled("UnknownTransactionCommitResult")
    inject(monkeypatch, unknown)

    async def go():
        with pytest.raises(db.CommitUnknown):
            await db.atx(mongo, lambda c: (runs.append(1), c.execute("INSERT INTO audit_log(actor_id,action,target,detail,created_at) VALUES (?,?,?,?,?)",
                                                                          (None, "x", "", "", 1))))
    asyncio.run(go())
    assert runs == [1], "the transaction body ran exactly once"


def test_strict_guard_rejects_a_write_transaction_on_the_event_loop(mongo, monkeypatch):
    monkeypatch.setenv("MOSAIC_STRICT_LOOP", "1")
    async def go():
        with pytest.raises(RuntimeError, match="event loop thread"):
            with db.tx(mongo) as c:
                c.execute("SELECT 1 FROM users LIMIT 1")
    asyncio.run(go())
    assert "db_tx_on_event_loop_total" in metrics.prometheus()


def test_the_same_write_is_fine_through_atx_and_sqlite_behaves_identically(tmp_path):
    p = str(tmp_path / "s.db"); db.migrate(p)

    async def go():
        await db.atx(p, lambda c: c.execute("INSERT INTO audit_log(actor_id,action,target,detail,created_at) VALUES (?,?,?,?,?)", (None, "ok", "", "", 1)))
    asyncio.run(go())
    with db.read(p) as c:
        assert c.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 1


@pytest.mark.parametrize("backend", ["sqlite", "fake-mock"])
def test_cancelling_a_stream_still_settles_the_ledger_exactly_once(env, monkeypatch, backend, tmp_path):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "c.db") if backend == "sqlite" else f"fakemongo://{uuid.uuid4().hex}")
    app = make(env, monkeypatch, lambda r: ok_openai())
    with Client(app) as cl:
        cl.signup()
    s = app.state.settings
    with db.read(s.db_path) as c:
        uid = c.execute("SELECT id FROM users").fetchone()[0]
    app.state.inflight = {}
    model = {"id": "openai:gpt-main", "provider": "openai", "model_name": "m", "credits": 3,
             "pricing_versions": [{"effective_from": None, "input": 1.0, "cached_input": 0.1, "output": 2.0}]}
    cid = db.new_id()
    with db.tx(s.db_path) as cx:
        cx.execute("INSERT INTO conversations(id,user_id,project_id,title,starred,created_at,updated_at) VALUES (?,?,?,?,?,?,?)", (cid, uid, None, "t", 0, 1, 1))

    class Slow:
        async def stream(self, *a):
            yield Delta("x" * 30)
            await asyncio.sleep(30)

    async def go():
        monkeypatch.setattr(engine, "build_provider", lambda *a: Slow())
        await asyncio.to_thread(credits.reserve, s.db_path, uid, "rid-x", 3, model["id"])

        async def consume():
            async for _ in engine.generate(app, uid, model, "sys", [{"role": "user", "content": "y" * 30}], request_id="rid-x", conversation_id=cid):
                pass
        t = asyncio.create_task(consume())
        await asyncio.sleep(0.3)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    asyncio.run(go())
    with db.read(s.db_path) as c:
        kinds = [tuple(r) for r in c.execute("SELECT kind, status FROM ledger WHERE request_id='rid-x' ORDER BY kind")]
        ev = c.execute("SELECT status FROM usage_events WHERE request_id='rid-x'").fetchall()
        assert c.execute("SELECT credits FROM users WHERE id=?", (uid,)).fetchone()[0] == c.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE user_id=?", (uid,)).fetchone()[0]
    assert kinds == [("reserve", "complete")] and len(ev) == 1, "output was produced, so the charge stays, settled once, with no refund row"
