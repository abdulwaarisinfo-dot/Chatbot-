"""One-way, NON-DESTRUCTIVE copy of a Mosaic SQLite database into an empty PostgreSQL database.

  python3 tools/sqlite_to_postgres.py --sqlite data/mosaic.db --dry-run
  python3 tools/sqlite_to_postgres.py --sqlite data/mosaic.db --pg "$DATABASE_URL"

- The SQLite file is opened read-only and is never modified.
- Refuses to write unless every target table is empty. Never drops, truncates or updates anything.
- Runs in ONE Postgres transaction; any error rolls everything back.
- Verifies row counts and the sum of users.credits before committing.
STATUS: the --dry-run path is tested. The --pg path is UNTESTED (no Postgres server was available); run it against a
scratch database first. Requires `pip install 'psycopg[binary]'`."""
import argparse
import sqlite3
import sys

ORDER = ["users", "sessions", "reset_tokens", "email_tokens", "projects", "conversations", "messages", "files", "chunks",
         "ledger", "usage_events", "provider_calls", "model_settings", "webhook_events", "audit_log", "rate_hits"]
IDENTITY = {"chunks": "id", "ledger": "id", "usage_events": "id", "audit_log": "id", "provider_calls": "id"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sqlite", required=True)
    ap.add_argument("--pg")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--skip-rate-hits", action="store_true", default=True)
    a = ap.parse_args()
    src = sqlite3.connect(f"file:{a.sqlite}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    have = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    counts = {t: src.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ORDER if t in have}
    credits = src.execute("SELECT COALESCE(SUM(credits),0) FROM users").fetchone()[0]
    print("source rows:", counts, "| total user credits:", credits)
    if a.dry_run or not a.pg:
        print("dry run: nothing written")
        return 0
    import psycopg  # type: ignore[import-not-found]
    with psycopg.connect(a.pg) as pg:   # context manager = one transaction; exception => rollback
        cur = pg.cursor()
        for t in counts:
            cur.execute(f"SELECT COUNT(*) FROM {t}")
            if cur.fetchone()[0] != 0:
                print(f"ABORT: target table {t} is not empty. Use a fresh database.")
                return 2
        for t in counts:
            if t == "rate_hits" and a.skip_rate_hits:
                continue  # ephemeral
            cols = [r[1] for r in src.execute(f"PRAGMA table_info({t})")]
            sql = f"INSERT INTO {t} ({','.join(cols)}) " + ("OVERRIDING SYSTEM VALUE " if t in IDENTITY else "") + f"VALUES ({','.join(['%s'] * len(cols))})"
            rows = [tuple(r) for r in src.execute(f"SELECT {','.join(cols)} FROM {t}")]
            for i in range(0, len(rows), 1000):
                cur.executemany(sql, rows[i:i + 1000])
            if t in IDENTITY:
                cur.execute(f"SELECT setval(pg_get_serial_sequence('{t}','id'), COALESCE((SELECT MAX(id) FROM {t}),1))")
        for t, n in counts.items():
            if t == "rate_hits" and a.skip_rate_hits:
                continue
            cur.execute(f"SELECT COUNT(*) FROM {t}")
            got = cur.fetchone()[0]
            if got != n:
                raise SystemExit(f"VERIFY FAILED {t}: source {n} target {got}; rolled back")
        cur.execute("SELECT COALESCE(SUM(credits),0) FROM users")
        if cur.fetchone()[0] != credits:
            raise SystemExit("VERIFY FAILED: credit totals differ; rolled back")
    print("copied and verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
