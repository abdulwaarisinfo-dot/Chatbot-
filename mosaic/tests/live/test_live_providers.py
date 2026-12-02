"""LIVE provider tests. Real HTTPS to real vendors, NO mock transport, NO fake responses.
They cost real (tiny) money and are skipped unless explicitly enabled:

    LIVE_TESTS=1 OPENAI_API_KEY=... ANTHROPIC_API_KEY=... GEMINI_API_KEY=... DEEPSEEK_API_KEY=... \
        python -m pytest tests/live -q -s

A provider with no key is skipped individually; nothing is ever passed off as a pass.
Each streaming test prints real token usage so config/catalog.json price assumptions can be checked."""
import asyncio
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import db
from app.config import Settings
from app.main import create_app
from app.providers import registry
from app.providers.base import Delta, ProviderError, Usage

LIVE = os.environ.get("LIVE_TESTS") == "1"
pytestmark = pytest.mark.skipif(not LIVE, reason="set LIVE_TESTS=1 to run live provider tests (spends real money)")


def live_models():
    s = Settings()
    out = []
    for m in json_catalog(s):
        if s.provider_key(m["provider"]):
            out.append(m["id"])
    return out


def json_catalog(s):
    import json
    return json.loads(Path(s.catalog_path).read_text())["models"] if hasattr(s, "catalog_path") else s.catalog()["models"]


def model_name(s, m):
    return (s.api_model(m["api_model_env"]) if m.get("api_model_env") else "") or m["api_model"]


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "live.db"))
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "up"))
    s = Settings()
    db.migrate(s.db_path)
    return s


@pytest.mark.parametrize("model_id", live_models() if LIVE else [])
def test_real_stream_returns_text_and_usage(settings, model_id):
    m = next(x for x in settings.catalog()["models"] if x["id"] == model_id)

    async def run():
        client = registry.make_client(60)
        try:
            p = registry.build_provider(settings, m["provider"], client)
            text, usage = "", None
            async for ev in p.stream(model_name(settings, m), "Be brief.", [{"role": "user", "content": "Reply with exactly one word: pong"}], settings.max_output_tokens):
                if isinstance(ev, Delta):
                    text += ev.text
                elif isinstance(ev, Usage):
                    usage = ev
            return text, usage
        finally:
            await client.aclose()

    text, usage = asyncio.run(run())
    print(f"\n[LIVE] {model_id}: text={text!r} usage={usage}")
    assert text.strip(), "provider returned no visible text (thinking may have consumed the output cap)"
    assert usage and usage.input_tokens and usage.output_tokens


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini", "deepseek"])
def test_real_bad_key_maps_to_unavailable(settings, provider):
    m = next(x for x in settings.catalog()["models"] if x["provider"] == provider)

    async def run():
        client = registry.make_client(30)
        try:
            p = registry.CLASSES[provider]("sk-invalid-key-for-live-test", client, 30)
            async for _ in p.stream(model_name(settings, m), "", [{"role": "user", "content": "hi"}], 16):
                pass
        finally:
            await client.aclose()

    with pytest.raises(ProviderError) as e:
        asyncio.run(run())
    assert e.value.code in ("unavailable", "refused")   # real 401/400/403 from the vendor
    print(f"\n[LIVE] {provider} bad key -> {e.value.code}: {e.value.detail[:200]}")


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini", "deepseek"])
def test_real_network_timeout(settings, provider):
    m = next(x for x in settings.catalog()["models"] if x["provider"] == provider)

    async def run():
        client = registry.make_client(0.001)  # absurdly short real timeout
        try:
            p = registry.CLASSES[provider]("sk-x", client, 0.001)
            async for _ in p.stream(model_name(settings, m), "", [{"role": "user", "content": "hi"}], 16):
                pass
        finally:
            await client.aclose()

    with pytest.raises(ProviderError) as e:
        asyncio.run(run())
    assert e.value.code in ("timeout", "unavailable")


@pytest.mark.skipif(not live_models() if LIVE else True, reason="needs at least one provider key")
def test_real_end_to_end_chat_settles_credits(settings, monkeypatch):
    """Full app, real provider: sign up, chat, assert the stream completes and credits are charged exactly once."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from conftest import Client, parse_sse
    monkeypatch.setenv("REQUIRE_EMAIL_VERIFICATION", "false")
    s = Settings()
    ids = live_models()
    free = [m for m in s.catalog()["models"] if m["id"] in ids and m["min_plan"] == "free"]
    if not free:
        pytest.skip("no free-tier model has a key")
    mid, cost = free[0]["id"], free[0]["credits"]
    with Client(create_app(s)) as c:   # no http_client override -> the app builds its REAL client
        assert c.signup("live@example.com").status_code == 201
        before = c.get("/api/me").json()["user"]["credits"]
        r = c.post("/api/chat", {"model": mid, "content": "Say hello in three words."})
        assert r.status_code == 200, r.text
        ev = parse_sse(r.text)
        text = "".join(e["data"]["text"] for e in ev if e["event"] == "delta")
        after = c.get("/api/me").json()["user"]["credits"]
        print(f"\n[LIVE] e2e {mid}: {text!r} credits {before} -> {after}; events={[e['event'] for e in ev]}")
        assert ev[-1]["event"] == "done" and text.strip()
        assert before - after == cost


@pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="ANTHROPIC_API_KEY not set (a skip is not a pass)")
def test_live_anthropic_prompt_cache_write_then_read(settings):
    """The ONLY test that can turn Anthropic prompt caching from IMPLEMENTED/TESTED into VERIFIED LIVE. Sends the same ~8,000-token
    prompt twice with cache_control and requires the real usage fields to show a cache write on the first call and a cache read on
    the second. Cost: a few thousand Haiku tokens. Prints the raw usage so catalogue cache prices can be compared with the bill."""
    from app.providers.anthropic import Anthropic
    m = next(x for x in settings.catalog()["models"] if x["id"] == "anthropic:haiku-5-5")
    prompt = ("The quick brown fox jumps over the lazy dog while reciting the periodic table in alphabetical order. " * 400
              + f"\nNonce {os.urandom(8).hex()} (makes this prefix unique to this run).")

    async def once(client):
        p = Anthropic(settings.provider_key("anthropic"), client, 60, {"prompt_cache": True, "cache_min_chars": 1000})
        got = [e async for e in p.stream(model_name(settings, m), "You are terse.", [{"role": "user", "content": prompt + "\nReply with one word."}], 20)]
        return [e for e in got if isinstance(e, Usage)][0]

    async def run():
        client = registry.make_client(60)
        try:
            first = await once(client)
            second = await once(client)
        finally:
            await client.aclose()
        return first, second

    first, second = asyncio.run(run())
    print("LIVE anthropic cache usage:", first, second)
    assert (first.cache_write_tokens or 0) > 0, "first call should WRITE the cache (if 0, the prompt may be below the model's minimum cacheable length)"
    assert (second.cached_tokens or 0) > 0, "second call within 5 minutes should READ the cache"
