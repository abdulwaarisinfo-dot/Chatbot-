# Price and margin verification (2026-12-03)
**Status: prices VERIFIED from vendor pages on 2026-12-03 (no API call made). Margins are SIMULATED from those prices and assumed usage; no real usage exists, so no margin is MEASURED.**

## What was checked
All eight catalogue models were compared with the vendors' public pricing pages on 2026-12-03 and `config/catalog.json` matches. Rerun the check whenever a vendor changes prices: a wrong price silently over- or under-charges every user. Dated item: Gemini 3.8 Flash is on an introductory price through 2026-12-31; re-running `--date 2027-01-05` moves the typical-user figures by at most about 1 point (Ultimate at 100% use: 90% to 89%), but update the catalogue price on 2027-01-01.

## Result (`tools/margin_sim.py --fee-pct 5 --fee-fixed 0.5`)
- Credit value $0.002, markup 1.5x on provider cost. Worst-case single-scenario gross margin about 83 to 90% (the worst scenario row is compare x3 premium-heavy with synthesis; see docs/MARGIN_SIMULATION.md for the full table).
- Typical Pro user ($9, 600 credits): 96% / 94% / 91% gross margin at 40 / 70 / 100% of the allowance spent. Net revenue per Pro subscriber $7.97 after the assumed 5% + $0.50 payment fee; Ultimate $17.37.
- Free tier: about $0.031 per verified user per month if all 30 credits go to cheap models.

## Not in these numbers (they all reduce profit)
Fixed infrastructure (~$35 to $105/month, docs/HOSTING.md), the real Polar fee (the 5% + $0.50 figure is an ASSUMPTION; check Polar's current fee page and any currency-conversion or payout charge to a Pakistani bank), refunds, chargebacks, taxes, support time, and usage mixes that differ from the assumed profiles. Reasoning-heavy models can spend the whole output cap on thinking, so premium costs are bounded by `MAX_OUTPUT_TOKENS`, not by typical answers.

## What would turn this into measured data
The admin Finance panel already splits MEASURED from ESTIMATED figures. After the first live provider run (needs your approval, see tools/live_cost_estimate.py) and the first weeks of real use, compare "API cost per credit charged" with the assumed value. If it exceeds $0.002 / 1.5 = $0.00133 the markup is not covering cost.
