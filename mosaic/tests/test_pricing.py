"""Pure cost-arithmetic tests. Every expected number is computed by hand in the comment beside it."""
import datetime as dt
import json
from pathlib import Path

from app import pricing

CAT = {m["id"]: m for m in json.loads((Path(__file__).parent.parent / "config" / "catalog.json").read_text())["models"]}
ECON = json.loads((Path(__file__).parent.parent / "config" / "catalog.json").read_text())["economics"]
NOON = dt.datetime(2026, 11, 16, 12, 0)


def cost(mid, when, i, c, o):
    r = pricing.resolve_rates(CAT[mid], when, i)
    return pricing.cost_micros(r, i, c, o), r


def test_sol_simple_and_cached():
    # 10,000 in, 0 cached, 2,000 out: 10000*2.00 + 2000*10.00 = 20,000 + 20,000 = 40,000 micro-USD = $0.04
    assert cost("openai:gpt-6.1-sol", NOON, 10_000, 0, 2_000)[0] == 40_000
    # same but 8,000 of the input cached at $0.10: 2000*2.00 + 8000*0.10 + 2000*10.00 = 4,000 + 800 + 20,000 = 24,800
    assert cost("openai:gpt-6.1-sol", NOON, 10_000, 8_000, 2_000)[0] == 24_800


def test_long_context_tier_switches_above_threshold():
    # 300,000 in (> 272,000) 1,000 out at 4.00/15.00: 300000*4 + 1000*15 = 1,200,000 + 15,000 = 1,215,000
    m, r = cost("openai:gpt-6.1-sol", NOON, 300_000, 0, 1_000)
    assert r.tier == "long_context" and m == 1_215_000


def test_reasoning_tokens_are_inside_output_not_added_twice():
    # Gemini 3.8 Flash intro price 0.75/3.75: 5,000 in, output 3,000 (of which 2,200 reasoning, already included): 5000*0.75 + 3000*3.75 = 3,750 + 11,250 = 15,000
    assert cost("gemini:3.8-flash", NOON, 5_000, 0, 3_000)[0] == 15_000


def test_dated_price_version_applies_by_request_time():
    before, r1 = cost("gemini:3.8-flash", dt.datetime(2026, 12, 31, 23, 0), 1_000_000, 0, 0)
    after, r2 = cost("gemini:3.8-flash", dt.datetime(2027, 1, 1, 0, 0), 1_000_000, 0, 0)
    assert (before, after) == (750_000, 1_500_000) and r2.version == "2027-01-01"


def test_deepseek_peak_vs_offpeak_and_weekend():
    mon_peak, r = cost("deepseek:flash", dt.datetime(2026, 11, 16, 7, 0), 1_000_000, 0, 1_000_000)   # Monday 07:00 UTC
    mon_off, _ = cost("deepseek:flash", dt.datetime(2026, 11, 16, 12, 0), 1_000_000, 0, 1_000_000)
    sun, _ = cost("deepseek:flash", dt.datetime(2026, 11, 15, 7, 0), 1_000_000, 0, 1_000_000)
    assert r.peak and mon_peak == 300_000 + 1_200_000 and mon_off == 150_000 + 600_000 and sun == mon_off


def test_unknown_cached_price_falls_back_to_full_input_price():
    # Synthetic entry (NOT live catalogue data): a vendor that publishes no cached price. 1,000 cached tokens at $0.30 input = 300 micro-USD,
    # never free. This is the behaviour the catalogue relies on whenever a cached price is unknown.
    entry = {"pricing_versions": [{"effective_from": None, "input": 0.30, "cached_input": None, "output": 2.50}]}
    r = pricing.resolve_rates(entry, NOON, 1_000)
    assert pricing.cost_micros(r, 1_000, 1_000, 0) == 300


def test_gemini_cached_prices_verified_2026_12_02():
    # Flash-Lite cached $0.03/M: 1,000,000 cached tokens = 1,000,000 * 0.03 = 30,000 micro-USD (previously assumed 300,000)
    assert cost("gemini:3.5-flash-lite", NOON, 1_000_000, 1_000_000, 0)[0] == 30_000
    # 3.8 Flash intro cached $0.075/M = 75,000; from 2027-01-01 $0.15/M = 150,000
    assert cost("gemini:3.8-flash", dt.datetime(2026, 12, 15, 12, 0), 1_000_000, 1_000_000, 0)[0] == 75_000
    assert cost("gemini:3.8-flash", dt.datetime(2027, 1, 2, 12, 0), 1_000_000, 1_000_000, 0)[0] == 150_000


def test_credits_for_cost_rounds_up_with_minimum_one():
    assert pricing.credits_for_cost(0, ECON) == 1
    # $0.04 * 1.5 / 0.002 = 30 credits exactly
    assert pricing.credits_for_cost(40_000, ECON) == 30
    # $0.0401 -> 30.075 -> 31
    assert pricing.credits_for_cost(40_100, ECON) == 31


def test_no_price_before_first_version():
    e = {"pricing_versions": [{"effective_from": "2030-01-01", "input": 1, "output": 1}]}
    assert pricing.resolve_rates(e, NOON) is None
