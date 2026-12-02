"""The credit prices shown to users come from the backend catalogue, not from numbers typed into the front end."""
import json
import math
import pathlib
import re

from conftest import Client
from test_costs_retries import make, ok_openai

FIX = pathlib.Path(__file__).parent / "fixtures" / "catalog.json"


def test_models_endpoint_carries_minimum_typical_and_notice_from_the_catalogue(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: ok_openai())
    cat = json.loads(FIX.read_text())
    with Client(app) as c:
        c.signup()
        d = c.get("/api/models").json()
    assert d["document_extra_credits"] == cat["document_question_extra_credits"]
    flat = {m["id"]: m["credits"] for m in cat["models"]}
    assert d["models"]
    for m in d["models"]:
        assert m["min_credits"] == math.ceil(flat[m["id"]] * float(cat["economics"].get("chat_floor_fraction", 1.0)) - 1e-9)
        assert m["typical_credits"] is None or m["typical_credits"] >= m["min_credits"]
    text = " ".join(d["pricing_notice"])
    assert "refunded" in text and "actually used" in text and "blocked before anything is sent" in text and "refunded in full" in text
    assert f"adds {cat['document_question_extra_credits']} credits" in text


def test_floor_fraction_change_in_catalogue_changes_what_the_ui_receives(env, monkeypatch, tmp_path):
    cat = json.loads(FIX.read_text())
    cat["economics"]["chat_floor_fraction"] = 0.5
    p = tmp_path / "cat.json"
    p.write_text(json.dumps(cat))
    monkeypatch.setenv("CATALOG_PATH", str(p))
    app = make(env, monkeypatch, lambda r: ok_openai())
    with Client(app) as c:
        c.signup()
        d = c.get("/api/models").json()
    flat = {m["id"]: m["credits"] for m in cat["models"]}
    assert all(m["min_credits"] == max(1, math.ceil(flat[m["id"]] * 0.5 - 1e-9)) for m in d["models"])


def test_frontend_has_no_hardcoded_credit_prices():
    js = (pathlib.Path(__file__).parent.parent / "static" / "app.js").read_text()
    assert "state.docExtra" in js and "pricing_notice" in js and "min_credits" in js
    # the old flat constant for attached documents must be gone
    assert not re.search(r"state\.attach\.length \? 1 : 0", js)


def test_models_endpoint_marks_models_above_the_users_plan_as_unavailable(env):
    """Regression (acceptance run 2026-12-03): free users were offered Pro-only models and only learned after pressing Send."""
    import httpx2 as httpx
    from conftest import Client, handler

    from app.config import Settings
    from app.main import create_app
    with Client(create_app(Settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))) as c:
        c.signup("lock@example.com")
        ms = c.c.get("/api/models").json()["models"]
        assert ms and all(isinstance(m["available"], bool) and m["min_plan"] in ("free", "pro", "ultimate") for m in ms)
        assert all(m["available"] == (m["min_plan"] == "free") for m in ms), [(m["id"], m["min_plan"], m["available"]) for m in ms]
