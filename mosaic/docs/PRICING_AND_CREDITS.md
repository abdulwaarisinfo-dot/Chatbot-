> **HISTORICAL for sections describing flat per-model chat credits and no Anthropic caching.** Current behaviour: usage-based settlement; see PHASE_STATUS.md.

# Pricing, credits and margins (catalogue re-verified 2026-12-02, usage-based chat credits added)

Source of truth: `config/catalog.json` (prices, context limits, capabilities, effective dates and the vendor URL for each).
Formulas: `app/pricing.py`. Simulation: `python3 tools/margin_sim.py` -> `docs/MARGIN_SIMULATION.md` (full tables, two price dates, a 4,000-token-cap sensitivity).
**Every usage number in the simulation is an assumption until the closed beta produces real averages (admin finance report).**

## How a request is priced
1. **Real cost** per provider call = (uncached input x input price) + (cached input x cached price) + (output incl. thinking x output price), using the price version in force at the request time (DeepSeek peak windows and long-context tiers included). Stored in micro-USD in `provider_calls`; a cached price that the vendor page did not publish is treated as the full input price.
2. **Chat / compare answers** charge a flat credit amount per model (catalogue `credits`), calibrated at cost x 1.5 / $0.002 on a typical request (3,500 in, 1,500 out incl. thinking).
3. **Synthesis is metered**: reserve a worst-case bound for the chosen model, then charge `ceil(real cost x 1.5 / $0.002)` (min 1, never above the reservation), refund the rest.
4. **Retries and failures** are absorbed by us: the user is charged once (or refunded fully when nothing was delivered); our cost is still recorded.

## Examples (hand-checked in tests/test_pricing.py and tests/test_costs_retries.py)
- GPT-6.1 Sol, 10,000 in / 2,000 out: 10,000 x $2 + 2,000 x $10 per M = **$0.04**; with 8,000 input tokens cached ($0.10/M): **$0.0248**.
- Gemini 3.8 Flash, 5,000 in / 3,000 out (2,200 of it thinking, already inside the 3,000): 5,000 x $0.75 + 3,000 x $3.75 per M = **$0.015**; the same call after 2027-01-01 costs 2x.
- DeepSeek Flash at 07:00 UTC Monday (peak) is twice the off-peak price for the same tokens.
- Synthesis on the cheapest model: real cost $0.000021 -> 1 credit, though up to 3 were reserved.

## Results (full tables in docs/MARGIN_SIMULATION.md)
- API cost per credit stays between $0.0003 and $0.0013 on every flat-priced request except **long premium chats** ($0.0023; flagged), against a $0.002 credit COGS value. Net revenue per credit is $0.0133 (Pro 600) / $0.0080 (Pro 1000).
- Whole allowance spent on one request type (stress test, after payment fees, before fixed costs): Pro 600 credits 82-98%; Pro 1,000 credits 70-96%; Ultimate 1,500 credits 80-97%.
- Usage-profile estimates (assumed mixes): typical Pro user 92% (600) / 86% (1,000) at 100% utilisation.
- Free tier: 30 credits on cheap models costs about $0.03 per verified user per month.
- Sensitivity: raising the output cap to 4,000 tokens drops the worst case (long premium chat) to 73% (600) / 54% (1,000) because flat per-model credits do not re-price.

## Recommendation
- **API cost is not the binding constraint at either allowance.** The risks are the things the model leaves out: fixed infrastructure (at 10 paying customers revenue is ~$80, so a $40 server matters more than API spend), refunds/chargebacks, a vendor price rise, and the unconfirmed payment-fee assumption.
- **Launch Pro at 600 credits; raise to 1,000 once beta telemetry confirms the assumptions.** Raising an allowance is free goodwill; cutting one is a trust problem. 1,000 is defensible on margin alone (>=70% worst case at the 1,500 cap).
- Close the one flat-price hole before public launch: either meter chat like synthesis or add a premium surcharge for long inputs. Do this before raising the output cap.
- Gemini 3.8 Flash doubles in price on 2027-01-01; its credit cost is scheduled from 7 to 13 on that date in the catalogue.
- Positioning: 600 credits is about 35 premium (Sol/Sonnet) answers. That is what premium models cost at list price; do not promise "all top models, generously".

## Update 2026-12-02 (re-verification and what it changed)
Every model was re-checked against the vendor's own page (OpenAI developers.openai.com/api/docs/pricing, Anthropic platform.claude.com model pages, ai.google.dev/gemini-api/docs/pricing, api-docs.deepseek.com/quick_start/pricing). Result: input/output prices and long-context tiers for the seven catalogued models are unchanged; **two cached-input prices that were unknown are now published and recorded**:
- Gemini 3.8 Flash cached input: **$0.075/M** until 2026-12-31, **$0.15/M** from 2027-01-01 (was assumed = full input price, a 10x over-estimate for cached tokens).
- Gemini 3.5 Flash-Lite cached input: **$0.03/M** (was assumed = $0.30). The separate $1.00/M/hour storage fee applies only to explicit caches, which Mosaic never creates.
- DeepSeek states Chinese public holidays are fully off-peak; the engine cannot know them and keeps billing the peak estimate on those days (conservative, now documented in the catalogue note).
- Gemini 3.8 Flash has **no** long-context tier (the old note assumed a 200K split).

Findings that need a decision, not a code change:
1. **OpenAI now lists `gpt-6.2-sol` ($2/$10, 1.05M context, 128K max output) as its flagship "go-to" model.** The catalogue still sells `gpt-6.1-sol`. Both exist today, so nothing is broken, but 6.1 may be retired; adding or replacing a model changes credits and the live-test list, so it is left for you to approve. Cached/long-context prices for 6.2 were not read.
2. **Claude caching is never used.** Anthropic prompt caching is opt-in (`cache_control`) and `app/providers/anthropic.py` does not send it, so every Claude turn pays full input price. For long conversations this is the largest cost lever (cache reads are $0.10/M vs $2/M on Sonnet 5.5). Implementing it needs a live key to confirm the usage fields; not done.
3. Chat/compare credits are still flat per model (unchanged); cached-input savings on OpenAI/Gemini/DeepSeek therefore raise margin rather than lowering price. `docs/MARGIN_SIMULATION.md` section 6 quantifies this.

Simulation additions (tools/margin_sim.py, all usage still ASSUMED): document chats (+4 retrieved chunks, +2 credits), reasoning-heavy replies, explicit retry (2%) and failed-request (1%) rates, cached-input sensitivity, and a 0-50% waste table for provider incidents. Reasoning-heavy replies cost the same as normal ones because the 1,500-token output cap binds, which protects spend but can leave the visible answer truncated or empty (refunded when empty, but our cost is still recorded).
Pro recommendation unchanged by the new scenarios: worst single-request-type margin at 600 credits is 82% (long premium chat); at 1,000 credits 70%; a 50%-waste incident leaves the typical Pro user at 87% / 78%. Launch at 600 credits; revisit after telemetry.

## Update 2026-12-02 (second pass): GPT-6.2 Sol, cache writes, Anthropic caching, usage-based chat credits
**Catalogue (all re-read from vendor pages 2026-12-02; prices per 1M tokens):**
| Model | In | Cached | Cache write | Out | Notes |
|---|---|---|---|---|---|
| GPT-6 Luna | 0.10 | 0.01 | 0.125 | 0.50 | over 272K input: input/cache x2, output x1.5 (tier added today; was missing) |
| GPT-6.1 Sol | 2.00 | 0.10 | 2.50 | 10.00 | same 272K tier; RETAINED |
| **GPT-6.2 Sol (new)** | 2.00 | 0.10 | 2.50 | 10.00 | id `gpt-6.2-sol`, 1,050,000 ctx, 128K max out, text+image in, reasoning, streaming, prompt caching; env override `OPENAI_MODEL_SOL_62` (separate from 6.1's `OPENAI_MODEL_SOL`) |
| Claude Haiku 5.5 | 0.10 | 0.01 | 0.125 | 0.50 | over 100K input: 0.50/0.05/0.625/2.50 |
| Claude Sonnet 5.5 | 2.00 | 0.10 (0.20 before 2026-10-07) | 2.50 | 10.00 | 5-minute cache write; 1-hour write would be $4 (not used) |
| Gemini 3.5 Flash-Lite | 0.30 | 0.03 | n/a | 2.50 | |
| Gemini 3.8 Flash | 0.75 -> 1.50 on 2027-01-01 | 0.075 -> 0.15 | n/a | 3.75 -> 7.50 | scheduled change tested at the boundary |
| DeepSeek Flash | 0.15 / peak 0.30 | 0.003 / 0.006 | n/a | 0.60 / 1.20 | peak 01-04 and 06-10 UTC Mon-Fri; Chinese holidays are off-peak (we still bill the peak estimate) |
Gemini caveat: the Gemini pricing page was read through search snippets plus one fetch that returned only the first 100K of 106K characters and did not list these two models; figures agree across the snippets and Google's Vertex page but treat Gemini as the least firmly verified row.

**Cache-write billing is new and matters.** OpenAI bills cache writes at 1.25x input from GPT-5.6 on (so GPT-6.x), Anthropic at 1.25x (5-minute TTL). The cost engine now carries `cache_write_tokens` (migration 5) and prices them; regular input = input - cache reads - cache writes, clamped so overlapping vendor counts can never make a negative charge. OpenAI's field name (`prompt_tokens_details.cache_write_tokens`) comes from OpenAI forum posts and OpenRouter's migration notes, NOT from a live response here; if absent the cost is under-reported by up to 25% of input cost on writes, which is why the metered reservation assumes every input token is a write.

**Anthropic prompt caching** (adapter): one `cache_control: ephemeral` breakpoint on the last block of the last message, only when ANTHROPIC_PROMPT_CACHE=true (default) and the prompt is at least ANTHROPIC_CACHE_MIN_CHARS (12,000) and the request is not a document chat (excerpts live in the system prompt and change every turn, so a write would never be read). A write is dearer than no caching (Sonnet long chat: $0.0450 vs $0.0390) and only pays after a read: steady state $0.0211. Whether real replies show those savings is UNVERIFIED until the live test runs.

**Usage-based chat and compare credits.** Old: flat credits per model, so a long premium chat (12K input tokens) cost 17 credits but $0.039 of API spend ($0.00229/credit vs the $0.002 credit value). New (app/main.py `metered_terms`, engine `floor_credits`): reserve the worst case for THIS prompt (estimated input priced as cache writes + the 1,500-token output cap), run, then charge `max(floor, ceil(real cost x 1.5 / 0.002))` capped at the reserve and refund the rest. floor = flat model price (+2 for documents) x `economics.chat_floor_fraction` (absent = 1.0, so short chats cost exactly what they did). Same long chat now costs 30 credits ($0.00130/credit). Normal 3,500-token chats are unchanged (17 credits on Sonnet/Sol). Historical ledger rows and balances are untouched; nothing is migrated.
Consequences to know: a user needs enough balance for the worst case up front (a ~6,700-token prompt on a premium model can need ~9+ credits on test prices, 30 on Sonnet), the "17 cr" shown next to a model in the UI is now the typical/minimum price (UI not changed, per your instruction), and the real input cap in the app is about 8,000 tokens of history plus document excerpts, so the simulation's 12,000-token "long chat" is deliberately pessimistic.

**Margin after these changes** (docs/MARGIN_SIMULATION.md, assumed usage, 3% waste): worst single request type at Pro 600 credits 90% (was 82%), Pro 1000 83% (was 70%), Ultimate 88% (was 80%). Typical Pro user 91% at 100% utilisation (Pro 600), premium-seeking power user 90%. A 50%-waste provider incident still leaves a typical Pro 600 user at 87%. **Recommendation unchanged: launch Pro at $9 / 600 credits.** Payment fee (5% + $0.50 + 1% payout) is still unconfirmed.
