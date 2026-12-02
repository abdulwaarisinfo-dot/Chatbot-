import hashlib
import hmac
import json
import sys
from pathlib import Path

import httpx2 as httpx
import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import os

from app import db, mongo_sql
from app.config import Settings
from app.main import create_app

# Provider behaviour is faked at the HTTP transport layer ONLY in tests. Wire formats mirror the real APIs;
# nothing here proves a live provider works (see docs/LAUNCH_CHECKLIST.md).
# MOSAIC_TEST_DB=fakemongo runs the whole suite against app/mongo_sql.py on an in-memory MOCK of pymongo (tests/fakemongo.py).
FAKE_MONGO = os.environ.get("MOSAIC_TEST_DB") == "fakemongo"
if FAKE_MONGO:
    from tests import fakemongo
    mongo_sql.register_client_factory("fakemongo://", fakemongo.client_for)


def pytest_collection_modifyitems(config, items):
    if not FAKE_MONGO:
        return
    import inspect
    skip = pytest.mark.skip(reason="SQLite/PostgreSQL-specific (opens the database file directly)")
    for it in items:
        try:
            src = inspect.getsource(it.function)
        except (OSError, TypeError):
            continue
        mod = inspect.getsource(it.module)
        if "sqlite3." in src or "PRAGMA" in src or it.module.__name__.endswith("test_postgres_integration") or ("sqlite3.connect" in mod and "DATABASE_PATH" in src):
            it.add_marker(skip)


BEHAVIOUR = {"openai": "ok", "anthropic": "ok", "gemini": "500", "deepseek": "ok"}


def sse(*objs):
    return ("".join(f"data: {json.dumps(o)}\n\n" for o in objs)).encode()


def handler(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    prov = {"api.openai.com": "openai", "api.anthropic.com": "anthropic",
            "generativelanguage.googleapis.com": "gemini", "api.deepseek.com": "deepseek"}[host]
    mode = BEHAVIOUR[prov]
    if mode == "500":
        return httpx.Response(500, json={"error": "boom internal detail SECRET-XYZ"})
    if mode == "429":
        return httpx.Response(429, json={})
    if mode == "401":
        return httpx.Response(401, json={})
    if mode == "timeout":
        raise httpx.ReadTimeout("slow", request=request)
    if mode == "empty":
        return httpx.Response(200, content=b"data: [DONE]\n\n")
    body = json.loads(request.content)
    HEADERS = {"content-type": "text/event-stream"}
    if prov in ("openai", "deepseek"):
        last = body["messages"][-1]["content"]
        chunks = [{"choices": [{"delta": {"content": f"{prov} says: "}}]},
                  {"choices": [{"delta": {"content": "hello"}}]},
                  {"choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 5}}]
        raw = sse(*chunks) + b"data: [DONE]\n\n"
        request.extensions["seen"] = last
        return httpx.Response(200, content=raw, headers=HEADERS)
    if prov == "anthropic":
        raw = sse({"type": "message_start", "message": {"usage": {"input_tokens": 9}}},
                  {"type": "content_block_delta", "delta": {"text": "claude says: "}},
                  {"type": "content_block_delta", "delta": {"text": "hello"}},
                  {"type": "message_delta", "usage": {"output_tokens": 4}})
        return httpx.Response(200, content=raw, headers=HEADERS)
    return httpx.Response(200, content=sse({"candidates": [{"content": {"parts": [{"text": "gemini hi"}]}}],
                                            "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2}}), headers=HEADERS)


@pytest.fixture(autouse=True)
def reset_behaviour():
    BEHAVIOUR.update({"openai": "ok", "anthropic": "ok", "gemini": "500", "deepseek": "ok"})
    yield


@pytest.fixture
def env(monkeypatch, tmp_path):
    for p in ("OPENAI", "ANTHROPIC", "GEMINI", "DEEPSEEK"):
        monkeypatch.setenv(f"{p}_API_KEY", "test-key-not-real")
        monkeypatch.setenv(f"{p}_MODEL_MAIN", f"{p.lower()}-test-model")
    monkeypatch.setenv("REQUIRE_EMAIL_VERIFICATION", "false")  # most tests exercise other features; test_verification.py turns it on
    monkeypatch.setenv("BILLING_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setenv("DATABASE_PATH", f"fakemongo://{tmp_path.name}" if FAKE_MONGO else str(tmp_path / "t.db"))
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "up"))
    monkeypatch.setenv("PROVIDER_TIMEOUT_S", "5")
    monkeypatch.setenv("REAPER_INTERVAL_S", "0")          # background maintenance is exercised explicitly (tests/test_maintenance.py), never racing other tests
    monkeypatch.setenv("RECONCILE_INTERVAL_S", "0")        # reconciliation is exercised explicitly (tests/test_reconcile.py)
    monkeypatch.setenv("STORAGE_CLEANUP_INTERVAL_S", "0")  # exercised explicitly (tests/test_deletion.py)
    monkeypatch.setenv("MOSAIC_STRICT_LOOP", "1")        # a database write started on the event loop thread raises (see db.athread / db.atx)
    monkeypatch.setenv("ORPHAN_SWEEP_INTERVAL_S", "0")
    monkeypatch.setenv("CATALOG_PATH", str(Path(__file__).parent / "fixtures" / "catalog.json"))
    return tmp_path


@pytest.fixture
def app(env):
    s = Settings()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    a = create_app(s, http_client=client)
    return a


class Client:
    def __init__(self, app):
        self.c = TestClient(app, raise_server_exceptions=False)
        self.csrf = ""

    def __enter__(self):
        self.c.__enter__()
        return self

    def __exit__(self, *a):
        self.c.__exit__(*a)

    def signup(self, email="a@example.com", pw="correct-horse-battery"):
        r = self.c.post("/api/auth/signup", json={"email": email, "password": pw})
        if r.status_code == 201:
            self.csrf = r.json()["csrf"]
        return r

    def login(self, email, pw="correct-horse-battery"):
        r = self.c.post("/api/auth/login", json={"email": email, "password": pw})
        if r.status_code == 200:
            self.csrf = r.json()["csrf"]
        return r

    def post(self, path, json=None, **kw):
        return self.c.post(path, json=json, headers={"X-CSRF-Token": self.csrf}, **kw)

    def patch(self, path, json=None):
        return self.c.patch(path, json=json, headers={"X-CSRF-Token": self.csrf})

    def delete(self, path, json=None):
        return self.c.request("DELETE", path, json=json, headers={"X-CSRF-Token": self.csrf})

    def get(self, path, **kw):
        return self.c.get(path, **kw)


def parse_sse(text):
    events, cur = [], {}
    for line in text.splitlines():
        if line.startswith("event:"):
            cur["event"] = line[6:].strip()
        elif line.startswith("data:"):
            cur["data"] = json.loads(line[5:].strip())
        elif line == "" and cur:
            events.append(cur)
            cur = {}
    if cur:
        events.append(cur)
    return [e for e in events if "event" in e]


def upgrade(app, email, plan="pro", credits=None):
    s = app.state.settings
    with db.tx(s.db_path) as c:
        c.execute("UPDATE users SET plan=? WHERE email=?", (plan, email))
        if credits is not None:
            c.execute("UPDATE users SET credits=? WHERE email=?", (credits, email))


def make_admin(app, email):
    with db.tx(app.state.settings.db_path) as c:
        c.execute("UPDATE users SET role='admin' WHERE email=?", (email,))


def sign(body: dict, secret="whsec_test"):
    raw = json.dumps(body).encode()
    return raw, hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def balance(app, email):
    with db.read(app.state.settings.db_path) as c:
        return c.execute("SELECT credits FROM users WHERE email=?", (email,)).fetchone()[0]
