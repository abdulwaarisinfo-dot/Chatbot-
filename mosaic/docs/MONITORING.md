# Monitoring and alerting (status: IMPLEMENTED; delivery path TESTED LOCALLY against a local HTTP server; NOT VERIFIED against Slack/Discord/Prometheus)

## 1. Alerts that reach a human
Set `ALERT_WEBHOOK_URL` to a Slack or Discord incoming-webhook URL (`ALERT_WEBHOOK_FORMAT=slack|discord|json`). Then run **`python -m app.cli alert-test`** on the server: it prints `delivered` only if the webhook accepted the message. Do this before launch and after every change of URL.
Delivery is on a background thread: a dead webhook cannot slow the app, floods are bounded (`alert_webhook_dropped_total`), and a failure is counted (`alert_webhook_failures_total`) and logged. Production logs `no_external_alert_sink` at start-up if the variable is unset.
Alerts raised today: `balance_ledger_mismatch`, `maintenance_job_failed`, `storage_cleanup_stalled`, `billing_duplicate_period_payment`, `billing_conflicting_event`, `billing_event_rejected`, and an unknown billing user.

## 2. Metrics
`GET /metrics` (Prometheus text) exists only when `METRICS_TOKEN` is set and requires `Authorization: Bearer <token>`. Ready-made rules: `deploy/prometheus-alerts.yml`. The same figures are on `/api/admin/ops` (admin + MFA).
A free hosted option that needs no Prometheus server: Grafana Cloud's free tier scraping `/metrics`, or simply the Render/host metrics plus the uptime check below.

## 3. Uptime
Point a free external monitor (UptimeRobot, Better Stack, Uptime Kuma) at `https://YOUR_DOMAIN/api/health` every minute, alerting to the same channel. `deploy/smoke.sh https://YOUR_DOMAIN` is the black-box post-deploy check (no provider spend).

## 4. What to look at weekly (admin ops page)
Open reconciliation mismatches (must be 0), oldest storage tombstone age, last successful maintenance run times, webhook failures, credit overruns (`uncovered_micros`).

## Not done
No error tracker (Sentry) is wired; no log shipping; no bounce processing. Logs go to stdout (the host keeps them): add a log drain when you need retention.
