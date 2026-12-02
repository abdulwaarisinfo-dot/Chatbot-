"""Model additions, scheduled price changes and historical-pricing integrity. MOCKED providers; prices from config/catalog.json
(verified against vendor pages 2026-12-02, not against live billing)."""
import datetime as dt
import json
from pathlib import Path

from conftest import Client

from app import pricing
from app.config import Settings

CAT = json.loads((Path(__file__).parent.parent / "config" / "catalog.json").read_text())
M = {m["id"]: m for m in CAT["models"]}


def at(model, y, mo, d, h=12, tokens=1000):
    return pricing.resolve_rates(M[model], dt.datetime(y, mo, d, h), tokens)


def test_gpt_62_sol_added_and_61_retained():
    assert "openai:gpt-6.1-sol" in M and "openai:gpt-6.2-sol" in M
    n, o = M["openai:gpt-6.2-sol"], M["openai:gpt-6.1-sol"]
    assert (n["api_model"], n["context_window"], n["max_output"]) == ("gpt-6.2-sol", 1050000, 128000)
    assert n["api_model_env"] != o["api_model_env"], "6.2 must not share (and so silently override) 6.1's model-id env var"
    assert n["capabilities"]["reasoning"] and n["capabilities"]["streaming"] and n["capabilities"]["prompt_caching"]
    r = at("openai:gpt-6.2-sol", 2026, 12, 2)
    assert (r.input, r.cached_input, r.cache_write, r.output) == (2.0, 0.1, 2.5, 10.0)
    big = at("openai:gpt-6.2-sol", 2026, 12, 2, tokens=300000)  # over 272K: input/cache x2, output x1.5 for the whole request
    assert (big.tier, big.input, big.cached_input, big.cache_write, big.output) == ("long_context", 4.0, 0.2, 5.0, 15.0)
    assert o["pricing_versions"] != [] and at("openai:gpt-6.1-sol", 2026, 12, 2).output == 10.0


def test_every_cache_write_price_is_1_25x_input_where_published():
    for mid in ("openai:gpt-6-luna", "openai:gpt-6.1-sol", "openai:gpt-6.2-sol", "anthropic:sonnet-5-5", "anthropic:haiku-5-5"):
        for v in M[mid]["pricing_versions"]:
            assert v["cache_write"] == round(v["input"] * 1.25, 6), mid
            if v.get("long_context"):
                assert v["long_context"]["cache_write"] == round(v["long_context"]["input"] * 1.25, 6), mid


def test_scheduled_price_change_switches_at_the_boundary():
    before, after = at("gemini:3.8-flash", 2026, 12, 31, 23), at("gemini:3.8-flash", 2027, 1, 1, 0)
    assert (before.input, before.cached_input, before.output) == (0.75, 0.075, 3.75)
    assert (after.input, after.cached_input, after.output) == (1.5, 0.15, 7.5)
    assert before.version != after.version


def test_historical_dates_keep_historical_prices():
    old, new = at("anthropic:sonnet-5-5", 2026, 10, 6), at("anthropic:sonnet-5-5", 2026, 10, 7)
    assert (old.cached_input, new.cached_input) == (0.2, 0.1)
    assert at("anthropic:sonnet-5-5", 2026, 9, 1).cached_input == 0.2


def test_credits_schedule_follows_the_same_dates(env, monkeypatch):
    from app import db
    from app.providers import registry
    monkeypatch.setenv("CATALOG_PATH", str(Path(__file__).parent.parent / "config" / "catalog.json"))
    s = Settings()
    db.migrate(s.db_path)
    flash = M["gemini:3.8-flash"]
    assert flash["credits_schedule"][0]["from"] == "2027-01-01" and flash["credits"] == 7 and flash["credits_schedule"][0]["credits"] == 13

    class D(dt.date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 1)
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.setenv("GEMINI_MODEL_FLASH", "gemini-3.8-flash")
    monkeypatch.setattr(registry.datetime, "date", D)
    got = {m["id"]: m["credits"] for m in registry.model_catalog(s)}
    assert got.get("gemini:3.8-flash") == 13


def test_old_rows_keep_their_original_price_after_a_catalogue_change(env, monkeypatch, tmp_path):
    """A request priced under v1 must stay at v1 in provider_calls/usage_events when the catalogue later changes."""
    from test_costs_retries import make, ok_openai, rows
    src = Path(__file__).parent / "fixtures" / "catalog.json"
    cat = json.loads(src.read_text())
    p = tmp_path / "cat.json"
    p.write_text(json.dumps(cat))
    monkeypatch.setenv("CATALOG_PATH", str(p))
    app = make(env, monkeypatch, lambda r: ok_openai(prompt=1000, completion=100))
    with Client(app) as c:
        c.signup()
        assert c.post("/api/chat", {"model": "openai:gpt-main", "content": "hello"}).status_code == 200
    first = rows(app, "SELECT cost_micros, pricing_version FROM provider_calls")[0]
    assert first["cost_micros"] == 1000 * 1.0 + 100 * 2.0
    for m in cat["models"]:
        for v in m["pricing_versions"]:
            v["input"], v["output"] = v["input"] * 10, v["output"] * 10
    p.write_text(json.dumps(cat))
    app2 = make(env, monkeypatch, lambda r: ok_openai(prompt=1000, completion=100))
    with Client(app2) as c:
        assert c.login("a@example.com").status_code == 200
        assert c.post("/api/chat", {"model": "openai:gpt-main", "content": "again"}).status_code == 200
    new = rows(app2, "SELECT cost_micros FROM provider_calls ORDER BY id")[1]["cost_micros"]
    assert new == 10 * first["cost_micros"], "new requests use the new price"
    got = rows(app2, "SELECT cost_micros FROM provider_calls ORDER BY id")
    assert got[0]["cost_micros"] == first["cost_micros"], "the original row must never be re-priced"
