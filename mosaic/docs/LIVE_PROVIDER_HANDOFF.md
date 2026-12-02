# Handoff: live provider verification (for your developer)
Nothing in this repo has called a real AI provider. Everything below is NOT VERIFIED until done. Spending is gated: `tools/live_cost_estimate.py` prints the exact worst-case cost, and `tests/live/` refuses to start unless `LIVE_APPROVED_USD` is at least that amount (about $0.03 for one provider, $0.06 for all four at default caps). Get the owner's written approval of the amount first.

What to confirm live, per provider (OpenAI, Anthropic, Gemini, DeepSeek):
1. The model ids in `config/catalog.json` exist and the key can call them (`tests/live/test_live_providers.py`).
2. Streaming arrives incrementally through the real HTTPS path (not one buffered block) and the final usage numbers match what the provider bills.
3. Token counts and `cost_micros` recorded by Mosaic vs the provider dashboard for the same requests (this validates `docs/PRICE_AND_MARGIN_VERIFICATION.md`).
4. Error behaviour with a bad key, a rate limit and a timeout: the user sees the friendly message, is not charged, nothing leaks (`docs/acceptance` A14/A21 prove the UI side with a simulator only).
5. Prompt caching on Anthropic, reasoning-token accounting on the reasoning models, and the output cap behaviour.
6. A compare run with all four vendors and a synthesis, charged amount vs expectation.
Then run the acceptance suite once against the real stack with a throwaway account.
