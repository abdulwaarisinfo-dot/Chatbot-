"""Margin simulation from the REAL catalogue prices and the SAME formulas the app uses (app/pricing.py).

  python3 tools/margin_sim.py                    # today's prices
  python3 tools/margin_sim.py --date 2027-01-05  # after Gemini 3.8 Flash leaves its introductory price
  python3 tools/margin_sim.py --md > docs/MARGIN_SIMULATION.md

EVERY usage number below is an ASSUMPTION, not a measurement; edit SCENARIOS/PROFILES/args. Prices are vendor list
prices. Replace assumptions with the admin finance report's averages after the closed beta."""
import argparse
import datetime as dt
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import pricing

CAT = json.loads((ROOT / "config" / "catalog.json").read_text())
MODELS = {m["id"]: m for m in CAT["models"]}
ECON = CAT["economics"]
CHEAP = ["openai:gpt-6-luna", "anthropic:haiku-5-5", "deepseek:flash"]
MID = ["gemini:3.5-flash-lite", "gemini:3.8-flash"]
PREMIUM = ["openai:gpt-6.1-sol", "openai:gpt-6.2-sol", "anthropic:sonnet-5-5"]


def credits_now(mid: str, when: dt.datetime) -> int:
    m = MODELS[mid]
    cr = m["credits"]
    for step in sorted(m.get("credits_schedule", []), key=lambda x: x["from"]):
        if when.date().isoformat() >= step["from"]:
            cr = step["credits"]
    return cr


METERED = True       # chat/compare credits = max(flat, real cost x markup / credit value), as app/main.py metered_terms() + engine.generate() do. --flat reproduces the OLD flat pricing.


def chat_credits(mid, when, usd, extra=0):
    flat = credits_now(mid, when) + extra
    if not METERED:
        return flat
    return max(flat, pricing.credits_for_cost(round(usd * 1e6), ECON))


CACHED_SHARE = 0.0   # share of INPUT tokens billed at the cached rate; set from --cached-share. 0 = conservative (no caching benefit)
AUTO_CACHE = {"openai", "gemini", "deepseek"}   # automatic prefix caching. Anthropic caching needs cache_control, which app/providers/anthropic.py does NOT send.


def call_cost(mid, when, inp, visible, think, cap):
    out = min(round(visible * (1 + think)), cap)      # thinking is billed as output and shares the output cap
    r = pricing.resolve_rates(MODELS[mid], when, inp)
    cached = round(inp * CACHED_SHARE) if MODELS[mid]["provider"] in AUTO_CACHE else 0
    return pricing.cost_micros(r, inp, cached, out) / 1e6


def synth(mid, when, answers, per_answer_tokens, question_tokens, cap):
    inp = question_tokens + answers * per_answer_tokens + 150
    usd = call_cost(mid, when, inp, 900, 1.0, cap)
    r = pricing.resolve_rates(MODELS[mid], when, inp)
    cr = pricing.credits_for_cost(round(usd * 1e6), ECON)
    return usd, cr


def scenarios(when, cap):
    S = {}

    def single(name, mids, inp, vis, think):
        per = [call_cost(m, when, inp, vis, think, cap) for m in mids]
        S[name] = (sum(per), sum(chat_credits(m, when, u) for m, u in zip(mids, per)))

    for m in CHEAP + MID + PREMIUM:
        single(f"normal chat: {MODELS[m]['label']}", [m], 3500, 700, 2.0)
    single("short chat: GPT-6 Luna", ["openai:gpt-6-luna"], 800, 300, 0.5)
    single("long chat: Claude Haiku 5.5", ["anthropic:haiku-5-5"], 12000, 1200, 2.0)
    single("long chat: GPT-6.1 Sol (premium)", ["openai:gpt-6.1-sol"], 12000, 1200, 2.0)
    single("long chat: GPT-6.2 Sol (premium)", ["openai:gpt-6.2-sol"], 12000, 1200, 2.0)
    single("long chat: Claude Sonnet 5.5 (premium)", ["anthropic:sonnet-5-5"], 12000, 1200, 2.0)
    DOC_EXTRA = CAT.get("document_question_extra_credits", 2)       # app charges this on top of the model credits for document questions
    DOC_TOKENS = 4 * 1200 // 3                                      # top 4 BM25 chunks x 1,200 chars, ~3 chars/token (app/pricing.estimate_tokens)
    for m in ("openai:gpt-6-luna", "anthropic:haiku-5-5", "openai:gpt-6.1-sol"):
        usd = call_cost(m, when, 3500 + DOC_TOKENS, 700, 2.0, cap)
        S[f"document chat: {MODELS[m]['label']} (+{DOC_TOKENS} excerpt tokens, +{DOC_EXTRA} cr)"] = (usd, chat_credits(m, when, usd, DOC_EXTRA))
    for m in ("openai:gpt-6.1-sol", "gemini:3.8-flash", "anthropic:sonnet-5-5"):
        u6 = call_cost(m, when, 3500, 700, 6.0, cap)
        S[f"reasoning-heavy chat (thinking x6): {MODELS[m]['label']}"] = (u6, chat_credits(m, when, u6))
    cheap3 = ["openai:gpt-6-luna", "anthropic:haiku-5-5", "deepseek:flash"]
    mixed3 = ["openai:gpt-6.1-sol", "anthropic:haiku-5-5", "gemini:3.5-flash-lite"]
    prem3 = ["openai:gpt-6.1-sol", "anthropic:sonnet-5-5", "gemini:3.8-flash"]
    single("compare x3 cheap", cheap3, 3500, 700, 2.0)
    single("compare x3 mixed (1 premium)", mixed3, 3500, 700, 2.0)
    single("compare x3 premium-heavy", prem3, 3500, 700, 2.0)
    for label, comp, smodel in (("compare x3 mixed + synthesis (cheap model)", mixed3, "anthropic:haiku-5-5"),
                                ("compare x3 premium-heavy + synthesis (Sol)", prem3, "openai:gpt-6.1-sol")):
        per = [call_cost(m, when, 3500, 700, 2.0, cap) for m in comp]
        usd = sum(per)
        cr = sum(chat_credits(m, when, u) for m, u in zip(comp, per))
        su, sc = synth(smodel, when, 3, 700, 800, cap)
        S[label] = (usd + su, cr + sc)
    return S


# Share of a user's CREDITS spent per activity (assumed), and how much of the allowance a user spends (assumed).
PROFILES = {
    "light chat user (cheap models)": {"normal chat: GPT-6 Luna": .4, "normal chat: Claude Haiku 5.5": .3, "normal chat: DeepSeek Flash": .2, "short chat: GPT-6 Luna": .1},
    "typical Pro user": {"normal chat: Claude Haiku 5.5": .25, "normal chat: DeepSeek Flash": .15, "normal chat: Gemini 3.8 Flash": .2,
                         "normal chat: GPT-6.1 Sol": .15, "compare x3 mixed (1 premium)": .15, "compare x3 mixed + synthesis (cheap model)": .10},
    "premium-seeking power user": {"normal chat: GPT-6.1 Sol": .3, "normal chat: Claude Sonnet 5.5": .25, "compare x3 premium-heavy + synthesis (Sol)": .3, "long chat: GPT-6.1 Sol (premium)": .15},
}


def build(args, sections=None):
    global CACHED_SHARE
    CACHED_SHARE = args.cached_share
    if args.waste is None:
        args.waste = args.retry_rate + args.fail_rate
    when = dt.datetime.fromisoformat(f"{args.date}T{args.hour:02d}:00:00")
    S = scenarios(when, args.max_output)
    fee = args.fee_pct / 100
    plans = {"Free ($0, 30 cr)": (0.0, 30), "Pro $9, 600 cr": (9.0, 600), "Pro $9, 1000 cr": (9.0, 1000), "Ultimate $19, 1500 cr": (19.0, 1500)}
    net = {k: (p * (1 - fee) - args.fee_fixed) * (1 - args.payout_pct / 100) if p else 0.0 for k, (p, _) in plans.items()}
    out = []
    w = out.append
    w(f"# Margin simulation (prices in force on {args.date})\n")
    w(f"Generated by `tools/margin_sim.py`. **Usage figures are assumptions, not measurements.** Prices: vendor list prices from config/catalog.json (verified {MODELS['openai:gpt-6.1-sol']['verified_on']}).")
    w(f"Assumptions: max output cap {args.max_output} tokens (thinking shares it); payment fee {args.fee_pct}% + ${args.fee_fixed} + {args.payout_pct}% payout (third-party-reported, CONFIRM with the vendor); "
      f"waste factor x{1 + args.waste:.2f} (billed-but-refunded empties, partials, retries); credit value ${ECON['credit_value_usd']} COGS, markup x{ECON['markup']}.\n")
    w("## 1. Cost and credits per request type\n")
    w("`API cost` is what the vendor bills us. `Credits` is what the user is charged (chat/compare: the larger of the model's flat price and real cost x markup / credit value; synthesis: metered). `Cost/credit` above $%.4f means that request type loses money at that credit's face value.\n" % ECON["credit_value_usd"])
    w("| Request type | API cost (USD) | Credits charged | API cost per credit |")
    w("|---|---|---|---|")
    for k, (usd, cr) in S.items():
        flag = " ⚠" if usd / cr > ECON["credit_value_usd"] else ""
        w(f"| {k} | {usd:.4f} | {cr} | {usd / cr:.5f}{flag} |")
    w("\n## 2. Margin if a user spends their WHOLE allowance on a single request type\n")
    w("Gross margin after payment fees, before fixed infrastructure/support. Negative or low values are the cases to restrict.\n")
    heads = [k for k in plans if plans[k][0] > 0]
    w("| Request type | " + " | ".join(heads) + " |")
    w("|---|" + "---|" * len(heads))
    for k, (usd, cr) in S.items():
        cells = []
        for pk in heads:
            allow = plans[pk][1]
            cogs = usd / cr * allow * (1 + args.waste)
            cells.append(f"{(net[pk] - cogs) / net[pk] * 100:.0f}%")
        w(f"| {k} | " + " | ".join(cells) + " |")
    if sections == {2}:
        return "\n".join(out)
    w("\n## 3. Usage profiles x utilisation (share of monthly allowance actually spent)\n")
    w("| Profile | Plan | 40% used | 70% used | 100% used |")
    w("|---|---|---|---|---|")
    for pn, mix in PROFILES.items():
        ratio = sum(share * S[k][0] / S[k][1] for k, share in mix.items()) / sum(mix.values())   # API $ per credit for this mix
        for pk in heads:
            allow = plans[pk][1]
            cells = []
            for util in (.4, .7, 1.0):
                cogs = ratio * allow * util * (1 + args.waste)
                cells.append(f"{(net[pk] - cogs) / net[pk] * 100:.0f}%")
            w(f"| {pn} | {pk} | " + " | ".join(cells) + " |")
    ratio_free = sum(PROFILES["light chat user (cheap models)"][k] * S[k][0] / S[k][1] for k in PROFILES["light chat user (cheap models)"])
    w(f"\nFree tier: 30 credits fully spent on cheap models costs about ${ratio_free * 30 * (1 + args.waste):.3f} per verified user per month.\n")
    w("## 4. Net revenue per plan\n")
    for pk in heads:
        w(f"- {pk}: ${plans[pk][0]:.2f} list -> ${net[pk]:.2f} net after payment fees")
    w("\n## 5. Reading this honestly\n")
    w("- A single-scenario margin is a stress test, not a forecast. Section 3 is closer to expected value but rests on assumed mixes and utilisation.")
    w("- Not included: fixed infrastructure (VPS, email, domain, monitoring), support time, chargebacks/refunds, taxes on income, FX, failed-payment dunning.")
    w(f"- Output cap {args.max_output}: reasoning-heavy models can spend the cap on thinking and return little or no visible text; raising the cap raises premium cost proportionally (rerun with --max-output).")
    w("- Requests simulated at 07:00 UTC on a weekday = DeepSeek peak rate (conservative); Chinese holidays ignored. Gemini 3.8 Flash intro price ends 2026-12-31 (rerun with --date 2027-01-05).")
    return "\n".join(out)


def sensitivity(args):
    """Sections 6-7 of the document: cached-input share and retry/failure exposure. Same assumptions as build()."""
    global CACHED_SHARE
    when = dt.datetime.fromisoformat(f"{args.date}T{args.hour:02d}:00:00")
    out = []
    w = out.append
    w("\n## 6. Cached-input sensitivity (API cost per request, USD)\n")
    w("Share of INPUT tokens billed at the cached rate. OpenAI, Gemini and DeepSeek cache repeated prefixes automatically; **Anthropic caching is opt-in "
      "(`cache_control`); the adapter now sends it for large, stable prompts (section 9) but NO live response has confirmed the usage fields, so Claude is kept at 0% here.** "
      "Everything above assumes 0% (no benefit).\n")
    keys = ["long chat: GPT-6.1 Sol (premium)", "long chat: Claude Sonnet 5.5 (premium)", "normal chat: GPT-6.1 Sol", "normal chat: DeepSeek Flash", "normal chat: Gemini 3.8 Flash"]
    w("| Request type | 0% cached | 50% cached | 80% cached |")
    w("|---|---|---|---|")
    saved = CACHED_SHARE
    table = {}
    for share in (0.0, 0.5, 0.8):
        CACHED_SHARE = share
        table[share] = scenarios(when, args.max_output)
    CACHED_SHARE = saved
    for k in keys:
        w(f"| {k} | " + " | ".join(f"{table[sh][k][0]:.4f}" for sh in (0.0, 0.5, 0.8)) + " |")
    w("\nCredits charged are max(flat price, real cost): cached input lowers real cost, but never below the flat floor, so the saving is margin, not a price cut.\n")
    w("## 7. Retry / failed-request exposure (typical Pro user, whole allowance used)\n")
    w("`waste` = extra provider spend as a share of delivered spend: retried or timed-out attempts that are billed to us plus refunded-but-billed requests. "
      f"Default {args.retry_rate + args.fail_rate:.0%} (retry {args.retry_rate:.0%} + failed {args.fail_rate:.0%}) is an assumption; 25-50% models a prolonged provider incident.\n")
    S = scenarios(when, args.max_output)
    mix = PROFILES["typical Pro user"]
    ratio = sum(sh * S[k][0] / S[k][1] for k, sh in mix.items()) / sum(mix.values())
    fee = args.fee_pct / 100
    w("| Plan | waste 0% | 3% | 10% | 25% | 50% |")
    w("|---|---|---|---|---|---|")
    for name, price, allow in (("Pro $9, 600 cr", 9.0, 600), ("Pro $9, 1000 cr", 9.0, 1000), ("Ultimate $19, 1500 cr", 19.0, 1500)):
        net = (price * (1 - fee) - args.fee_fixed) * (1 - args.payout_pct / 100)
        w(f"| {name} | " + " | ".join(f"{(net - ratio * allow * (1 + wa)) / net * 100:.0f}%" for wa in (0, .03, .10, .25, .50)) + " |")
    global METERED
    w("\n## 8. Flat vs usage-based chat credits (this is what the metering change fixes)\n")
    w("Same requests, same API cost. `flat` = old pricing (model price only); `metered` = max(flat, real cost x markup / credit value). Margin column = Pro $9/600 cr, whole allowance on this request type, same waste factor as section 2.\n")
    net_pro = (9.0 * (1 - args.fee_pct / 100) - args.fee_fixed) * (1 - args.payout_pct / 100)
    METERED = False
    flat = scenarios(when, args.max_output)
    METERED = True
    met = scenarios(when, args.max_output)
    w("| Request type | API cost | flat cr | metered cr | API $/credit flat -> metered | Pro 600 margin flat -> metered |")
    w("|---|---|---|---|---|---|")
    for k in flat:
        (u, cf), (_, cm) = flat[k], met[k]
        if cf == cm and not (u / cf > ECON["credit_value_usd"]):
            continue
        mf = (net_pro - u / cf * 600 * (1 + args.waste)) / net_pro * 100
        mm = (net_pro - u / cm * 600 * (1 + args.waste)) / net_pro * 100
        w(f"| {k} | {u:.4f} | {cf} | {cm} | {u / cf:.5f} -> {u / cm:.5f} | {mf:.0f}% -> {mm:.0f}% |")
    w("\nRows are shown only where metering changes the price or where the old price put API cost above the $%.3f credit value. Everything else is unchanged by design (floor = flat price)." % ECON["credit_value_usd"])
    w("\n## 9. Claude prompt caching (implemented; usage ASSUMED, not live-verified)\n")
    w("5-minute cache: writes cost 1.25x input, reads 0.1x (Sonnet 5.5 reads: $0.10/M). A write is a LOSS unless a later turn reads it inside 5 minutes. "
      "Long chat = 12,000 input tokens, 1,200 visible output, thinking x2, output cap %d. API cost per request, USD:\n" % args.max_output)
    w("| Model | no caching | steady state (80% read, 5% written) | first turn (100% written) | miss every turn (100% written, never read) |")
    w("|---|---|---|---|---|")
    for mid in ("anthropic:sonnet-5-5", "anthropic:haiku-5-5"):
        r = pricing.resolve_rates(MODELS[mid], when, 12000)
        out_t = min(round(1200 * 3), args.max_output)
        vals = [pricing.cost_micros(r, 12000, rd, out_t, wr) / 1e6 for rd, wr in ((0, 0), (9600, 600), (0, 12000), (0, 12000))]
        w(f"| {MODELS[mid]['label']} | " + " | ".join(f"{v:.4f}" for v in vals) + " |")
    w("\nThe app only marks a request for caching when the prompt is at least ANTHROPIC_CACHE_MIN_CHARS (default 12,000 chars) and not a document chat (excerpts change every turn). "
      "Metered credits reserve the all-written worst case, so a first-turn write is covered by the reservation and the charge follows the real usage.")
    w("\n## 10. Reservation estimator failure: how much could we absorb? (assumptions, not measurements)\n")
    margin = float(ECON.get("reserve_safety_margin", 1.25))
    w("The reservation is an ESTIMATE (app/pricing.py conservative_input_tokens x economics.reserve_safety_margin = " + f"{margin:.2f}" + "). If the provider counts more tokens than we estimated, the user is charged at most the reservation and the rest is absorbed and logged as uncovered cost. "
      "`k` = estimated / true input tokens (k=1 means the estimate was exact before the safety margin is considered; k<1 means we under-estimated). True input 10,000 tokens, output at the " + str(args.max_output) + " cap, prompt not cached. USD per affected request:\n")
    w("| Model | k | reserve cr | real cost cr | credits charged | uncovered USD | share of a Pro-600 user's requests that must be this bad to cost 1 margin point |")
    w("|---|---|---|---|---|---|---|")
    true_in = 10000
    for mid in PREMIUM:
        for k in (1.5, 1.0, 0.7, 0.5):
            est = int(true_in * k)
            r_est = pricing.resolve_rates(MODELS[mid], when, est)
            r_true = pricing.resolve_rates(MODELS[mid], when, true_in)
            reserve = max(1, pricing.credits_for_cost(pricing.cost_micros(r_est, est, 0, args.max_output, cache_write_tokens=est), ECON))
            real_micros = pricing.cost_micros(r_true, true_in, 0, args.max_output)
            need = pricing.credits_for_cost(real_micros, ECON)
            charged = min(need, reserve)
            covered = reserve * ECON["credit_value_usd"] / ECON["markup"]
            unc = max(0.0, real_micros / 1e6 - covered) if need > reserve else 0.0
            pct = ("n/a" if unc == 0 else f"{net_pro / 100 / (unc * 600) * 100:.0f}% of 600 requests")
            w(f"| {MODELS[mid]['label']} | {k} | {reserve} | {need} | {charged} | {unc:.4f} | {pct} |")
    w("\nReading: even when the estimate is half the true size, the absorbed amount per request is a fraction of a cent to a few cents. It only matters if MANY requests are under-estimated, which is why the admin finance report shows `uncovered_cost_usd`, `credit_overrun_requests` and `max_actual_input_vs_estimate`; "
      "check them weekly in the beta and raise `economics.reserve_safety_margin` if overruns appear. No tokenizer-exact guarantee exists without calling each vendor's count endpoint, which needs network and keys.")
    return "\n".join(out)


def build_all(args):
    import copy
    a1 = copy.copy(args)
    doc = [build(a1), sensitivity(a1)]
    a2 = copy.copy(args); a2.date = "2027-01-05"
    doc += ["\n---\n# Same simulation after Gemini 3.8 Flash leaves its introductory price\n", build(a2)]
    a3 = copy.copy(args); a3.max_output = 4000
    doc += ["\n---\n# Output-cap sensitivity: 4,000-token cap (sections 1-2 only)\n", build(a3, sections={2})]
    return "\n".join(doc)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="2026-12-02")
    ap.add_argument("--hour", type=int, default=7, help="UTC hour of the simulated requests; 7 = DeepSeek PEAK (conservative)")
    ap.add_argument("--max-output", type=int, default=1500)
    ap.add_argument("--retry-rate", type=float, default=0.02, help="share of requests where a retried/timeout attempt is billed to us on top of the delivered answer (assumed)")
    ap.add_argument("--fail-rate", type=float, default=0.01, help="share of requests refunded to the user but still billed to us (empty/partial/cancelled) (assumed)")
    ap.add_argument("--waste", type=float, default=None, help="override retry+fail total directly")
    ap.add_argument("--cached-share", type=float, default=0.0, help="share of input billed at cached rates for OpenAI/Gemini/DeepSeek (0 = conservative)")
    ap.add_argument("--flat", action="store_true", help="reproduce the OLD flat chat/compare credit pricing")
    ap.add_argument("--all", action="store_true", help="print the full docs/MARGIN_SIMULATION.md")
    ap.add_argument("--fee-pct", type=float, default=5.0)
    ap.add_argument("--fee-fixed", type=float, default=0.50)
    ap.add_argument("--payout-pct", type=float, default=1.0)
    ap.add_argument("--md", action="store_true")
    _a = ap.parse_args()
    METERED = not _a.flat
    print(build_all(_a) if _a.all else build(_a))
