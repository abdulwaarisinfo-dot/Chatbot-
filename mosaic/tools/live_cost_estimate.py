"""WORST-CASE cost of tests/live/ BEFORE any paid call, from the catalogue's own prices and the same pricing code the app bills with.
  python3 tools/live_cost_estimate.py                       # human table (all models, i.e. assuming a key for every provider)
  python3 tools/live_cost_estimate.py --providers openai,anthropic --max-output 600 --json
The live suite refuses to start unless LIVE_APPROVED_USD >= this number (tests/live/conftest.py): approving a number is the only way money gets spent.
Worst case assumes every request uses its full input allowance and the whole output cap (thinking shares that cap). Real cost is normally far lower."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import pricing

CAT = json.loads((ROOT / "config" / "catalog.json").read_text())
PING_INPUT_TOKENS = 200          # "Be brief." + "Reply with exactly one word: pong" is ~25 tokens; 200 is a deliberately generous ceiling
E2E_INPUT_TOKENS = 400           # app system prompt + "Say hello in three words."
CACHE_PROMPT_TOKENS = 9000       # tests/live: ~8,400 tokens of repeated text, rounded up


def usd(entry: dict, inp: int, out: int, cached: int = 0, when: dt.datetime | None = None) -> float:
    r = pricing.resolve_rates(entry, when or dt.datetime.now(dt.UTC), inp)
    if r is None:
        raise SystemExit(f"no price for {entry['id']}: refusing to estimate (a missing price must never be treated as free)")
    return pricing.cost_micros(r, inp, cached, out) / 1e6


def estimate(providers: set[str], max_output: int) -> dict:
    rows, total = [], 0.0
    models = [m for m in CAT["models"] if m["provider"] in providers]
    for m in models:
        c = usd(m, PING_INPUT_TOKENS, max_output)
        rows.append({"test": "stream ping", "model": m["id"], "requests": 1, "worst_case_usd": c}); total += c
    free = [m for m in models if m["min_plan"] == "free"]
    if free:
        c = usd(free[0], E2E_INPUT_TOKENS, max_output)
        rows.append({"test": "end-to-end chat via the app", "model": free[0]["id"], "requests": 1, "worst_case_usd": c}); total += c
    if "anthropic" in providers:
        h = next(m for m in CAT["models"] if m["id"] == "anthropic:haiku-5-5")
        r = pricing.resolve_rates(h, dt.datetime.now(dt.UTC), CACHE_PROMPT_TOKENS)
        assert r is not None
        write = CACHE_PROMPT_TOKENS * (r.cache_write or r.input) / 1e6 + 20 * r.output / 1e6
        read = CACHE_PROMPT_TOKENS * (r.cached_input if r.cached_input is not None else r.input) / 1e6 + 20 * r.output / 1e6
        rows.append({"test": "anthropic prompt cache write then read", "model": h["id"], "requests": 2, "worst_case_usd": write + read}); total += write + read
    # bad-key and timeout tests are rejected/aborted before any model runs: $0
    return {"providers": sorted(providers), "max_output_tokens": max_output, "rows": rows, "worst_case_total_usd": round(total, 6),
            "note": "bad-key and timeout tests are refused by the vendor / aborted client-side and bill nothing"}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--providers", default="openai,anthropic,gemini,deepseek")
    ap.add_argument("--max-output", type=int, default=1500, help="MAX_OUTPUT_TOKENS the live suite runs with (default 1500 = the app default; reasoning models spend part of it on thinking, so a much lower cap can make a ping return no visible text)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    e = estimate(set(a.providers.split(",")), a.max_output)
    if a.json:
        print(json.dumps(e, indent=2))
    else:
        print(f"Worst-case cost of the live suite (providers: {', '.join(e['providers'])}; MAX_OUTPUT_TOKENS={e['max_output_tokens']})\n")
        for r in e["rows"]:
            print(f"  {r['worst_case_usd']:>10.5f} USD  {r['test']:<42} {r['model']}")
        print(f"\n  {e['worst_case_total_usd']:>10.5f} USD  TOTAL (ceiling, not expected spend)\n  {e['note']}")


def check_approval(env: dict, providers: set[str], max_output: int) -> tuple[bool, str]:
    """The gate used by tests/live/conftest.py. Money is spent only if a person set LIVE_APPROVED_USD to at least the worst-case figure."""
    est = estimate(providers, max_output)["worst_case_total_usd"]
    raw = env.get("LIVE_APPROVED_USD", "")
    try:
        approved = float(raw)
    except ValueError:
        return False, f"LIVE_APPROVED_USD is not set. Worst-case cost of this run: {est:.4f} USD. Run tools/live_cost_estimate.py, then set LIVE_APPROVED_USD to an amount you approve (>= {est:.4f})."
    if approved < est:
        return False, f"LIVE_APPROVED_USD={approved} is below the worst-case cost {est:.4f} USD for this run: refusing to start."
    return True, f"approved {approved} USD >= worst case {est:.4f} USD"
