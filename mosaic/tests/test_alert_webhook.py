"""Real alert delivery path: WebhookSink -> HTTP POST to a LOCAL server (a real socket, not a mock). TESTED LOCALLY.
Not tested: a real Slack/Discord/PagerDuty endpoint (BLOCKED: needs your webhook URL; run `python -m app.cli alert-test`)."""
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import alerts, cli, metrics


class Hook:
    def __init__(self, status=200, delay=0.0):
        self.got, self.status, self.delay = [], status, delay
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["content-length"]))
                outer.got.append(json.loads(body))
                time.sleep(outer.delay)
                self.send_response(outer.status); self.end_headers()

            def log_message(self, *a): pass
        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}/hook"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self): self.srv.shutdown()


@pytest.fixture
def hook():
    h = Hook(); metrics.reset(); alerts.reset()
    yield h
    h.close(); alerts.reset()


def A(sev="error", fp="t:1"): return alerts.Alert("balance_ledger_mismatch", sev, "user abc123 balance differs from ledger by 5", fp, {"user": "abc123"})


@pytest.mark.parametrize("fmt,key", [("slack", "text"), ("discord", "content"), ("json", "name")])
def test_alert_is_delivered_in_each_format(hook, fmt, key):
    s = alerts.WebhookSink(hook.url, fmt); alerts.register_sink(s)
    assert alerts.emit(A()) and s.flush()
    assert len(hook.got) == 1 and key in hook.got[0]
    assert "balance_ledger_mismatch" in json.dumps(hook.got[0]) and metrics.value("alert_webhook_delivered_total") == 1


def test_emit_never_waits_for_a_slow_endpoint(hook):
    hook.delay = 1.0
    s = alerts.WebhookSink(hook.url); alerts.register_sink(s)
    t = time.time()
    for i in range(5): alerts.emit(A(fp=f"t:{i}"))
    assert time.time() - t < 0.3, "alert emission must return immediately; delivery is on a background thread"
    assert s.flush(15)


def test_dead_endpoint_is_counted_never_raised_and_the_caller_is_unaffected(hook):
    hook.close()
    s = alerts.WebhookSink(hook.url, timeout_s=0.5); alerts.register_sink(s)
    assert alerts.emit(A()) is True and s.flush(10)
    assert metrics.value("alert_webhook_failures_total") == 1 and metrics.value("alert_webhook_delivered_total") == 0


def test_non_2xx_is_a_failure(hook):
    hook.status = 500
    s = alerts.WebhookSink(hook.url); alerts.register_sink(s)
    alerts.emit(A()); assert s.flush(10) and metrics.value("alert_webhook_failures_total") == 1


def test_flood_is_bounded_and_drops_are_counted(hook):
    hook.delay = 0.3
    s = alerts.WebhookSink(hook.url, maxsize=3); alerts.register_sink(s)
    for i in range(30): alerts.emit(A(fp=f"flood:{i}"))
    assert metrics.value("alert_webhook_dropped_total") >= 20
    s.flush(30)


def test_same_fingerprint_is_still_throttled_before_it_reaches_the_sink(hook):
    s = alerts.WebhookSink(hook.url); alerts.register_sink(s)
    assert alerts.emit(A()) and not alerts.emit(A()); s.flush(); assert len(hook.got) == 1


@pytest.mark.parametrize("url", ["http://hooks.example.com/x", "ftp://x", "", "https://", "javascript:alert(1)", "http://127.0.0.1.evil.com/x"])
def test_unsafe_or_malformed_urls_are_refused(url):
    with pytest.raises(ValueError):
        alerts.WebhookSink(url)


def test_bad_format_is_refused_so_a_typo_cannot_silently_disable_alerting():
    with pytest.raises(ValueError):
        alerts.sink_from_env({"ALERT_WEBHOOK_URL": "https://hooks.example.com/x", "ALERT_WEBHOOK_FORMAT": "slak"})


def test_unset_means_no_sink_and_has_external_sink_reflects_registration(hook):
    assert alerts.sink_from_env({}) is None and not alerts.has_external_sink()
    alerts.register_sink(alerts.WebhookSink(hook.url)); assert alerts.has_external_sink()


def test_cli_alert_test_proves_delivery_end_to_end(hook, monkeypatch, capsys):
    monkeypatch.setenv("ALERT_WEBHOOK_URL", hook.url)
    assert cli.main(["x", "alert-test"]) == 0 and "delivered" in capsys.readouterr().out and "alerting works" in json.dumps(hook.got)


def test_cli_alert_test_without_configuration_fails_loudly(monkeypatch, capsys):
    monkeypatch.delenv("ALERT_WEBHOOK_URL", raising=False)
    assert cli.main(["x", "alert-test"]) == 1


def test_cli_check_integrity_passes_on_a_consistent_database_and_fails_on_a_tampered_one(tmp_path, monkeypatch, capsys):
    from app import db
    path = str(tmp_path / "i.db")
    monkeypatch.setenv("DATABASE_PATH", path)
    monkeypatch.delenv("MONGODB_URI", raising=False)
    db.migrate(path)
    with db.tx(path) as c:
        c.execute("INSERT INTO users(id,email,password_hash,credits,credits_period_start,created_at) VALUES ('u1','a@b.c','x',10,1,1)")
        c.execute("INSERT INTO ledger(user_id,amount,kind,request_id,created_at) VALUES ('u1',10,'grant','r1',1)")
    assert cli.main(["x", "check-integrity"]) == 0
    with db.tx(path) as c:
        c.execute("UPDATE users SET credits=999 WHERE id='u1'")
    assert cli.main(["x", "check-integrity"]) == 1 and "u1" in capsys.readouterr().out
