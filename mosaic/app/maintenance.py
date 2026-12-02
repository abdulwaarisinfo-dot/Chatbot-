"""Periodic maintenance: stale-reserve reaper and orphan sweep. Both are idempotent and safe to run in every process at once.
Failures are never silent: each run records a metric, a gauge with the last success time (alert when it goes stale) and an ERROR log line,
and the state is exposed to admins at /api/admin/ops."""
from __future__ import annotations

import asyncio
import time

from . import alerts, credits, db, integrity, metrics, tombstones


def _state(app) -> dict:
    if not hasattr(app.state, "maint"):
        app.state.maint = {}
    return app.state.maint


def _record(app, job: str, started: float, result=None, error: Exception | None = None) -> None:
    st = _state(app).setdefault(job, {"runs": 0, "failures": 0, "last_ok": None, "last_error": None, "last_result": None})
    st["runs"] += 1
    metrics.inc("maintenance_runs_total", job=job)
    metrics.observe_seconds("maintenance_seconds", time.monotonic() - started, job=job)
    if error is None:
        st.update(last_ok=int(time.time()), last_error=None, last_result=result)
        metrics.set_gauge("maintenance_last_success_timestamp", time.time(), job=job)
    else:
        st["failures"] += 1
        st["last_error"] = f"{type(error).__name__}: {str(error)[:200]}"
        metrics.inc("maintenance_failures_total", job=job)
        app.state.log.error("maintenance_failed", extra={"job": job, "detail": type(error).__name__})
        alerts.emit(alerts.Alert("maintenance_job_failed", "error", f"maintenance job {job} failed: {type(error).__name__}", f"maintenance_job_failed:{job}",
                                 {"job": job, "failures": st["failures"]}))


def run_reaper(app) -> int | None:
    t0 = time.monotonic()
    try:
        n = credits.reap_stale_reserves(app.state.settings.db_path)
        if n:
            metrics.inc("stale_reserves_refunded_total", n)
        _record(app, "reaper", t0, {"refunded": n})
        return n
    except Exception as e:
        _record(app, "reaper", t0, error=e)
        return None


def run_sweep(app) -> dict | None:
    t0 = time.monotonic()
    try:
        fixed = integrity.sweep_orphans(app.state.settings.db_path)
        for k, v in fixed.items():
            metrics.inc("orphans_removed_total", v, key=k)
        _record(app, "orphan_sweep", t0, {"removed": sum(fixed.values()), "by_key": fixed})
        return fixed
    except Exception as e:  # includes SweepAborted: stays visible (metric, log, /api/admin/ops) until a human looks
        _record(app, "orphan_sweep", t0, error=e)
        return None


def run_storage_cleanup(app) -> dict | None:
    """Deletes objects whose database rows are gone (see app/tombstones.py). Bounded per run. Pages (alert) when the oldest pending object is
    older than an hour or one has failed 5 times: that is data that should be gone and is not."""
    t0, s = time.monotonic(), app.state.settings
    try:
        r = tombstones.process(s.db_path, app.state.storage, 500)
        if r["deleted"]:
            metrics.inc("storage_objects_deleted_total", r["deleted"])
        if r["failed"]:
            metrics.inc("storage_failures_total", r["failed"], op="delete")
        st = tombstones.stats(s.db_path)
        metrics.set_gauge("storage_tombstones_pending", st["pending"])
        metrics.set_gauge("storage_tombstones_oldest_age_seconds", st["oldest_age_s"])
        if st["stalled"]:
            alerts.emit(alerts.Alert("storage_cleanup_stalled", "error", f"{st['pending']} deleted uploads are still in object storage (oldest {st['oldest_age_s']}s, {st['stuck']} retried repeatedly)",
                                     "storage_cleanup_stalled", st))
        _record(app, "storage_cleanup", t0, {**r, **st})
        return r
    except Exception as e:
        _record(app, "storage_cleanup", t0, error=e)
        return None


def _recon(app) -> dict:
    if not hasattr(app.state, "recon"):
        app.state.recon = {"cursor": 0, "sweep_started": None, "sweep_scanned": 0, "sweep_findings": {}, "open_mismatches": {}, "sweeps_completed": 0,
                           "last_sweep_completed": None, "last_run": None, "resolved_total": 0}
    return app.state.recon


def run_reconcile(app) -> dict | None:
    """Read-only financial reconciliation: users.credits must equal SUM(ledger.amount) for every user. NEVER corrects a balance and never hides
    a difference: every confirmed mismatch is logged at ERROR, written once per day to audit_log, alerted, exposed on /api/admin/ops and held in the
    `reconcile_open_mismatches` gauge until a human fixes the cause (an admin_adjust ledger entry) and a later sweep sees it match.
    Work per run is bounded (RECONCILE_MAX_USERS_PER_RUN, RECONCILE_PAGE users per read). The cursor advances only after a page was fully
    checked, so an interrupted or failed run resumes from the last completed page (the cursor is in memory: a restart begins a new sweep)."""
    s, st, t0 = app.state.settings, _recon(app), time.monotonic()
    done_this_run = 0
    try:
        while done_this_run < s.reconcile_max_users_per_run:
            if st["sweep_started"] is None:
                st.update(sweep_started=int(time.time()), sweep_scanned=0, sweep_findings={})
            with db.read(s.db_path) as c:
                suspects, nxt, scanned = integrity.reconcile_page(c, st["cursor"], s.reconcile_page)
            for uid, _b, _t in suspects:
                hit = integrity.confirm_mismatch(s.db_path, uid)
                if hit:
                    _found(app, st, uid, hit[0], hit[1])
            st["sweep_scanned"] += scanned
            done_this_run += scanned
            metrics.inc("reconcile_users_checked_total", scanned)
            if nxt is None:
                _complete_sweep(app, st)
                break
            st["cursor"] = nxt  # only after the whole page was checked
        st["last_run"] = int(time.time())
        metrics.set_gauge("reconcile_last_run_timestamp", time.time())
        _record(app, "reconcile", t0, {"scanned_this_run": done_this_run, "sweep_scanned": st["sweep_scanned"], "open_mismatches": len(st["open_mismatches"])})
        return {"scanned": done_this_run, "open_mismatches": len(st["open_mismatches"])}
    except Exception as e:  # cursor untouched: the next run re-checks this page and continues
        _record(app, "reconcile", t0, error=e)
        return None


def recon_summary(app) -> dict:
    st = _recon(app)
    return {"enabled": app.state.settings.reconcile_interval_s > 0, "open_mismatch_count": len(st["open_mismatches"]),
            "open_mismatches": [{"user_id": u, **v} for u, v in sorted(st["open_mismatches"].items())[:50]],
            "sweeps_completed": st["sweeps_completed"], "last_sweep_completed": st["last_sweep_completed"], "last_run": st["last_run"],
            "current_sweep_scanned": st["sweep_scanned"], "resolved_total": st["resolved_total"],
            "note": "read-only: balances are never corrected automatically; fix the cause with a documented admin adjustment"}


def _found(app, st: dict, uid: str, balance: int, ledger_sum: int) -> None:
    delta = balance - ledger_sum
    st["sweep_findings"][uid] = {"balance": balance, "ledger_sum": ledger_sum, "delta": delta, "found_at": int(time.time())}
    metrics.inc("reconcile_mismatches_found_total")
    app.state.log.error("balance_ledger_mismatch", extra={"user_id": uid, "balance": balance, "ledger_sum": ledger_sum, "delta": delta})
    detail = f"balance={balance} ledger_sum={ledger_sum} delta={delta}"
    path = app.state.settings.db_path
    with db.read(path) as c:
        seen = c.execute("SELECT 1 FROM audit_log WHERE action='reconcile_mismatch' AND target=? AND created_at>?", (uid, db.now() - 86400)).fetchone()
    if not seen:
        db.run_tx(path, lambda c: c.execute("INSERT INTO audit_log(actor_id,action,target,detail,created_at) VALUES (?,?,?,?,?)",
                                            (None, "reconcile_mismatch", uid, detail, db.now())))
    alerts.emit(alerts.Alert("balance_ledger_mismatch", "critical", f"credit balance and ledger disagree for user {uid} (delta {delta})",
                             f"balance_ledger_mismatch:{uid}", {"user_id": uid, "balance": balance, "ledger_sum": ledger_sum, "delta": delta}))


def _complete_sweep(app, st: dict) -> None:
    prev = set(st["open_mismatches"])
    st["open_mismatches"] = dict(st["sweep_findings"])
    resolved = prev - set(st["open_mismatches"])
    if resolved:
        st["resolved_total"] += len(resolved)
        app.state.log.warning("balance_ledger_mismatch_resolved", extra={"user_ids": sorted(resolved)[:20], "count": len(resolved)})
    st.update(cursor=0, sweep_started=None, sweeps_completed=st["sweeps_completed"] + 1, last_sweep_completed=int(time.time()))
    metrics.set_gauge("reconcile_open_mismatches", len(st["open_mismatches"]))
    metrics.set_gauge("reconcile_last_complete_sweep_timestamp", time.time())
    metrics.inc("reconcile_sweeps_total")


async def loop(app) -> None:
    s = app.state.settings
    last = {"reaper": time.monotonic(), "orphan_sweep": time.monotonic(), "reconcile": time.monotonic() - s.reconcile_interval_s + 30, "storage_cleanup": time.monotonic()}  # startup already reaped once; first periodic run is one interval later
    jobs = {"reaper": (s.reaper_interval_s, run_reaper), "orphan_sweep": (s.orphan_sweep_interval_s, run_sweep),
            "reconcile": (s.reconcile_interval_s, run_reconcile), "storage_cleanup": (s.storage_cleanup_interval_s, run_storage_cleanup)}
    while True:
        now = time.monotonic()
        for name, (every, fn) in jobs.items():
            if every > 0 and now - last[name] >= every:
                last[name] = now
                await asyncio.to_thread(fn, app)
        await asyncio.sleep(5)
