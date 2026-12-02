# Backup and recovery (status: scripts IMPLEMENTED, UNTESTED; Atlas backups are configuration, not code. Nothing here has been restored yet)

## What must survive
1. **MongoDB**: users, credit ledger, conversations, billing markers, audit log. The ledger is the money.
2. **S3 files**: uploaded documents.
3. **Secrets**: the Fernet `MFA_ENCRYPTION_KEY` (losing it locks enrolled admins out), `BILLING_WEBHOOK_SECRET`, provider keys. Store them in a password manager AND the host's secret store.
Code is in git; the host holds nothing else.

## Layers
| Layer | What | Where it is set |
|---|---|---|
| 1. Atlas Cloud Backup | Snapshots + continuous point-in-time restore (M10+). Choose retention of at least 7 daily + 4 weekly | Atlas UI: Cluster → Backup. Flex/M0 do not give you this; do not hold customer money there |
| 2. Logical dump | `tools/backup_mongo.sh` nightly → gzip archive → your S3 bucket (`BACKUP_S3_URI`), 14-day local retention, SHA-256 beside it | cron on any machine with `mongodump`, or a scheduled job on the host |
| 3. Object store | S3 versioning is optional; deletes are deliberate. Enable provider-side durability, not versioning, unless you accept the retention issue in docs/S3_SETUP.md | bucket |

## Restore drill (do this BEFORE launch, then quarterly)
`MONGODB_URI=<disposable cluster> tools/restore_drill.sh path/to/mosaic-....archive.gz`
It restores into a scratch `mosaic_drill_*` database (it refuses any other name), runs `python -m app.cli check-integrity` (every user's balance must equal the sum of their ledger rows) and drops the scratch database. It prints the **measured restore time**; write that number in your runbook. A drill that fails means the backup is not trustworthy.

## Recovery targets (set deliberately, then verify)
Proposed: RPO 24 h or better (point-in-time on M10 gives minutes), RTO 4 h. Whether that is acceptable for customers who have paid is a business decision for you.

## If the ledger and a balance disagree
Never auto-correct. The reconciliation job alerts; investigate from the audit log and ledger, fix by an audited admin adjustment, and keep the evidence.
