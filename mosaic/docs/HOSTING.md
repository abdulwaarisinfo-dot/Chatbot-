# Hosting recommendation (researched 2026-12-03; NOTHING IS DEPLOYED OR PURCHASED. Approve before I prepare a real deploy)

## What Mosaic needs from a host
- An **always-on** process (no scale-to-zero): model answers stream over SSE for tens of seconds, and a background loop runs the reaper, reconciliation and storage cleanup.
- Outbound **TCP to MongoDB Atlas** (port 27017 plus SRV DNS), HTTPS to four model vendors and the payment vendor, and **outbound SMTP** (587 or 465).
- **Exactly one app instance** for now (see "Scaling limits").
- No local state: MongoDB holds data, S3 holds files. A rebuilt host loses nothing.

## Recommendation
| | Closed beta (invited users, no real money at risk) | First paying customers |
|---|---|---|
| App | Render web service, Docker, `render.yaml` in this repo, Frankfurt | same |
| Database | Atlas **Flex**, $8 to $30/month, 5 GB, hard cap 500 ops/s, no private networking | Atlas **M10 dedicated**, from ~$57/month, Cloud Backup (snapshots + point-in-time), uptime SLA |
| Files | S3-compatible bucket (AWS S3, or Cloudflare R2/Backblaze B2 for cheaper egress) | same |
| Approx. monthly | **~$35 to $55** | **~$85 to $105** plus pay-per-use (S3 cents, e-mail free tier) |

**Why a managed PaaS and not a bare VPS.** A VPS is cheaper (a Hetzner Cloud server is roughly 5 to 20 EUR/month; its prices rose twice in 2026 and the cheapest CX plan was reported unavailable to order) but you would own OS patching, firewalling, restarts and TLS renewal. For a solo builder handling customer money, that operational risk is worth more than the ~$10 to $20/month difference. The VPS path is still supported: `deploy/docker-compose.production.yml` + `deploy/Caddyfile.production`.

**Why the database moves to M10 at the first paying customer.** The credit ledger is the money. Atlas's own docs describe Flex as suited to non-production use and the free M0 as capped at 100 operations/second with weekly bandwidth limits and no published backups. M10 adds the backups and SLA that a ledger needs. Flex is fine for a closed beta of test accounts.

**Region.** Put the app and the Atlas cluster in the same region (Frankfurt). Pakistani users see roughly 150 ms to Frankfurt, EU users are close, and US users add about 90 ms before the first token; none of that affects streaming speed. The model vendors are the real latency.

**Alternatives considered.** Railway (usage-based, harder to predict). Fly.io (cheap and flexible, but a third-party aggregator logged the most incidents of the three in mid-2026, and a no-inbound-traffic worker cannot be woken by its proxy). Google Cloud Run / AWS App Runner (scale-to-zero model fights SSE and the background loop).

## Things I could NOT verify, and you must check before paying
1. **Atlas network access.** Flex and M0 have no VPC peering or private endpoints. Either allow the host's static outbound IPs in Atlas "Network Access" (preferred; check whether Render gives your service a fixed outbound IP range) or allow `0.0.0.0/0` and rely on TLS + a strong password (acceptable for beta, not later).
2. **Outbound SMTP.** Confirm 587/465 are open from the host (some hosts block SMTP on cheap plans). If blocked, use your mail provider's HTTPS API (needs a small code change; ask me).
3. **Paying from Pakistan.** Whether Render, MongoDB and your mail provider accept your card (international e-commerce enabled) or need a USD virtual card / Payoneer / Wise card.
4. **Prices.** All figures come from vendor pages and third-party roundups dated Oct to Nov 2026; confirm on each checkout page.

## Scaling limits (honest)
Run one instance and scale vertically. In-flight request counters and the maintenance loop are per process; a second instance would run every job twice (they are written to be idempotent and safe, but that has not been tested under real concurrency) and halve the effective limits. Before scaling out: add a MongoDB-backed leader lock for the maintenance loop and move the in-flight counters into the database. Expected need: not before several hundred active users. Move to a larger Render plan first.

## Rough break-even
At about $90/month fixed cost and roughly $7 net per Pro subscriber after payment fees and model costs (tools/margin_sim.py: 88 to 91% gross margin on the allowance, assumptions not measurements), **about 13 paying Pro subscribers** cover infrastructure. That ignores your time, tax, support and any marketing.

## Not decided, needs you
Provider choice (Render vs VPS), region, and whether to start on Flex or go straight to M10. Tell me and I will prepare the exact deploy steps; I will not deploy without your explicit go.
