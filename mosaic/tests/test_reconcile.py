"""Scheduled financial reconciliation: paged, bounded, read-only, never repairs, never hides. SQLite and tests/fakemongo.py (MOCK). Alerts go to an in-memory sink;
no external monitoring service exists."""
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from conftest import Client, upgrade
from test_costs_retries import make, ok_openai

from app import alerts, credits, db, integrity, maintenance, metrics, mongo_sql
from tests import fakemongo

mongo_sql.register_client_factory("fakemongo://", fakemongo.client_for)


@pytest.fixture(params=["sqlite", "fake-mock"])
def app(request, env, monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "r.db") if request.param == "sqlite" else f"fakemongo://{uuid.uuid4().hex}")
    monkeypatch.setenv("RECONCILE_PAGE", "4")
    monkeypatch.setattr(integrity.time if hasattr(integrity, "time") else __import__("time"), "sleep", lambda s: None)
    metrics.reset()
    alerts.reset([alerts.MemorySink()])
    a = make(env, monkeypatch, lambda r: ok_openai())
    yield a
    alerts.reset()


def sink():
    return alerts._sinks[0]


def users(app, n):
    with Client(app) as c:
        for i in range(n):
            assert c.signup(f"u{i}@example.com").status_code == 201


def uid_of(app, email):
    with db.read(app.state.settings.db_path) as c:
        return c.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()[0]


def snapshot(app):
    with db.read(app.state.settings.db_path) as c:
        return ([tuple(r) for r in c.execute("SELECT id, credits FROM users ORDER BY id")],
                [tuple(r) for r in c.execute("SELECT user_id, request_id, kind, amount FROM ledger ORDER BY user_id, request_id, kind")])


def test_clean_data_completes_a_paged_sweep_with_zero_mismatches_and_sets_health_gauges(app):
    users(app, 10)
    r = maintenance.run_reconcile(app)
    assert r == {"scanned": 10, "open_mismatches": 0}
    sm = maintenance.recon_summary(app)
    assert sm["sweeps_completed"] == 1 and sm["open_mismatch_count"] == 0 and sm["last_sweep_completed"]
    prom = metrics.prometheus()
    assert "reconcile_open_mismatches 0" in prom and "reconcile_last_complete_sweep_timestamp" in prom and "reconcile_users_checked_total 10" in prom
    assert sink().sent == []


def test_work_per_run_is_bounded_and_the_cursor_resumes_until_the_sweep_completes(app):
    users(app, 10)
    app.state.settings.reconcile_max_users_per_run = 4
    seen = []
    for _ in range(5):
        r = maintenance.run_reconcile(app)
        seen.append(r["scanned"])
        if maintenance.recon_summary(app)["sweeps_completed"]:
            break
    assert seen == [4, 4, 2] and maintenance.recon_summary(app)["sweeps_completed"] == 1
    assert maintenance._recon(app)["cursor"] == 0, "a completed sweep restarts from the beginning next time"


def test_a_mismatch_is_detected_reported_alerted_audited_and_never_repaired(app):
    users(app, 3)
    victim = uid_of(app, "u1@example.com")
    with db.tx(app.state.settings.db_path) as c:
        c.execute("UPDATE users SET credits=credits+99 WHERE id=?", (victim,))
    before = snapshot(app)
    maintenance.run_reconcile(app)
    assert snapshot(app) == before, "read-only: no balance and no ledger row changed"
    sm = maintenance.recon_summary(app)
    assert sm["open_mismatch_count"] == 1 and sm["open_mismatches"][0]["user_id"] == victim and sm["open_mismatches"][0]["delta"] == 99
    assert [a.name for a in sink().sent] == ["balance_ledger_mismatch"] and sink().sent[0].severity == "critical"
    with db.read(app.state.settings.db_path) as c:
        rows = c.execute("SELECT detail FROM audit_log WHERE action='reconcile_mismatch' AND target=?", (victim,)).fetchall()
    assert len(rows) == 1 and "delta=99" in rows[0][0]
    assert "reconcile_open_mismatches 1" in metrics.prometheus()
    # a second sweep neither duplicates the audit row nor re-pages within the throttle window, and the finding stays visible
    maintenance.run_reconcile(app)
    with db.read(app.state.settings.db_path) as c:
        assert c.execute("SELECT COUNT(*) FROM audit_log WHERE action='reconcile_mismatch'").fetchone()[0] == 1
    assert len(sink().sent) == 1 and maintenance.recon_summary(app)["open_mismatch_count"] == 1


def test_a_mismatch_stays_open_until_a_human_fixes_the_cause_and_a_later_sweep_sees_it_match(app):
    users(app, 2)
    victim = uid_of(app, "u0@example.com")
    with db.tx(app.state.settings.db_path) as c:
        c.execute("UPDATE users SET credits=credits-5 WHERE id=?", (victim,))
    maintenance.run_reconcile(app)
    assert maintenance.recon_summary(app)["open_mismatch_count"] == 1
    credits.grant(app.state.settings.db_path, victim, "fix:1", -5, "admin_adjust", "documented correction")  # NOT a fix: it changes both sides equally
    maintenance.run_reconcile(app)
    assert maintenance.recon_summary(app)["open_mismatch_count"] == 1, "an equal adjustment cannot hide the original difference"
    with db.tx(app.state.settings.db_path) as c:   # the operator repairs the underlying cause by an explicit, audited action
        c.execute("UPDATE users SET credits=credits+5 WHERE id=?", (victim,))
    maintenance.run_reconcile(app)
    sm = maintenance.recon_summary(app)
    assert sm["open_mismatch_count"] == 0 and sm["resolved_total"] == 1 and "reconcile_open_mismatches 0" in metrics.prometheus()


def test_read_skew_is_not_reported_as_a_mismatch(app, monkeypatch):
    users(app, 2)
    healthy = uid_of(app, "u0@example.com")
    real = integrity.reconcile_page
    monkeypatch.setattr(integrity, "reconcile_page", lambda c, after, page: ([(healthy, 12345, 0)], None, 2) if after == 0 else real(c, after, page))
    maintenance.run_reconcile(app)
    assert maintenance.recon_summary(app)["open_mismatch_count"] == 0 and sink().sent == [], "the re-read shows the balance and ledger agree"


def test_an_interrupted_run_resumes_from_the_last_completed_page_and_loses_nothing(app, monkeypatch):
    users(app, 10)
    victim = uid_of(app, "u9@example.com")  # last page
    with db.tx(app.state.settings.db_path) as c:
        c.execute("UPDATE users SET credits=credits+1 WHERE id=?", (victim,))
    real, calls, failed = integrity.reconcile_page, [], []

    def flaky(c, after, page):
        calls.append(after)
        if len(calls) == 2 and not failed:
            failed.append(1)
            raise ConnectionError("database went away")
        return real(c, after, page)
    monkeypatch.setattr(integrity, "reconcile_page", flaky)
    assert maintenance.run_reconcile(app) is None, "failure reported to the caller, not swallowed"
    st = app.state.maint["reconcile"]
    assert st["failures"] == 1 and "ConnectionError" in st["last_error"]
    assert [a.name for a in sink().sent] == ["maintenance_job_failed"]
    assert maintenance._recon(app)["cursor"] > 0, "page 1 was completed and kept"
    calls.clear()
    maintenance.run_reconcile(app)  # recovery
    assert calls[0] > 0, "resumed from the cursor, not from the beginning"
    sm = maintenance.recon_summary(app)
    assert sm["sweeps_completed"] == 1 and sm["open_mismatch_count"] == 1 and sm["open_mismatches"][0]["user_id"] == victim
    assert app.state.maint["reconcile"]["last_error"] is None


def test_a_broken_alert_sink_cannot_break_reconciliation(app):
    class Boom:
        def send(self, a):
            raise RuntimeError("pager down")
    alerts.reset([Boom(), alerts.MemorySink()])
    users(app, 2)
    with db.tx(app.state.settings.db_path) as c:
        c.execute("UPDATE users SET credits=credits+3 WHERE id=?", (uid_of(app, "u0@example.com"),))
    assert maintenance.run_reconcile(app) is not None
    assert len(alerts._sinks[1].sent) == 1 and "alert_sink_failures_total" in metrics.prometheus()


def test_alert_repeats_are_throttled_by_fingerprint():
    alerts.reset([alerts.MemorySink()])
    a = alerts.Alert("x", "error", "s", "x:1", at=1000.0)
    assert alerts.emit(a) and not alerts.emit(alerts.Alert("x", "error", "s", "x:1", at=1100.0)) and alerts.emit(alerts.Alert("x", "error", "s", "x:2", at=1100.0))
    assert alerts.emit(alerts.Alert("x", "error", "s", "x:1", at=1000.0 + alerts.REPEAT_S + 1))
    with pytest.raises(ValueError):
        alerts.emit(alerts.Alert("x", "loud", "s", "x:3"))
    alerts.reset()


def test_reconciliation_health_is_visible_to_admins_only(app):
    users(app, 3)
    with db.tx(app.state.settings.db_path) as c:
        c.execute("UPDATE users SET credits=credits+7 WHERE id=?", (uid_of(app, "u1@example.com"),))
    maintenance.run_reconcile(app)
    with Client(app) as c:
        assert c.login("u0@example.com").status_code == 200
        assert c.c.get("/api/admin/ops").status_code in (401, 403)
        c.signup("boss@example.com")
        upgrade(app, "boss@example.com", "pro", credits=10)
        with db.tx(app.state.settings.db_path) as cx:
            cx.execute("UPDATE users SET role='admin' WHERE email='boss@example.com'")
        r = c.c.get("/api/admin/ops")
    assert r.status_code == 200 and r.json()["reconciliation"]["open_mismatch_count"] == 1 and r.json()["intervals_s"]["reconcile"] == 0
