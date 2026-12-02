"""SQLite access. One short-lived connection per unit of work; WAL + busy timeout.
All money-like mutations run inside explicit transactions."""
from __future__ import annotations

import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import mongo_sql

SCHEMA = Path(__file__).with_name("schema.sql")
IntegrityError = sqlite3.IntegrityError
TxExhausted = mongo_sql.TxExhausted
CommitUnknown = mongo_sql.CommitUnknown


def new_id() -> str:
    return uuid.uuid4().hex


def now() -> int:
    return int(time.time())


def sqlite_connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)  # autocommit; we BEGIN explicitly
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    sync = os.environ.get("SQLITE_SYNCHRONOUS", "FULL").upper()
    conn.execute(f"PRAGMA synchronous={sync if sync in ('FULL', 'NORMAL') else 'FULL'}")  # NORMAL is safe against corruption in WAL mode but may lose the last commits on power loss
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def _m1_email_tokens(conn: sqlite3.Connection) -> None:
    """Additive only: new table + nullable column. Never drops or rewrites existing data."""
    conn.execute("""CREATE TABLE IF NOT EXISTS email_tokens (
        token_hash TEXT PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        purpose TEXT NOT NULL CHECK (purpose IN ('verify')),
        expires_at INTEGER NOT NULL,
        used INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_email_tokens_user ON email_tokens(user_id, purpose)")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    if "email_canonical" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN email_canonical TEXT")
    from .security import canonical_email
    seen = {r[0] for r in conn.execute("SELECT email_canonical FROM users WHERE email_canonical IS NOT NULL")}
    for r in conn.execute("SELECT id,email FROM users WHERE email_canonical IS NULL ORDER BY created_at").fetchall():
        c = canonical_email(r["email"])
        if c not in seen:  # on a collision the later account keeps NULL rather than failing the migration
            seen.add(c)
            conn.execute("UPDATE users SET email_canonical=? WHERE id=?", (c, r["id"]))
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_canonical ON users(email_canonical)")


def _m2_archive(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(conversations)")}
    if "archived" not in cols:
        conn.execute("ALTER TABLE conversations ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")


def _m3_costs(conn: sqlite3.Connection) -> None:
    """Per-call cost ledger + cost columns on usage_events. Additive only; old rows keep NULLs (unknown, not zero)."""
    conn.execute("""CREATE TABLE IF NOT EXISTS provider_calls (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        request_id TEXT NOT NULL,
        attempt INTEGER NOT NULL,
        user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        model TEXT NOT NULL,
        provider TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('ok','partial','failed','cancelled','timeout')),
        error_code TEXT,
        input_tokens INTEGER, cached_tokens INTEGER, output_tokens INTEGER, reasoning_tokens INTEGER,
        cost_micros INTEGER NOT NULL DEFAULT 0,
        cost_estimated INTEGER NOT NULL DEFAULT 0,
        pricing_version TEXT, price_tier TEXT, peak INTEGER NOT NULL DEFAULT 0,
        latency_ms INTEGER,
        created_at INTEGER NOT NULL,
        UNIQUE (request_id, attempt))""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_calls_created ON provider_calls(created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_calls_user ON provider_calls(user_id, created_at)")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(usage_events)")}
    for name, ddl in (("cached_tokens", "INTEGER"), ("reasoning_tokens", "INTEGER"), ("cost_micros", "INTEGER"),
                      ("api_calls", "INTEGER"), ("cost_estimated", "INTEGER")):
        if name not in cols:
            conn.execute(f"ALTER TABLE usage_events ADD COLUMN {name} {ddl}")


def _m5_cache_writes(conn: sqlite3.Connection) -> None:
    """Prompt-cache WRITE tokens (billed above the plain input rate) get their own column. Additive; old rows stay NULL = unknown."""
    for table in ("provider_calls", "usage_events"):
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if "cache_write_tokens" not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN cache_write_tokens INTEGER")


def _m4_plan_source(conn: sqlite3.Connection) -> None:
    """Who granted the current plan: 'payment' (verified webhook), 'admin' (complimentary), NULL (free/unknown).
    Lets the finance report count paying subscribers separately from comps. Additive; existing rows stay NULL."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    if "plan_source" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN plan_source TEXT")


def _m6_overrun_tracking(conn: sqlite3.Connection) -> None:
    """Credit-safety columns: what was reserved, what the real cost would have charged, what we could not recover
    (uncovered_micros), and our pre-call input estimate (to calibrate the estimator). Additive; old rows stay NULL."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(usage_events)")}
    for name in ("credits_reserved", "credits_needed", "uncovered_micros", "est_input_tokens"):
        if name not in cols:
            conn.execute(f"ALTER TABLE usage_events ADD COLUMN {name} INTEGER")


def _m7_prompt_cache_pref(conn: sqlite3.Connection) -> None:
    """Per-user opt-out of provider prompt caching (1 = allowed, the previous behaviour). Additive."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    if "prompt_cache" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN prompt_cache INTEGER NOT NULL DEFAULT 1")


def _m8_admin_mfa(conn: sqlite3.Connection) -> None:
    """TOTP second factor for administrators. enabled=0 while enrolment is pending. Additive; nobody is required to enrol by this migration."""
    conn.execute("CREATE TABLE IF NOT EXISTS admin_mfa (user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, secret_enc TEXT NOT NULL, "
                 "enabled INTEGER NOT NULL DEFAULT 0, recovery_hashes TEXT NOT NULL DEFAULT '[]', last_counter INTEGER NOT NULL DEFAULT -1, created_at INTEGER NOT NULL)")


LEDGER_DDL = """CREATE TABLE ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  request_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('reserve','refund','grant','admin_adjust','period_reset','period_expire','reversal')),
  amount INTEGER NOT NULL,
  model TEXT,
  status TEXT,
  note TEXT,
  created_at INTEGER NOT NULL,
  UNIQUE (request_id, kind)
)"""


def _m9_ledger_kinds(conn: sqlite3.Connection) -> None:
    """New ledger kinds so every credit movement has its own row: 'period_expire' (unused allowance expiring at the monthly reset) and 'reversal'
    (credits clawed back after a refund/chargeback). SQLite cannot alter a CHECK, so the table is rebuilt with all rows and ids preserved."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='ledger'").fetchone()
    if row is None or "period_expire" in row[0]:
        return
    conn.execute("ALTER TABLE ledger RENAME TO ledger_old")
    conn.execute("DROP INDEX IF EXISTS idx_ledger_user")
    conn.execute(LEDGER_DDL)
    conn.execute("INSERT INTO ledger(id,user_id,request_id,kind,amount,model,status,note,created_at) "
                 "SELECT id,user_id,request_id,kind,amount,model,status,note,created_at FROM ledger_old")
    conn.execute("DROP TABLE ledger_old")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_user ON ledger(user_id, id DESC)")


# (version, function). Append only. Each runs once, inside a transaction, tracked by PRAGMA user_version.
def _m10_storage_tombstones(conn: sqlite3.Connection) -> None:
    """Deferred-object-deletion table (see schema.sql). The baseline script creates it; this step only records that the database has it."""
    conn.execute("CREATE TABLE IF NOT EXISTS storage_tombstones (storage_key TEXT PRIMARY KEY, reason TEXT NOT NULL, created_at INTEGER NOT NULL, "
                 "attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tombstones_created ON storage_tombstones(created_at)")


def _m11_user_profiles(conn: sqlite3.Connection) -> None:
    """Profile data (name, Google account id) kept out of `users`. Additive; the baseline script creates it for fresh databases, this step adds it to existing ones."""
    conn.execute("CREATE TABLE IF NOT EXISTS user_profiles (user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, full_name TEXT, google_sub TEXT UNIQUE, "
                 "auth_provider TEXT NOT NULL DEFAULT 'password' CHECK (auth_provider IN ('password','google')), created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)")


MIGRATIONS = [(1, _m1_email_tokens), (2, _m2_archive), (3, _m3_costs), (4, _m4_plan_source), (5, _m5_cache_writes), (6, _m6_overrun_tracking), (7, _m7_prompt_cache_pref), (8, _m8_admin_mfa), (9, _m9_ledger_kinds), (10, _m10_storage_tombstones), (11, _m11_user_profiles)]


def _sqlite_migrate(path: str) -> None:
    conn = sqlite_connect(path)
    try:
        conn.executescript(SCHEMA.read_text())  # baseline: CREATE IF NOT EXISTS only
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        for version, fn in MIGRATIONS:
            if version > current:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    fn(conn)
                    conn.execute(f"PRAGMA user_version={int(version)}")
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
    finally:
        conn.close()


@contextmanager
def _sqlite_tx(path: str):
    """Write transaction. BEGIN IMMEDIATE takes the write lock up front, which is what
    makes check-then-update credit logic race-free on SQLite."""
    mongo_sql.guard_loop()
    conn = sqlite_connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


@contextmanager
def _sqlite_read(path: str):
    conn = sqlite_connect(path)
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------- backend dispatch
# `path` is either a SQLite file path (development/tests) or a MongoDB URI (production target).
def connect(path: str):
    return mongo_sql.connect(path) if mongo_sql.is_mongo_uri(path) else sqlite_connect(path)


def migrate(path: str) -> None:
    if mongo_sql.is_mongo_uri(path):
        mongo_sql.migrate(path)
    else:
        _sqlite_migrate(path)


def tx(path: str):
    return mongo_sql.tx(path) if mongo_sql.is_mongo_uri(path) else _sqlite_tx(path)


def attempts(path: str, maximum: int = 6):
    """Retrying form of tx():   for _a in db.attempts(p):\n    with _a as c: ...
    On MongoDB the with-body is re-run on a transient write conflict (nothing was committed), bounded and jittered; an unknown commit result is
    never re-run (CommitUnknown). The body must only read/write the database, using values fixed before the loop. SQLite runs it once."""
    if mongo_sql.is_mongo_uri(path):
        return mongo_sql.attempts(path, maximum)
    return iter([_sqlite_tx(path)])


async def athread(fn, *args, shield: bool = False, **kw):
    """Run a blocking database function in a worker thread so neither the query nor the retry back-off blocks the event loop.
    shield=True keeps the work from being abandoned when the request is cancelled (client disconnect / Stop): the thread cannot be
    interrupted anyway, and a ledger write whose result the caller never sees would otherwise be left for the reaper."""
    import asyncio
    if not shield:
        return await asyncio.to_thread(fn, *args, **kw)
    import anyio
    with anyio.CancelScope(shield=True):
        return await asyncio.to_thread(fn, *args, **kw)


async def atx(path: str, fn, attempts: int = 6, *, shield: bool = False):
    """Async form of run_tx: fn(conn) runs atomically in a worker thread, retried only on TransientTransactionError (bounded, jittered).
    An unknown commit result raises CommitUnknown and fn is never re-run. fn must only touch the database, using values fixed before the call."""
    return await athread(run_tx, path, fn, attempts, shield=shield)


def read(path: str):
    return mongo_sql.read(path) if mongo_sql.is_mongo_uri(path) else _sqlite_read(path)


def run_tx(path: str, fn, attempts: int = 8):
    """Run fn(conn) atomically. On MongoDB it is retried on transient transaction errors (write conflicts); fn must only write to the database."""
    if mongo_sql.is_mongo_uri(path):
        return mongo_sql.run_tx(path, fn, attempts)
    with _sqlite_tx(path) as c:
        return fn(c)
