"""Server-side admin management. There is deliberately NO public admin signup route.
Usage: python -m app.cli make-admin user@example.com | revoke-admin user@example.com | mfa-reset user@example.com | sweep-orphans | alert-test | check-integrity
mfa-reset is the lost-device recovery path: it removes an admin's second factor (audited); the admin signs in with the password and may enrol again."""
import sys

from . import db
from .config import get_settings


def metrics_ok() -> bool:
    from . import metrics
    return metrics.value("alert_webhook_delivered_total") >= 1 and metrics.value("alert_webhook_failures_total") == 0


def main(argv):
    if len(argv) == 2 and argv[1] == "sweep-orphans":  # MongoDB has no foreign keys: schedule this hourly (idempotent, safe while the app runs)
        from . import integrity
        s = get_settings(); db.migrate(s.db_path)
        print(integrity.sweep_orphans(s.db_path) or "no orphans"); return 0
    if len(argv) == 2 and argv[1] == "check-integrity":  # read-only; the post-restore check of the backup drill (tools/restore_drill.sh) and a manual audit at any time
        from . import integrity
        s = get_settings()
        with db.read(s.db_path) as c:
            bad = integrity.reconcile_balances(c)
            counts = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("users", "ledger", "conversations", "messages")}
        print({"counts": counts, "balance_mismatches": bad})
        return 0 if not bad else 1
    if len(argv) == 2 and argv[1] == "alert-test":  # proves the real alert path end to end: set ALERT_WEBHOOK_URL, run this, see the message arrive
        from . import alerts
        sink = alerts.sink_from_env()
        if sink is None:
            print("ALERT_WEBHOOK_URL is not set"); return 1
        alerts.register_sink(sink)
        alerts.emit(alerts.Alert("alert_test", "warning", "Test alert from `python -m app.cli alert-test`. If you can read this, alerting works.", "alert_test"), repeat_s=0)
        ok = sink.flush(15)
        print("delivered" if ok and metrics_ok() else "NOT delivered (see the log line alert_webhook_failed)"); return 0 if ok and metrics_ok() else 1
    if len(argv) != 3 or argv[1] not in ("make-admin", "revoke-admin", "mfa-reset"):
        print(__doc__); return 2
    s = get_settings(); db.migrate(s.db_path)
    if argv[1] == "mfa-reset":
        with db.tx(s.db_path) as c:
            uid = c.execute("SELECT id FROM users WHERE email=?", (argv[2].strip().lower(),)).fetchone()
            n = c.execute("DELETE FROM admin_mfa WHERE user_id=?", (uid[0],)).rowcount if uid else 0
            if n:
                c.execute("DELETE FROM sessions WHERE user_id=?", (uid[0],))
                c.execute("INSERT INTO audit_log(actor_id,action,target,created_at) VALUES (?,?,?,?)", ("cli", "mfa-reset", uid[0], db.now()))  # id, not e-mail
        print("ok" if n else "no MFA enrolled for that user"); return 0 if n else 1
    role = "admin" if argv[1] == "make-admin" else "user"
    with db.tx(s.db_path) as c:
        row = c.execute("SELECT id FROM users WHERE email=?", (argv[2].strip().lower(),)).fetchone()
        n = c.execute("UPDATE users SET role=? WHERE email=?", (role, argv[2].strip().lower())).rowcount if row else 0
        if n:
            c.execute("INSERT INTO audit_log(actor_id,action,target,created_at) VALUES (?,?,?,?)", ("cli", argv[1], row[0], db.now()))  # id, not e-mail
    print("ok" if n else "no such user"); return 0 if n else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
