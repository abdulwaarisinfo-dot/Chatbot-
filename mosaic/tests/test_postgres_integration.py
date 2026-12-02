"""REAL PostgreSQL integration (a throwaway local cluster started by the fixture; skipped if PostgreSQL binaries are unavailable).
Scope, stated plainly: this verifies deploy/schema_postgres.sql, constraints, transactions, concurrency semantics and cascade isolation
on an actual PostgreSQL 16 server. It does NOT run the application on PostgreSQL: app/db.py and the route SQL use sqlite3 directly
(`?` placeholders, INSERT OR IGNORE, PRAGMA), so there is no repository layer yet. See docs/MIGRATION_POSTGRES_STORAGE.md."""
import os
import pathlib
import shutil
import sqlite3
import subprocess
import tempfile
import threading

import pytest

from app import db

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCHEMA = ROOT / "deploy" / "schema_postgres.sql"
BIN = next((p for p in ("/usr/lib/postgresql/16/bin", "/usr/lib/postgresql/15/bin", "/usr/lib/postgresql/17/bin") if os.path.exists(p + "/initdb")), None)
pytestmark = pytest.mark.skipif(BIN is None or shutil.which("psql") is None, reason="PostgreSQL server binaries / psql not installed")
PORT = "55433"


def as_pg(cmd):
    return (["runuser", "-u", "postgres", "--"] if os.geteuid() == 0 else []) + cmd


@pytest.fixture(scope="module")
def pg():
    base = pathlib.Path(tempfile.mkdtemp(prefix="mosaic-pg-"))
    if os.geteuid() == 0:
        shutil.chown(base, "postgres")
    data = base / "data"
    subprocess.run(as_pg([f"{BIN}/initdb", "-D", str(data), "-A", "trust"]), check=True, capture_output=True)
    subprocess.run(as_pg([f"{BIN}/pg_ctl", "-D", str(data), "-o", f"-p {PORT} -k {base} -c listen_addresses=''", "-l", str(base / "log"), "-w", "start"]), check=True, capture_output=True)
    yield str(base)
    subprocess.run(as_pg([f"{BIN}/pg_ctl", "-D", str(data), "-m", "fast", "stop"]), capture_output=True)
    shutil.rmtree(base, ignore_errors=True)


def psql(pg, dbname, sql=None, file=None, stop=True):
    cmd = ["psql", "-X", "-q", "-At", "-F", "|", "-h", pg, "-p", PORT, "-U", "postgres", "-d", dbname] + (["-v", "ON_ERROR_STOP=1"] if stop else [])
    cmd += ["-f", str(file)] if file else ["-c", sql]
    r = subprocess.run(cmd, capture_output=True, text=True)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


@pytest.fixture()
def fresh(pg):
    name = "t_" + os.urandom(4).hex()
    assert psql(pg, "postgres", f"create database {name}")[0] == 0
    assert psql(pg, name, file=SCHEMA)[0] == 0
    yield name
    psql(pg, "postgres", f"drop database if exists {name} with (force)")


def test_schema_applies_to_an_empty_database_and_reapplies_idempotently(pg):
    assert psql(pg, "postgres", "create database t_schema")[0] == 0
    rc, _, err = psql(pg, "t_schema", file=SCHEMA)
    assert rc == 0, err
    rc, _, err = psql(pg, "t_schema", file=SCHEMA)
    assert rc == 0, "re-running the schema must be a no-op, got: " + err
    psql(pg, "postgres", "drop database t_schema with (force)")


def test_schema_has_every_table_column_and_index_the_sqlite_app_has_after_all_migrations(pg, fresh, tmp_path):
    p = str(tmp_path / "s.db")
    db.migrate(p)
    c = sqlite3.connect(p)
    tables = [r[0] for r in c.execute("select name from sqlite_master where type='table' and name not like 'sqlite_%'")]
    _, cols, _ = psql(pg, fresh, "select table_name||'.'||column_name from information_schema.columns where table_schema='public'")
    have = set(cols.splitlines())
    missing = [f"{t}.{r[1]}" for t in tables for r in c.execute(f"pragma table_info({t})") if f"{t}.{r[1]}" not in have]
    assert not missing, missing
    _, idx, _ = psql(pg, fresh, "select indexname from pg_indexes where schemaname='public'")
    sidx = {r[0] for r in c.execute("select name from sqlite_master where type='index' and name not like 'sqlite_%'")}
    assert not (sidx - set(idx.split())), sidx - set(idx.split())


USER = "insert into users(id,email,password_hash,credits,credits_period_start,created_at) values ('{id}','{id}@x.com','h',{c},0,0)"


def test_constraints_reject_bad_data(pg, fresh):
    assert psql(pg, fresh, USER.format(id="u1", c=5))[0] == 0
    assert psql(pg, fresh, USER.format(id="u2", c=-1))[0] != 0, "credits CHECK (>= 0)"
    assert psql(pg, fresh, USER.format(id="u1", c=5))[0] != 0, "primary key"
    assert psql(pg, fresh, "insert into users(id,email,password_hash,credits_period_start,created_at) values ('u3','u1@x.com','h',0,0)")[0] != 0, "email UNIQUE"
    assert psql(pg, fresh, "insert into users(id,email,password_hash,role,credits_period_start,created_at) values ('u4','u4@x.com','h','root',0,0)")[0] != 0, "role CHECK"
    led = "insert into ledger(user_id,request_id,kind,amount,status,created_at) values ('u1','r1','reserve',-1,'pending',0)"
    assert psql(pg, fresh, led)[0] == 0
    assert psql(pg, fresh, led)[0] != 0, "UNIQUE(request_id, kind): a request is never reserved twice"
    assert psql(pg, fresh, led.replace("'reserve'", "'refund'"))[0] == 0, "a different kind for the same request is allowed"
    assert psql(pg, fresh, "insert into sessions(token_hash,user_id,csrf,expires_at,created_at) values ('t','nobody','c',0,0)")[0] != 0, "foreign key"


def test_user_deletion_cascades_only_to_that_user(pg, fresh):
    for u in ("a", "b"):
        psql(pg, fresh, USER.format(id=u, c=1))
        psql(pg, fresh, f"insert into sessions(token_hash,user_id,csrf,expires_at,created_at) values ('t{u}','{u}','c',0,0)")
        psql(pg, fresh, f"insert into ledger(user_id,request_id,kind,amount,status,created_at) values ('{u}','r{u}','reserve',-1,'pending',0)")
    assert psql(pg, fresh, "delete from users where id='a'")[0] == 0
    _, out, _ = psql(pg, fresh, "select (select count(*) from sessions)||','||(select count(*) from ledger)||','||(select count(*) from users)")
    assert out == "1,1,1", "user b's rows must be untouched"


def test_transaction_rollback_leaves_nothing_behind(pg, fresh):
    psql(pg, fresh, USER.format(id="u1", c=5))
    rc, _, _ = psql(pg, fresh, "begin; insert into ledger(user_id,request_id,kind,amount,status,created_at) values ('u1','r','reserve',-3,'pending',0); update users set credits=credits-9 where id='u1'; commit;")
    assert rc != 0, "the CHECK violation aborts the whole transaction"
    _, out, _ = psql(pg, fresh, "select (select count(*) from ledger)||','||(select credits from users where id='u1')")
    assert out == "0,5", "both statements rolled back together"


def test_concurrent_reservations_never_overdraw_on_real_postgres(pg, fresh):
    """Same conditional-UPDATE pattern as credits.reserve, 24 sessions racing for 10 credits."""
    psql(pg, fresh, USER.format(id="u1", c=10))
    wins = []

    def one(i):
        sql = (f"begin; insert into ledger(user_id,request_id,kind,amount,status,created_at) values ('u1','r{i}','reserve',-1,'pending',0); "
               f"with u as (update users set credits=credits-1 where id='u1' and credits>=1 returning 1) select count(*) from u; commit;")
        r = subprocess.run(["psql", "-X", "-q", "-At", "-h", pg, "-p", PORT, "-U", "postgres", "-d", fresh, "-c", sql], capture_output=True, text=True)
        wins.append(r.stdout.strip().splitlines()[-1] if r.stdout.strip() else "")
    ts = [threading.Thread(target=one, args=(i,)) for i in range(24)]
    [t.start() for t in ts]; [t.join() for t in ts]
    _, bal, _ = psql(pg, fresh, "select credits from users where id='u1'")
    assert bal == "0", "balance reaches exactly zero and never goes negative (the CHECK would also have aborted an overdraft)"
    assert wins.count("1") == 10, wins


def test_settlement_idempotency_pattern_with_unique_refund(pg, fresh):
    psql(pg, fresh, USER.format(id="u1", c=10))
    ins = "insert into ledger(user_id,request_id,kind,amount,status,created_at) values ('u1','r','refund',2,'refunded',0)"
    assert psql(pg, fresh, ins)[0] == 0
    assert psql(pg, fresh, ins)[0] != 0, "a second refund for the same request is rejected by the UNIQUE index"


def test_connection_handling_many_short_sessions(pg, fresh):
    errs = []

    def go():
        rc, _, e = psql(pg, fresh, "select 1")
        if rc:
            errs.append(e)
    ts = [threading.Thread(target=go) for _ in range(40)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert not errs
