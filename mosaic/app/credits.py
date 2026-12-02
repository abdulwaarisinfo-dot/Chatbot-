"""Credit accounting. All validation and deduction happen here, server-side, atomically.

Model: reserve-then-refund. A request reserves its full flat cost up front with a single
guarded UPDATE (credits >= cost). If the request fails, a refund row is written. Both rows
are keyed by (request_id, kind) UNIQUE, so replays/retries cannot double charge or double refund.
"""
from __future__ import annotations

import sqlite3

from . import db


class InsufficientCredits(Exception):
    pass


def reserve(path: str, user_id: str, request_id: str, cost: int, model: str) -> int:
    """Atomically deduct `cost`. Returns new balance. Raises InsufficientCredits."""
    if cost < 0:
        raise ValueError("negative cost")

    def body(c):
        if c.execute("SELECT 1 FROM ledger WHERE request_id=? AND kind='reserve'", (request_id,)).fetchone():
            raise ValueError("duplicate request_id")  # same request never charged twice
        try:
            c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,model,status,created_at) VALUES (?,?,?,?,?,?,?)",
                      (user_id, request_id, "reserve", -cost, model, "pending", db.now()))
        except sqlite3.IntegrityError:
            raise ValueError("duplicate request_id")
        cur = c.execute("UPDATE users SET credits = credits - ? WHERE id=? AND credits >= ? AND disabled=0",
                        (cost, user_id, cost))
        if cur.rowcount != 1:
            raise InsufficientCredits()
        return c.execute("SELECT credits FROM users WHERE id=?", (user_id,)).fetchone()[0]
    return db.run_tx(path, body)


def refund(path: str, user_id: str, request_id: str, reason: str) -> bool:
    """Idempotent refund of a prior reserve. Returns True if a refund was applied now."""
    def body(c):
        row = c.execute("SELECT amount, model FROM ledger WHERE request_id=? AND kind='reserve' AND user_id=?",
                        (request_id, user_id)).fetchone()
        if not row:
            return False
        if c.execute("SELECT 1 FROM ledger WHERE request_id=? AND kind='refund'", (request_id,)).fetchone():
            c.execute("UPDATE ledger SET status='refunded' WHERE request_id=? AND kind='reserve' AND status='pending'", (request_id,))  # heals rows refunded before this marker existed
            return False
        try:
            c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,model,status,note,created_at) VALUES (?,?,?,?,?,?,?,?)",
                      (user_id, request_id, "refund", -row["amount"], row["model"], "refunded", reason[:200], db.now()))
        except sqlite3.IntegrityError:
            return False
        c.execute("UPDATE users SET credits = credits + ? WHERE id=?", (-row["amount"], user_id))
        c.execute("UPDATE ledger SET status='refunded' WHERE request_id=? AND kind='reserve' AND status='pending'", (request_id,))  # leaves the reaper's index range
        return True
    return db.run_tx(path, body)


def settle_to(path: str, user_id: str, request_id: str, final: int) -> int:
    """Usage-based true-up: the reservation was an upper bound; keep only `final` credits and refund the rest.
    Idempotent (the refund row is UNIQUE per request) and can never charge more than was reserved.
    Returns the credits actually kept."""
    def body(c):
        row = c.execute("SELECT amount, model, status FROM ledger WHERE request_id=? AND kind='reserve' AND user_id=?", (request_id, user_id)).fetchone()
        if not row:
            return 0
        reserved = -row["amount"]
        prior = c.execute("SELECT amount FROM ledger WHERE request_id=? AND kind='refund' AND user_id=?", (request_id, user_id)).fetchone()
        if prior:  # already settled or refunded: the first outcome stands, whatever this call asks for
            return reserved - prior["amount"]
        if row["status"] == "complete":  # settled in full earlier (no refund row): that outcome stands too
            return reserved
        fin = max(0, min(int(final), reserved))
        back = reserved - fin
        if back > 0:
            try:
                c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,model,status,note,created_at) VALUES (?,?,?,?,?,?,?,?)",
                          (user_id, request_id, "refund", back, row["model"], "refunded", f"usage true-up: kept {fin} of {reserved}", db.now()))
                c.execute("UPDATE users SET credits = credits + ? WHERE id=?", (back, user_id))
            except sqlite3.IntegrityError:
                return reserved - c.execute("SELECT amount FROM ledger WHERE request_id=? AND kind='refund'", (request_id,)).fetchone()[0]
        c.execute("UPDATE ledger SET status='complete' WHERE request_id=? AND kind='reserve'", (request_id,))
        return fin
    return db.run_tx(path, body)


def settle(path: str, request_id: str) -> None:
    db.run_tx(path, lambda c: c.execute("UPDATE ledger SET status='complete' WHERE request_id=? AND kind='reserve'", (request_id,)))


def grant(path: str, user_id: str, request_id: str, amount: int, kind: str, note: str) -> bool:
    """Idempotent credit grant (plan renewal, admin adjustment). A negative amount is clamped so the balance never goes below zero, and the LEDGER
    records the amount actually applied (with the shortfall in the note), so SUM(ledger.amount) always equals the balance."""
    def body(c):
        if c.execute("SELECT 1 FROM ledger WHERE request_id=? AND kind=?", (request_id, kind)).fetchone():
            return False
        applied, note_ = amount, note
        if amount < 0:
            row = c.execute("SELECT credits FROM users WHERE id=?", (user_id,)).fetchone()
            if not row:
                return False
            applied = max(amount, -int(row["credits"]))
            if applied != amount:
                note_ = f"{note} [clamped: requested {amount}, applied {applied}]"
        try:
            c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,status,note,created_at) VALUES (?,?,?,?,?,?,?)",
                      (user_id, request_id, kind, applied, "complete", note_[:200], db.now()))
        except sqlite3.IntegrityError:
            return False
        c.execute("UPDATE users SET credits = credits + ? WHERE id=?", (applied, user_id))
        return True
    return db.run_tx(path, body)


def refresh_period(path: str, user: dict, plans: dict) -> None:
    """Monthly allowance reset (non-rollover). Idempotent via request_id derived from the period."""
    period = 30 * 86400
    t = db.now()
    if t < user["credits_period_start"] + period:
        return
    plan = plans.get(user["plan"], plans["free"])
    rid = f"period:{user['id']}:{user['credits_period_start'] + period}"

    def body(c):
        if c.execute("SELECT 1 FROM ledger WHERE request_id=? AND kind='period_reset'", (rid,)).fetchone():
            return
        row = c.execute("SELECT credits FROM users WHERE id=?", (user["id"],)).fetchone()
        if not row:
            return
        try:
            # Non-rollover: the unused balance expires. It gets its own ledger row so SUM(ledger.amount) stays equal to the balance.
            if row["credits"] > 0:
                c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,status,note,created_at) VALUES (?,?,?,?,?,?,?)",
                          (user["id"], rid, "period_expire", -int(row["credits"]), "complete", f"unused credits expired at period end ({user['plan']})", t))
            c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,status,note,created_at) VALUES (?,?,?,?,?,?,?)",
                      (user["id"], rid, "period_reset", plan["monthly_credits"], "complete", user["plan"], t))
        except sqlite3.IntegrityError:
            return
        c.execute("UPDATE users SET credits=?, credits_period_start=? WHERE id=?", (plan["monthly_credits"], t, user["id"]))
    db.run_tx(path, body)


def reap_stale_reserves(path: str, max_age_s: int = 1800, batch: int = 500, max_batches: int = 200) -> int:
    """Refund reservations still 'pending' after max_age_s (process killed mid-request, so finalize never ran).
    Reads only genuinely pending rows through the ledger(kind,status,created_at) index, oldest first, in bounded batches (never every refund ever
    made). Every row it touches leaves the pending range (refunded now, or already refunded and healed), so the loop always makes progress.
    refund() is idempotent and re-checks inside its own transaction. Returns how many were refunded now."""
    cutoff = db.now() - max_age_s
    n = 0
    for _ in range(max_batches):
        with db.read(path) as c:
            pending = [(r["user_id"], r["request_id"]) for r in c.execute(
                "SELECT user_id, request_id FROM ledger WHERE kind='reserve' AND status='pending' AND created_at<? ORDER BY created_at LIMIT ?", (cutoff, batch))]
        if not pending:
            break
        for uid, rid in pending:
            if refund(path, uid, rid, "stale reservation reaped"):
                n += 1
    return n
