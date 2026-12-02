# Running the 71 real-MongoDB tests (status: harness TESTED LOCALLY; the 71 cases themselves are BLOCKED until you run this)

## Where this must be run
**Not from the authoring sandbox.** It cannot open MongoDB connections: outbound traffic is limited to HTTPS through a proxy, a direct connection to port 27017
was refused when tested on 2026-12-03, and `pymongo` cannot be installed there. So the real run happens on **your machine** (or any machine with internet),
and you send back `docs/test_output/real_mongo_*` (no credentials in those files). I then fix whatever it shows.

## Option A: MongoDB Atlas free cluster (recommended: nothing to install except Python 3.13)
1. Create a free account and an **M0 (free) cluster**. Use an empty, dedicated cluster: the preflight refuses clusters holding other databases.
2. **Database Access** → add a database user (password auth) with the built-in role **readWriteAnyDatabase** (tests create and drop `mosaic_test_*` databases). Use a throwaway password.
3. **Network Access** → add your current IP (not 0.0.0.0/0).
4. **Connect → Drivers** → copy the `mongodb+srv://…` string and put your user and password in it.
5. In the project folder:
   ```bash
   export MONGODB_TEST_URI='mongodb+srv://USER:PASSWORD@cluster0.xxxxx.mongodb.net/'
   export MOSAIC_CONFIRM_DISPOSABLE_MONGODB=yes-this-database-is-disposable
   tools/run_real_mongo_tests.sh
   ```
6. Delete the database user (or the cluster) when finished.
Atlas free clusters throttle throughput and have storage limits: good for **correctness**, not for the load test. Do not judge performance on M0.

## Option B: local Docker replica set (no account)
```bash
docker compose -f docker-compose.mongo-test.yml up -d --wait
export MONGODB_TEST_URI='mongodb://127.0.0.1:27017/?replicaSet=rs0&directConnection=true'
export MOSAIC_CONFIRM_DISPOSABLE_MONGODB=yes-this-database-is-disposable
tools/run_real_mongo_tests.sh
docker compose -f docker-compose.mongo-test.yml down -v
```
The compose file is UNTESTED (no Docker daemon where it was written).

## What the script does
1. Creates `.venv-mongotest`, installs `requirements-dev.txt` (this is also what makes the environment reproducible; after the first successful install run `pip freeze > requirements.lock` and commit it).
2. **Preflight** (`tools/mongo_preflight.py`): refuses unless the confirmation phrase is set, the URI is not production-looking and names no non-`_test` database, the server is a replica set, and the cluster holds no foreign databases; then proves a multi-document transaction works. Writes `real_mongo_preflight.json`.
3. Runs the real-MongoDB tests (`-k "REAL_MONGODB or test_mongo_real"`, expected: 71). Each test uses its own `mosaic_test_<random>` database and drops it afterwards.
4. **Verdict** (`tools/real_mongo_verdict.py`): `VERIFIED AGAINST REAL MONGODB` only if all 71 ran and passed (0 failed, 0 errored, 0 skipped). Anything else prints `NOT VERIFIED`.

## Next, once the verdict is VERIFIED (not before)
- Full suite on the real server: `MONGODB_TEST_URI=… python -m pytest tests -q -rs`.
- Migration rehearsal on a copy of real data, following docs/MONGODB_MIGRATION.md (dry-run, migrate, verify, interrupt and resume, `--rollback-plan`).
- Load test on a **non-free** cluster; the pass criteria are the invariants in tools/loadtest.py.
Only then are the labels in PHASE_STATUS.md changed to VERIFIED AGAINST REAL MONGODB, and only for what actually ran.

## What I expect to find (hypotheses, not facts)
Write-conflict retry behaviour, transaction size/time limits, index builds, and any SQL-adapter translation the mock accepts but the server rejects. The mock serialises transactions, so it cannot show conflicts.
