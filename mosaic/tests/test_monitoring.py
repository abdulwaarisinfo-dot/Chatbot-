"""Monitoring: metrics and structured logs cover failures, latency, tokens, cost and settlement errors, and never contain secrets or content."""
import json

import httpx2 as httpx
import pytest
from conftest import Client, make_admin, upgrade
from test_costs_retries import chat, make, ok_openai

from app import credits, db, metrics

CANARY = "CANARY-PROMPT-TEXT-7731"
PW = "correct-horse-battery"


@pytest.fixture(autouse=True)
def _reset():
    metrics.reset()


def counter(name, **labels):
    return sum(c["value"] for c in metrics.snapshot()["counters"] if c["name"] == name and all(c["labels"].get(k) == v for k, v in labels.items()))


@pytest.fixture()
def capsys():  # name kept so tests read naturally: captures the real JSON log lines through the app's own formatter
    import io
    import logging

    from app.main import JsonFormatter
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(JsonFormatter())
    lg = logging.getLogger("mosaic")
    lg.addHandler(h)
    lg.setLevel(logging.INFO)

    class Cap:
        def readouterr(self):
            class R:
                out = buf.getvalue()
            return R
    yield Cap()
    lg.removeHandler(h)


def log_lines(capsys):
    out = capsys.readouterr().out
    return [json.loads(x) for x in out.splitlines() if x.startswith("{")], out


def test_successful_request_records_tokens_cost_latency_and_a_log_line(env, monkeypatch, capsys):
    app = make(env, monkeypatch, lambda r: ok_openai(prompt=1000, completion=200))
    with Client(app) as c:
        c.signup(); upgrade(app, "a@example.com", "pro", credits=100)
        assert c.post("/api/chat", {"model": "openai:gpt-main", "content": f"hello {CANARY}"}).status_code == 200
    assert counter("requests_total", status="complete") == 1
    assert counter("tokens_total", kind="input") == 1000 and counter("tokens_total", kind="output") == 200
    assert counter("provider_cost_micros_total") == 1400  # 1000*1 + 200*2 on the test price list
    assert counter("provider_calls_total", status="ok") == 1
    assert [h for h in metrics.snapshot()["latency_seconds"] if h["name"] == "provider_latency_seconds"][0]["count"] == 1
    lines, out = log_lines(capsys)
    rc = [x for x in lines if x["msg"] == "request_complete"][0]
    assert (rc["input_tokens"], rc["output_tokens"], rc["cost_micros"], rc["status"]) == (1000, 200, 1400, "complete") and "latency_ms" in rc
    assert CANARY not in out and PW not in out and "test-key-not-real" not in out


def test_provider_failures_are_counted_and_logged_without_leaking_error_bodies(env, monkeypatch, capsys):
    leaked = "sk-live-ABCDEF1234567890 and my private prompt"
    app = make(env, monkeypatch, lambda r: httpx.Response(500, json={"error": {"message": leaked}}))
    with Client(app) as c:
        c.signup()
        chat(c)
    assert counter("provider_calls_total", status="failed") == 3  # three attempts
    assert counter("requests_total", status="failed") == 1
    lines, out = log_lines(capsys)
    assert any(x["msg"] == "provider_call_failed" and x["provider"] == "openai" for x in lines)
    assert "sk-live" not in out and "private prompt" not in out


def test_settlement_error_is_logged_counted_and_the_answer_is_not_lost(env, monkeypatch, capsys):
    app = make(env, monkeypatch, lambda r: ok_openai())
    def boom(*a, **k):
        raise RuntimeError("ledger down")
    monkeypatch.setattr(credits, "settle_to", boom)
    with Client(app) as c:
        c.signup(); upgrade(app, "a@example.com", "pro", credits=100)
        r = chat(c)
        assert "event: done" in r.text
        cid = [json.loads(l[5:]) for l in r.text.splitlines() if l.startswith("data:") and "conversation_id" in l][0]["conversation_id"]
        assert any(m["role"] == "assistant" for m in c.get(f"/api/conversations/{cid}/messages").json()["messages"])
    assert counter("credit_settlement_errors_total") == 1
    lines, _ = log_lines(capsys)
    assert any(x["msg"] == "credit_settlement_error" and x["detail"] == "RuntimeError" for x in lines)
    # the reservation is still pending, so the reaper recovers it rather than leaving credits stuck forever
    with db.tx(app.state.settings.db_path) as c2:
        c2.execute("UPDATE ledger SET created_at=created_at-7200")
    assert credits.reap_stale_reserves(app.state.settings.db_path, 1800) == 1


def test_webhook_failures_are_counted(env, monkeypatch, capsys):
    app = make(env, monkeypatch, lambda r: ok_openai())
    with Client(app) as c:
        assert c.c.post("/api/billing/webhook", content=b"{}", headers={"x-signature": "bad"}).status_code == 401
    assert counter("webhook_failures_total", code="bad_signature") == 1
    lines, _ = log_lines(capsys)
    assert any(x["msg"] == "webhook_rejected" and x["code"] == "bad_signature" for x in lines)


def test_document_failures_are_counted_without_the_filename_or_content(env, monkeypatch, capsys):
    app = make(env, monkeypatch, lambda r: ok_openai())
    with Client(app) as c:
        c.signup(); upgrade(app, "a@example.com", "pro", credits=100)
        r = c.post("/api/files", files={"file": (f"{CANARY}.pdf", b"%PDF-1.4 not really a pdf", "application/pdf")})
        assert r.status_code == 422
    assert counter("doc_parse_failures_total", reason="rejected") == 1
    lines, out = log_lines(capsys)
    assert any(x["msg"] == "doc_parse_failed" and x["reason"] == "rejected" for x in lines) and CANARY not in out


def test_application_exceptions_are_counted(env, monkeypatch, capsys):
    app = make(env, monkeypatch, lambda r: ok_openai())
    import app.main as mm
    async def kaboom(request):
        raise ValueError("secret=hunter2 inside message")
    monkeypatch.setattr(mm, "me", kaboom)
    app2 = make(env, monkeypatch, lambda r: ok_openai())
    with Client(app2, raise_server_exceptions=False) if "raise_server_exceptions" in Client.__init__.__code__.co_varnames else Client(app2) as c:
        pass
    # exercise the handler directly: it is what Starlette calls for any uncaught exception
    import asyncio
    class Req:
        class state: request_id = "r1"
        class url: path = "/api/x"
        class app_: pass
    Req.app = type("A", (), {"state": type("S", (), {"log": app.state.log})()})()
    resp = asyncio.run(mm.unhandled(Req, ValueError("secret=hunter2")))
    assert resp.status_code == 500 and counter("app_exceptions_total", type="ValueError") == 1
    _, out = log_lines(capsys)
    assert "hunter2" not in out


def test_redaction_masks_credentials_in_log_text():
    for s in ("key sk-abcdefghijklmnop", "Bearer abcdefghijkl123", "api_key=abc123xyz", "password: hunter2", "AIzaSyABCDEFGHIJKLMNOP"):
        assert "[redacted]" in metrics.redact(s), s
    assert metrics.redact("plain text") == "plain text"


def test_metrics_endpoints_are_protected(env, monkeypatch):
    monkeypatch.setenv("METRICS_TOKEN", "scrape-token-123")
    app = make(env, monkeypatch, lambda r: ok_openai())
    with Client(app) as c, Client(app) as anon:
        assert anon.get("/metrics").status_code == 404
        assert anon.c.get("/metrics", headers={"authorization": "Bearer wrong"}).status_code == 404
        r = anon.c.get("/metrics", headers={"authorization": "Bearer scrape-token-123"})
        assert r.status_code == 200 and "text/plain" in r.headers["content-type"]
        assert anon.get("/api/admin/metrics").status_code == 401
        c.signup("u@example.com")
        assert c.get("/api/admin/metrics").status_code == 403
        c.signup("adm@example.com") if False else None
    monkeypatch.delenv("METRICS_TOKEN")
    app2 = make(env, monkeypatch, lambda r: ok_openai())
    with Client(app2) as anon2:
        assert anon2.c.get("/metrics", headers={"authorization": "Bearer "}).status_code == 404, "unset token never authenticates"


def test_admin_can_read_metrics(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: ok_openai())
    with Client(app) as a:
        a.signup("adm@example.com"); make_admin(app, "adm@example.com"); upgrade(app, "adm@example.com", "pro", credits=50)
        chat(a)
        d = a.get("/api/admin/metrics").json()
    assert any(x["name"] == "requests_total" for x in d["counters"])
