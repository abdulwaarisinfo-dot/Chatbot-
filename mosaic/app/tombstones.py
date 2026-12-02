"""Deferred deletion of uploaded objects. The database row (or the whole account) and its tombstone commit in ONE transaction; objects are then deleted
best-effort immediately and, whatever happens, again by the maintenance job until the storage backend confirms. So an object can be late, never forgotten
and never unreachable by key. Until it is deleted the object still physically exists (eventual deletion: never described as immediate).
Deleting an object that is already gone must succeed (LocalStorage and S3 both do). A failure keeps the tombstone, counts the attempt and records a
short error class (no key, no path, no credentials)."""
from __future__ import annotations

import time
from typing import Any

from . import db

STALL_AFTER_S = 3600     # oldest pending tombstone older than this: alert
STALL_ATTEMPTS = 5       # any tombstone retried this often: alert


def add(c: Any, keys: list[str], reason: str) -> None:
    """Inside the caller's transaction."""
    for k in keys:
        c.execute("INSERT OR IGNORE INTO storage_tombstones(storage_key,reason,created_at) VALUES (?,?,?)", (k, reason, db.now()))


def process(path: str, storage: Any, limit: int = 200, keys: list[str] | None = None) -> dict:
    """Delete up to `limit` pending objects (or exactly `keys`). Returns {"deleted": n, "failed": n}. Bounded; safe to run concurrently in several processes
    (deleting twice is harmless); a tombstone is removed only after the backend call returned."""
    with db.read(path) as c:
        if keys is None:
            todo = [(r[0], r[1]) for r in c.execute("SELECT storage_key, attempts FROM storage_tombstones ORDER BY created_at LIMIT ?", (limit,)).fetchall()]
        else:
            todo = [(k, 0) for k in keys[:limit]]
    deleted = failed = 0
    for key, _attempts in todo:
        try:
            storage.delete(key)
        except Exception as e:  # any backend failure: keep the tombstone, try again later
            failed += 1
            err = type(e).__name__[:60]
            db.run_tx(path, lambda c, key=key, err=err: c.execute("UPDATE storage_tombstones SET attempts=attempts+1, last_error=? WHERE storage_key=?", (err, key)))
            continue
        deleted += 1
        db.run_tx(path, lambda c, key=key: c.execute("DELETE FROM storage_tombstones WHERE storage_key=?", (key,)))
    return {"deleted": deleted, "failed": failed}


def stats(path: str) -> dict:
    with db.read(path) as c:
        pending = c.execute("SELECT COUNT(*) FROM storage_tombstones").fetchone()[0]
        old = c.execute("SELECT created_at FROM storage_tombstones ORDER BY created_at LIMIT 1").fetchone()
        stuck = c.execute("SELECT COUNT(*) FROM storage_tombstones WHERE attempts>=?", (STALL_ATTEMPTS,)).fetchone()[0]
    age = max(0, int(time.time()) - int(old[0])) if old else 0
    return {"pending": pending, "oldest_age_s": age, "stuck": stuck, "stalled": bool(pending and (age > STALL_AFTER_S or stuck))}
