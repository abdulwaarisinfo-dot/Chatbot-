"""Backend-neutral data-integrity checks (SQLite or MongoDB; uses only the portable SQL dialect).
Used by tools/sqlite_to_mongo.py (post-migration) and tests. Orphans can appear on MongoDB because it has no foreign keys:
a user deletion racing an insert for that user leaves child rows behind, and this finds them."""
from __future__ import annotations

from typing import Any, cast

from .mongo_schema import TABLES

PAGE = 2000
_IN = 500


def _pages(c: Any, table: str, cols: list[str], where: str = "", args: tuple = (), page: int = PAGE):
    """Keyset pagination over rowid: memory is O(page), never O(table). Yields lists of rows (rowid first)."""
    last = 0
    while True:
        rows = c.execute(f"SELECT rowid, {', '.join(cols)} FROM {table} WHERE rowid>?{(' AND ' + where) if where else ''} ORDER BY rowid LIMIT ?",
                         (last, *args, page)).fetchall()
        if not rows:
            return
        yield rows
        last = rows[-1][0]


def _expand(sql: str, n: int) -> str:
    """Turns the single placeholder list `(?)` of a constant SQL string into n placeholders (keeps statements greppable and checkable as literals)."""
    return sql.replace("(?)", "(" + ",".join("?" * n) + ")")


def _existing(c: Any, table: str, col: str, keys: list) -> set:
    found: set = set()
    for i in range(0, len(keys), _IN):
        part = keys[i:i + _IN]
        found |= {r[0] for r in c.execute(f"SELECT {col} FROM {table} WHERE {col} IN ({','.join('?' * len(part))})", part)}
    return found


def check(c: Any, stale_after_s: int = 1800, now: int | None = None, page: int = PAGE) -> dict[str, list]:
    """Returns {check_name: [offending ids...]}; an empty dict means clean. Streams in pages (children are read BEFORE their parents are looked up),
    so memory is bounded by `page`, not by table size, and a parent created during the scan cannot make a live child look orphaned."""
    import time
    now = int(time.time()) if now is None else now
    out: dict[str, list] = {}
    for t, meta in dict(TABLES).items():
        for fk in cast(Any, meta)["fks"]:
            orphans: list = []
            for rows in _pages(c, t, [fk["col"]], page=page):
                kids = list({r[1] for r in rows if r[1] is not None})
                alive = _existing(c, fk["parent"], fk["pcol"], kids)
                orphans += [k for k in kids if k not in alive and k not in orphans]
                if len(orphans) >= 50:
                    break
            if orphans:
                out[f"orphan:{t}.{fk['col']}->{fk['parent']}"] = orphans[:50]
    no_match: list = []
    too_big: list = []
    for rows in _pages(c, "ledger", ["request_id", "user_id", "amount"], "kind='refund'", page=page):
        ids = [r[1] for r in rows]
        res: dict = {}
        for i in range(0, len(ids), _IN):
            part = ids[i:i + _IN]
            for r in c.execute(_expand("SELECT request_id, user_id, amount FROM ledger WHERE kind='reserve' AND request_id IN (?)", len(part)), part):
                res[r["request_id"]] = r
        for r in rows:
            rv = res.get(r[1])
            if rv is None or rv["user_id"] != r[2]:
                no_match.append(r[1])
            elif r[3] > -rv["amount"]:
                too_big.append(r[1])
    if no_match:
        out["refund_without_matching_reserve"] = no_match[:50]
    if too_big:
        out["refund_exceeds_reserve"] = too_big[:50]
    pend = [r[0] for r in c.execute("SELECT request_id FROM ledger WHERE kind='reserve' AND status='pending' AND created_at<? ORDER BY created_at LIMIT 500", (now - stale_after_s,))]
    if pend:
        refunded = {r[0] for i in range(0, len(pend), _IN) for r in c.execute(
            _expand("SELECT request_id FROM ledger WHERE kind='refund' AND request_id IN (?)", len(pend[i:i + _IN])), pend[i:i + _IN])}
        stale = [rid for rid in pend if rid not in refunded]
        if stale:
            out["stale_pending_reserve"] = stale[:50]
    neg = [r[0] for r in c.execute("SELECT id FROM users WHERE credits<0 LIMIT 50")]
    if neg:
        out["negative_balance"] = neg[:50]
    return out


def reconcile_balances(c: Any, page: int = 500, limit: int = 50) -> list[dict]:
    """Per-user: users.credits must equal SUM(ledger.amount). Every credit movement (signup/verify grant, plan grant, reserve, refund, admin
    adjustment, period expiry/reset, reversal) writes a ledger row in the same transaction, so a mismatch means a lost or forged movement.
    Pages over users, one indexed SUM per user: memory O(page). Returns up to `limit` {user_id, balance, ledger_sum}."""
    bad: list[dict] = []
    for rows in _pages(c, "users", ["id", "credits"], page=page):
        for r in rows:
            total = c.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE user_id=?", (r[1],)).fetchone()[0]
            if total != r[2]:
                bad.append({"user_id": r[1], "balance": r[2], "ledger_sum": total})
                if len(bad) >= limit:
                    return bad
    return bad


def reconcile_page(c: Any, after: int, page: int) -> tuple[list[tuple[str, int, int]], int | None, int]:
    """One bounded, read-only slice of the balance check, resumable from the `after` cursor (users.rowid).
    Returns (suspects [(user_id, balance, ledger_sum)], next_cursor or None when the end was reached, users scanned). Never writes."""
    rows = c.execute("SELECT rowid, id, credits FROM users WHERE rowid>? ORDER BY rowid LIMIT ?", (after, page)).fetchall()
    suspects = []
    for r in rows:
        total = c.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE user_id=?", (r[1],)).fetchone()[0]
        if total != r[2]:
            suspects.append((r[1], r[2], total))
    return suspects, (rows[-1][0] if len(rows) == page else None), len(rows)


def confirm_mismatch(path: str, user_id: str, tries: int = 3, pause_s: float = 0.15) -> tuple[int, int] | None:
    """A suspect from reconcile_page can be read skew (the balance and the ledger are read by two statements while a transaction commits between them).
    Re-read both a few times: only a difference that persists is reported. Returns (balance, ledger_sum) when confirmed, else None. Read-only.
    Blocks (sleeps): call from a worker thread, as the maintenance loop does."""
    import time

    from . import db
    for i in range(tries):
        with db.read(path) as c:
            row = c.execute("SELECT credits FROM users WHERE id=?", (user_id,)).fetchone()
            if row is None:
                return None  # account deleted meanwhile
            total = c.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE user_id=?", (user_id,)).fetchone()[0]
        if total == row[0]:
            return None
        if i < tries - 1:
            time.sleep(pause_s)
    return row[0], total


def _children(parent: str):
    return [(t, fk) for t, m in TABLES.items() for fk in cast(Any, m)["fks"] if fk["parent"] == parent]


def purge_children(path: str, parent: str, key: Any) -> int:
    """Second pass after a parent row was deleted. MongoDB has no foreign keys, so a child inserted by a transaction that overlapped the
    parent's deletion can survive the first cascade (which saw only its own snapshot). Run this AFTER the deleting transaction committed:
    it removes (CASCADE) or detaches (SET NULL) every remaining child of the deleted key, as autocommit statements, and is idempotent.
    Never touches rows whose parent still exists. Returns the number of rows removed or detached."""
    from . import db
    c = db.connect(path)
    if c.execute(f"SELECT 1 FROM {parent} WHERE {_pk(parent)}=?", (key,)).fetchone():
        return 0  # parent exists again / was never deleted: nothing is an orphan
    n = 0
    for t, fk in _children(parent):
        if fk["on_delete"] == "CASCADE":
            n += c.execute(f"DELETE FROM {t} WHERE {fk['col']}=?", (key,)).rowcount
        elif fk["on_delete"] == "SET NULL":
            n += c.execute(f"UPDATE {t} SET {fk['col']}=NULL WHERE {fk['col']}=?", (key,)).rowcount
    return n


def _pk(parent: str) -> str:
    return next(fk["pcol"] for _, fk in _children(parent))


class SweepAborted(Exception):
    """The sweep refused to delete because the result looks systemic (parent collection empty or a large share of children orphaned): that pattern means a
    wrong/empty database, a failed read or data loss, not ordinary races. Nothing was deleted for the aborted key. Needs a human (CLI --force)."""


def sweep_orphans(path: str, rounds: int = 5, chunk: int = 500, max_orphan_fraction: float = 0.2, min_guard: int = 50, force: bool = False,
                  page: int = PAGE, max_collect: int = 5000) -> dict[str, int]:
    """Repair pass for every foreign key (cron / maintenance loop / `python -m app.cli sweep-orphans`). Race-safe: each page of CHILD keys is read first
    and only then are the parents looked up, and a parent is created no later than its first child, so a parent appearing mid-scan can never make a live
    row look orphaned. Memory is O(page + orphans). Two phases per key: scan everything (read-only), apply the guards, only then delete/detach.
    Guards (bypassed only by force=True): abort when ALL of >= min_guard child rows have no parent (empty parent collection / wrong database), when
    more than max_orphan_fraction of the scanned rows are orphans, or when more than max_collect orphan keys exist (systemic, not a race)."""
    from . import db
    c = db.connect(path)
    fixed: dict[str, int] = {}
    for _ in range(rounds):
        changed = 0
        for t, m in TABLES.items():
            for fk in cast(Any, m)["fks"]:
                gone: set = set()
                scanned = orphan_rows = alive_rows = 0
                for rows in _pages(c, t, [fk["col"]], page=page):
                    present = [r[1] for r in rows if r[1] is not None]
                    scanned += len(present)
                    alive = _existing(c, fk["parent"], fk["pcol"], list(set(present)))
                    alive_rows += sum(1 for k in present if k in alive)
                    bad = [k for k in present if k not in alive]
                    orphan_rows += len(bad)
                    gone.update(bad)
                    if len(gone) > max_collect and not force:
                        raise SweepAborted(f"{t}.{fk['col']}: more than {max_collect} orphan keys; refusing to delete (systemic problem, not a race)")
                if not gone:
                    continue
                if not force:
                    if alive_rows == 0 and scanned >= min_guard:
                        raise SweepAborted(f"{t}.{fk['col']}: no parent in {fk['parent']} matches ANY of {scanned} child rows (empty parent collection or wrong database?)")
                    if orphan_rows > max(min_guard, int(max_orphan_fraction * scanned)):
                        raise SweepAborted(f"{t}.{fk['col']}: {orphan_rows} of {scanned} child rows have no parent (>{int(max_orphan_fraction * 100)}%); refusing to delete")
                keys = sorted(gone, key=str)
                for i in range(0, len(keys), chunk):
                    part = keys[i:i + chunk]
                    if fk["on_delete"] == "CASCADE":
                        n = c.execute(_expand(f"DELETE FROM {t} WHERE {fk['col']} IN (?)", len(part)), part).rowcount
                    else:
                        n = c.execute(_expand(f"UPDATE {t} SET {fk['col']}=NULL WHERE {fk['col']} IN (?)", len(part)), part).rowcount
                    changed += n
                    fixed[f"{t}.{fk['col']}"] = fixed.get(f"{t}.{fk['col']}", 0) + n
        if not changed:
            break
    return fixed
