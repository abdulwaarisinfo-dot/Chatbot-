"""SQLite -> MongoDB migration with dry-run, crash recovery, full reconciliation and rollback.  Never modifies the SQLite file.

  python3 tools/sqlite_to_mongo.py --sqlite data/mosaic.db --mongo "$MONGODB_URI" --dry-run
  python3 tools/sqlite_to_mongo.py --sqlite data/mosaic.db --mongo "$MONGODB_URI" --confirm-database mosaic          # migrate
  python3 tools/sqlite_to_mongo.py ... --confirm-database mosaic --resume                                              # continue after a crash
  python3 tools/sqlite_to_mongo.py ... --verify-only                                                                   # re-check a finished migration
  python3 tools/sqlite_to_mongo.py ... --confirm-database mosaic --rollback                                            # wipe the migrated copy

Safety model
  * --dry-run performs NO writes: no collections, no indexes, no metadata. It reads the source, reads the target's state (only collections
    that already exist), and reports what a real run would do or refuse.
  * The target must be EMPTY. Anything else that already holds application data (and no migration marker) is refused: no overwrite, no mixing.
  * A marker document (_meta/migration) records state (in_progress|complete) and a fingerprint of the source. After a crash the marker stays
    in_progress; --resume continues only against the SAME source fingerprint, copies only rows that are missing, and refuses (never overwrites)
    if an already-copied row differs.
  * The source is opened read-only and its content fingerprint is taken before and after: if it changed (the app was still writing), the run fails.
  * Verification (always run at the end, and by --verify-only): per-collection counts and row-by-row content digests (ids, timestamps, every
    field, all ledger rows), id counters, unique/partial indexes, per-user balance and per-user ledger sums, ledger/reference integrity
    (no NEW problems versus the source). The marker becomes `complete` only if everything matches.
  * --rollback refuses unless (a) a marker exists, (b) --confirm-database equals the target database, (c) the SQLite source still matches the
    fingerprint in the marker, and (d) EVERY document in the application collections is identical (id, timestamps, all fields) to its source row:
    inserts, updates, deletions and same-count replacements after cutover all make it refuse. --force-discard-new-data overrides (c)/(d) after
    printing exactly what is destroyed. Only the application collections' documents, their id counters and the marker are deleted; stop the app first.
    --rollback-plan prints that analysis and writes nothing. SQLite is never modified and stays the source of truth until you retire it.
Exit codes: 0 ok / 1 verification failed / 2 refused (unsafe target or state) / 3 source changed during the run.
STATUS: IMPLEMENTED; TESTED AGAINST MOCK (tests/test_mongo_migration.py). Not run against a real MongoDB.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from collections.abc import Callable
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import integrity, mongo_sql
from app.mongo_schema import SCHEMA_VERSION, TABLES

ORDER = ["users", "projects", "conversations", "messages", "files", "chunks", "sessions", "email_tokens", "reset_tokens", "admin_mfa",
         "ledger", "usage_events", "provider_calls", "model_settings", "webhook_events", "audit_log", "rate_hits"]


class Refused(Exception):
    pass


class SourceChanged(Exception):
    pass


def _digest(rows) -> tuple[int, str]:
    h, n = hashlib.sha256(), 0
    for r in rows:
        h.update(json.dumps(r, separators=(",", ":"), default=str).encode())
        n += 1
    return n, h.hexdigest()


def _src_rows(src: sqlite3.Connection, t: str):
    cols = list(TABLES[t]["cols"])
    for r in src.execute(f"SELECT rowid AS _r, * FROM {t} ORDER BY rowid"):
        yield [r["_r"]] + [r[c] for c in cols]


def _dst_rows(db: Any, t: str):
    cols = list(TABLES[t]["cols"])
    proj = {c: 1 for c in cols} | {"_rowid": 1, "_id": 0}
    for d in db[t].find({}, proj).sort([("_rowid", 1)]):
        yield [d["_rowid"]] + [d.get(c) for c in cols]


def source_fingerprint(src: sqlite3.Connection) -> dict:
    fp = {}
    for t in ORDER:
        n, h = _digest(_src_rows(src, t))
        fp[t] = {"rows": n, "sha256": h}
    return fp


def _h(row) -> str:
    return hashlib.sha256(json.dumps(row, separators=(",", ":"), default=str).encode()).hexdigest()


def table_diff(src: sqlite3.Connection, db: Any, t: str, existing: set) -> dict:
    """Exact row-level comparison of the CURRENT target collection with the CURRENT source table (same column set, ids, timestamps, every field).
    Keys are the stable _rowid. Returns {'same': [mongo _id...], 'updated': [..], 'inserted': [..], 'missing': [rowid...]}.
    A same-count replacement (one row deleted, another inserted) shows up as one 'missing' plus one 'inserted'."""
    cols = list(TABLES[t]["cols"])
    want = {r[0]: _h(r) for r in _src_rows(src, t)}
    out: dict = {"same": [], "updated": [], "inserted": [], "missing": []}
    seen = set()
    if t in existing:
        proj = {c: 1 for c in cols} | {"_rowid": 1, "_id": 1}
        for d in db[t].find({}, proj):
            rid = d.get("_rowid")
            row = [rid] + [d.get(c) for c in cols]
            if rid is None or rid not in want:
                out["inserted"].append(d["_id"])
            elif _h(row) == want[rid]:
                out["same"].append(d["_id"]); seen.add(rid)
            else:
                out["updated"].append(d["_id"]); seen.add(rid)
    out["missing"] = [r for r in want if r not in seen]
    return out


def _safe_target(uri: str) -> str:
    """host/database with any credentials stripped, for display only."""
    rest = uri.split("://", 1)[-1].rsplit("@", 1)[-1].split("?", 1)[0].split("/", 1)[0]
    return f"{rest or 'localhost'} / database '{mongo_sql._dbname(uri)}'"


def _open_source(path: str) -> sqlite3.Connection:
    if not os.path.exists(path):
        raise Refused(f"source file not found: {path}")
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    ver = c.execute("PRAGMA user_version").fetchone()[0]
    if ver != SCHEMA_VERSION:
        raise Refused(f"source schema version {ver} != code schema version {SCHEMA_VERSION}; run the app/db.migrate on a COPY of the source first")
    return c


def _existing_collections(db: Any) -> set:
    return set(db.list_collection_names())


def _target_counts(db: Any, existing: set) -> dict:
    return {t: (db[t].count_documents({}) if t in existing else 0) for t in TABLES}


def verify(src: sqlite3.Connection, uri: str, out: Callable = print) -> int:
    """Returns the number of problems found (0 = the target matches the source)."""
    db = mongo_sql.database(uri)
    problems = 0

    def bad(msg: str) -> None:
        nonlocal problems
        problems += 1
        out("  PROBLEM: " + msg)
    for t in ORDER:
        sn, sh = _digest(_src_rows(src, t))
        dn, dh = _digest(_dst_rows(db, t))
        if sn != dn:
            bad(f"{t}: row count source={sn} target={dn}")
        elif sh != dh:
            bad(f"{t}: {sn} rows but content digest differs (ids/timestamps/fields)")
        else:
            out(f"  {t:16s} {sn:8d} rows, content digest identical")
        mx = max((r[0] for r in _src_rows(src, t)), default=0)
        ctr = db["_counters"].find_one({"_id": t}) or {}
        if int(ctr.get("n", 0)) < mx:
            bad(f"{t}: id counter {ctr.get('n', 0)} is behind the largest copied id {mx} (new rows would collide)")
        info = db[t].index_information()
        have = {(tuple(k for k, _ in v["key"]), bool(v.get("unique"))) for v in info.values()}
        for cols in TABLES[t]["unique"]:
            if (tuple(cols), True) not in have:
                bad(f"{t}: unique index on {cols} is missing")
    # per-user balances and per-user ledger sums
    sb = {r["id"]: r["credits"] for r in src.execute("SELECT id, credits FROM users")}
    tb = {d["id"]: d.get("credits") for d in db["users"].find({}, {"id": 1, "credits": 1, "_id": 0})}
    diff = [u for u in sb if sb[u] != tb.get(u)]
    if diff or set(tb) != set(sb):
        bad(f"user balances differ for {len(diff)} user(s): {diff[:5]}")
    else:
        out(f"  per-user balances: {len(sb)} users identical")
    sl = {r[0]: (r[1], r[2]) for r in src.execute("SELECT user_id, COUNT(*), COALESCE(SUM(amount),0) FROM ledger GROUP BY user_id")}
    tl: dict = {}
    for d in db["ledger"].find({}, {"user_id": 1, "amount": 1, "_id": 0}):
        n, s_ = tl.get(d["user_id"], (0, 0))
        tl[d["user_id"]] = (n + 1, s_ + (d.get("amount") or 0))
    if sl != tl:
        bad(f"per-user ledger (count, sum) differs for {len([u for u in set(sl) | set(tl) if sl.get(u) != tl.get(u)])} user(s)")
    else:
        out("  per-user ledger counts and sums identical")
    # integrity: the target must not have NEW problems relative to the source
    src_issues = integrity.check(src)  # read-only source connection: never open the source read-write (that could change its journal mode)
    dst_issues = integrity.check(mongo_sql.connect(uri))
    new = {k: v for k, v in dst_issues.items() if k not in src_issues}
    if new:
        bad(f"integrity problems that are not in the source: {list(new)}")
    else:
        out(f"  integrity: no new problems (source already had {len(src_issues)} flagged check(s): {sorted(src_issues)})")
    return problems


def run(sqlite_path: str, uri: str, mode: str = "migrate", confirm_database: str | None = None, out: Callable = print, batch: int = 500,
        force_discard_new_data: bool = False, _crash_after_rows: int | None = None) -> int:
    """mode: migrate | dry-run | resume | verify | rollback"""
    try:
        src = _open_source(sqlite_path)
        fp_before = source_fingerprint(src)
        db = mongo_sql.database(uri)
        existing = _existing_collections(db)
        counts = _target_counts(db, existing)
        marker = db["_meta"].find_one({"_id": "migration"}) if "_meta" in existing else None
        dbname = mongo_sql._dbname(uri)
        out(f"source rows: {sum(v['rows'] for v in fp_before.values())}; target database '{dbname}' holds {sum(counts.values())} application rows; marker: {marker and marker.get('state')}")
        if mode == "dry-run":
            if marker is None and any(counts.values()):
                raise Refused(f"target is not empty and has no migration marker: {{{', '.join(f'{k}: {v}' for k, v in counts.items() if v)}}}")
            if marker and marker.get("state") == "complete":
                raise Refused("a completed migration already exists in the target")
            if marker and marker.get("fingerprint") != fp_before:
                raise Refused("an in-progress migration from a DIFFERENT source exists in the target")
            for t in ORDER:
                out(f"  would copy {t:16s} {fp_before[t]['rows']:8d} rows" + (f" (target already has {counts[t]})" if counts[t] else ""))
            out("RESULT: dry run only; nothing was written (no collections, indexes or metadata)")
            return 0
        if mode == "verify":
            if not marker:
                raise Refused("no migration marker in the target")
            p = verify(src, uri, out)
            out("RESULT: " + ("target matches source" if not p else f"{p} problem(s)"))
            return 1 if p else 0
        if mode in ("rollback", "rollback-plan"):
            if mode == "rollback" and confirm_database != dbname:
                raise Refused(f"--confirm-database must equal the target database name '{dbname}'")
            if not marker:
                raise Refused("no migration marker: refusing to delete data this tool did not create")
            state = marker.get("state")
            out(f"TARGET: {_safe_target(uri)}; marker state '{state}'; source file {sqlite_path}")
            # (2) the SQLite source must still be exactly what was migrated; otherwise the two sides have diverged
            src_changed = [t for t in ORDER if (marker.get("fingerprint") or {}).get(t) != fp_before[t]]
            # (1)(3) exact row-level comparison of everything in MongoDB against the source
            plan = {t: table_diff(src, db, t, existing) for t in ORDER}
            # rows missing from the target are only a change once the migration was complete (an interrupted or half-rolled-back copy lacks rows by design)
            missing_is_change = state == "complete"
            changes = {t: {"inserted": len(p["inserted"]), "updated": len(p["updated"]), "deleted": len(p["missing"]) if missing_is_change else 0}
                       for t, p in plan.items()}
            changes = {t: c for t, c in changes.items() if any(c.values())}
            will_delete = sum(len(p["same"]) + len(p["updated"]) + len(p["inserted"]) for p in plan.values())
            out(f"rollback would delete {will_delete} documents from the {len(ORDER)} application collections (and their id counters + the migration marker); nothing else")
            if src_changed:
                out(f"  SQLITE SOURCE DIFFERS from the migration marker in: {src_changed}")
            for t, c in changes.items():
                out(f"  CHANGED AFTER MIGRATION  {t}: {c['inserted']} inserted, {c['updated']} updated, {c['deleted']} deleted")
            dirty = bool(changes) or bool(src_changed)
            if mode == "rollback-plan":
                out("RESULT: plan only; nothing was written. " + ("Rollback would be REFUSED without --force-discard-new-data." if dirty else "Rollback is clean."))
                return 0
            if dirty and not force_discard_new_data:
                raise Refused("MongoDB and/or the SQLite source changed after the migration; rollback would destroy data that exists nowhere else. Review the list above. "
                              "Re-run with --force-discard-new-data only if you accept losing exactly those changes")
            if dirty:
                lost = sum(c["inserted"] + c["updated"] for c in changes.values())
                out(f"WARNING --force-discard-new-data: {lost} document(s) written or modified in MongoDB after cutover will be DESTROYED"
                    f" ({sum(c['inserted'] for c in changes.values())} inserted, {sum(c['updated'] for c in changes.values())} updated; "
                    f"{sum(c['deleted'] for c in changes.values())} deletions are simply not restored). "
                    + (f"The SQLite source ALSO differs from the migration in {src_changed}; SQLite is not modified." if src_changed else "SQLite is not modified."))
            # mark first, so a crash mid-way is recoverable by simply re-running --rollback (missing rows are then expected)
            db["_meta"].update_one({"_id": "migration"}, {"$set": {"state": "rolling_back"}})
            deleted = 0
            for t in ORDER:
                ids = plan[t]["same"] + plan[t]["updated"] + plan[t]["inserted"]
                for i in range(0, len(ids), 1000):
                    deleted += db[t].delete_many({"_id": {"$in": ids[i:i + 1000]}}).deleted_count
            left = {t: db[t].count_documents({}) for t in ORDER if t in existing}
            left = {t: n for t, n in left.items() if n}
            if left:
                out(f"RESULT: {deleted} deleted, but documents were written during the rollback and were NOT deleted: {left}. Stop the application and re-run --rollback.")
                return 1
            db["_counters"].delete_many({"_id": {"$in": ORDER}})
            db["_meta"].delete_many({"_id": "migration"})
            out(f"RESULT: {deleted} migrated document(s) removed from the target; other collections untouched; the SQLite file was never modified and remains the database of record")
            return 0
        # ---- migrate / resume
        if confirm_database != dbname:
            raise Refused(f"--confirm-database must equal the target database name '{dbname}' (this guards against the wrong cluster/database)")
        if marker is None and any(counts.values()):
            raise Refused(f"target is not empty and has no migration marker (unrelated data?): {{{', '.join(f'{k}: {v}' for k, v in counts.items() if v)}}}")
        if marker and marker.get("state") == "complete":
            raise Refused("migration already complete; use --verify-only, or --rollback first")
        if marker and mode != "resume":
            raise Refused("an interrupted migration exists in the target; re-run with --resume (same source) or --rollback")
        if marker and marker.get("fingerprint") != fp_before:
            raise Refused("the interrupted migration was made from a DIFFERENT source state; refusing to continue (use --rollback)")
        if mode == "resume" and not marker:
            raise Refused("nothing to resume (no marker)")
        mongo_sql.migrate(uri)  # collections + indexes + schema version
        db["_meta"].update_one({"_id": "migration"}, {"$set": {"state": "in_progress", "fingerprint": fp_before, "started_at": int(time.time())}}, upsert=True)
        copied = 0
        for t in ORDER:
            cols = list(TABLES[t]["cols"])
            have: dict = {}
            if mode == "resume":
                for d in db[t].find({}, {c: 1 for c in cols} | {"_rowid": 1, "_id": 0}):
                    have[d["_rowid"]] = [d["_rowid"]] + [d.get(c) for c in cols]
            todo: list = []
            n_skip = n_new = maxid = 0
            for row in _src_rows(src, t):
                rid = row[0]
                maxid = max(maxid, rid)
                if rid in have:
                    if have[rid] != row:
                        raise Refused(f"{t} rowid {rid}: already present in the target but DIFFERENT; refusing to overwrite")
                    n_skip += 1
                    continue
                todo.append({"_rowid": rid, **dict(zip(cols, row[1:]))})
                n_new += 1
                if len(todo) >= batch:
                    db[t].insert_many(todo, ordered=False)
                    copied += len(todo)
                    todo = []
                    if _crash_after_rows is not None and copied >= _crash_after_rows:
                        raise RuntimeError("simulated crash")
            if todo:
                db[t].insert_many(todo, ordered=False)
                copied += len(todo)
                if _crash_after_rows is not None and copied >= _crash_after_rows:
                    raise RuntimeError("simulated crash")
            cur = (db["_counters"].find_one({"_id": t}) or {}).get("n", 0)
            db["_counters"].update_one({"_id": t}, {"$set": {"n": max(int(cur), maxid)}}, upsert=True)
            out(f"{t:16s} {n_new:8d} copied, {n_skip:8d} already present")
        fp_after = source_fingerprint(src)
        if fp_after != fp_before:
            raise SourceChanged("the SQLite source changed while it was being migrated (stop the application before migrating)")
        p = verify(src, uri, out)
        if p:
            out(f"RESULT: {p} problem(s); marker left in_progress; fix, then --resume or --rollback")
            return 1
        db["_meta"].update_one({"_id": "migration"}, {"$set": {"state": "complete", "finished_at": int(time.time())}})
        out("RESULT: migration complete and verified")
        return 0
    except Refused as e:
        out(f"REFUSED: {e}")
        return 2
    except SourceChanged as e:
        out(f"FAILED: {e}")
        return 3


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sqlite", required=True)
    ap.add_argument("--mongo", default=os.environ.get("MONGODB_URI", ""))
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--resume", action="store_true")
    g.add_argument("--verify-only", action="store_true")
    g.add_argument("--rollback", action="store_true")
    g.add_argument("--rollback-plan", action="store_true", help="show exactly what --rollback would delete and whether it would be refused; writes nothing")
    ap.add_argument("--confirm-database", default=None)
    ap.add_argument("--force-discard-new-data", action="store_true")
    a = ap.parse_args()
    if not a.mongo:
        sys.exit("--mongo or MONGODB_URI required")
    mode = "dry-run" if a.dry_run else "resume" if a.resume else "verify" if a.verify_only else "rollback" if a.rollback else "rollback-plan" if a.rollback_plan else "migrate"
    sys.exit(run(a.sqlite, a.mongo, mode, a.confirm_database, force_discard_new_data=a.force_discard_new_data))
