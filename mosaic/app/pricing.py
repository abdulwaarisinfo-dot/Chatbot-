"""Cost calculation from versioned catalogue prices. Pure functions, integer micro-dollars.

Token semantics (normalised by each adapter, see providers/*):
  input_tokens   = ALL input tokens, including cached ones
  cached_tokens  = the cached subset of input_tokens (billed at the cached rate)
  cache_write_tokens = the subset of input_tokens written to the vendor's prompt cache (billed at the cache-write rate:
                   Anthropic 1.25x input for the 5-minute TTL, OpenAI 1.25x input from GPT-5.6 on)
  output_tokens  = ALL billed output tokens, INCLUDING reasoning/thinking tokens (every supported vendor bills them as output)
  reasoning_tokens = informational subset of output_tokens
Because prices are USD per 1M tokens, tokens x price equals micro-dollars exactly."""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass


@dataclass
class Rates:
    version: str          # effective_from of the price version used ("legacy" when the vendor published no start date)
    input: float
    cached_input: float
    output: float
    cache_write: float = 0.0   # price of tokens written to the vendor prompt cache
    peak: bool = False
    tier: str = "standard"


def _eff(v: dict) -> str:
    return v.get("effective_from") or "0000-00-00"


def _in_peak(peak: dict, when: dt.datetime) -> bool:
    if when.weekday() not in peak.get("weekdays_utc", [0, 1, 2, 3, 4]):
        return False
    return any(a <= when.hour < b for a, b in peak.get("hours_utc", []))


def resolve_rates(entry: dict, when: dt.datetime, input_tokens: int = 0) -> Rates | None:
    """Price in force at `when` (UTC) for this model, honouring dated versions, peak windows and long-context tiers."""
    versions = entry.get("pricing_versions") or []
    day = when.date().isoformat()
    live = [v for v in versions if _eff(v) <= day]
    if not live:
        return None
    v = max(live, key=_eff)
    r = {"input": v["input"], "cached_input": v.get("cached_input"), "output": v["output"], "cache_write": v.get("cache_write")}
    peak = False
    tier = "standard"
    if v.get("peak") and _in_peak(v["peak"], when):
        r = {k: v["peak"].get(k, r[k]) for k in r}
        peak = True
    lc = v.get("long_context")
    if lc and input_tokens > lc["threshold_input_tokens"]:
        r = {k: lc.get(k, r[k]) for k in r}
        tier = "long_context"
    cached = r["cached_input"] if r["cached_input"] is not None else r["input"]  # unknown cached price => assume full price (conservative)
    # Unknown cache-write price => 1.25x input, the multiplier both Anthropic (5m TTL) and OpenAI (GPT-5.6+) publish. It only
    # matters when a vendor reports cache-write tokens, and over-estimating cost is the safe direction.
    cw = r["cache_write"] if r["cache_write"] is not None else float(r["input"]) * 1.25
    return Rates(v.get("effective_from") or "legacy", float(r["input"]), float(cached), float(r["output"]), float(cw), peak, tier)


def cost_micros(rates: Rates, input_tokens: int | None, cached_tokens: int | None, output_tokens: int | None,
                cache_write_tokens: int | None = None) -> int:
    """input = regular + cache-read + cache-write. Regular is what is left after both; never negative (OpenAI has been seen
    reporting overlapping read/write counts, so each is clamped to what remains rather than trusted)."""
    i, c, o = int(input_tokens or 0), int(cached_tokens or 0), int(output_tokens or 0)
    c = min(max(c, 0), i)
    w = min(max(int(cache_write_tokens or 0), 0), i - c)
    return round((i - c - w) * rates.input + c * rates.cached_input + w * rates.cache_write + o * rates.output)


def credits_for_cost(micros: int, economics: dict) -> int:
    """Credits to charge for a given real cost: cost x markup / credit value, rounded up, minimum 1."""
    usd = micros / 1_000_000
    return max(1, math.ceil(usd * economics["markup"] / economics["credit_value_usd"] - 1e-9))


def estimate_tokens(text_chars: int) -> int:
    """No tokenizer available server-side for every vendor. ~3 chars/token is deliberately pessimistic for English
    and roughly right for non-English text. Used ONLY for reservations and for estimating cancelled/partial calls."""
    return math.ceil(text_chars / 3)


def conservative_input_tokens(texts, margin: float = 1.2, per_text_overhead: int = 8) -> int:
    """Pessimistic INPUT token estimate used only to size a credit reservation. NOT an upper bound.
    ASCII text: 1 token per 2.5 chars (English is ~4, code/JSON/URLs ~2.5-3).
    Non-ASCII text: 1 token per 2 UTF-8 bytes (CJK ~1-1.5 tokens/char = 3 bytes, emoji up to 2+, accented Latin ~0.5).
    Each text gets a fixed overhead for role/format tokens, then the whole is multiplied by `margin`.
    Real tokenizers differ per vendor; a prompt of unusual characters or pathological code can still exceed this, which is why
    settlement caps the charge at the reservation and records the shortfall as uncovered cost (see engine.finalize)."""
    total = 0.0
    for t in texts:
        ascii_chars = len(t.encode("ascii", "ignore"))
        other_bytes = len(t.encode("utf-8")) - ascii_chars
        total += ascii_chars / 2.5 + other_bytes / 2 + per_text_overhead
    return math.ceil(total * max(1.0, margin))
