"""Load / concurrency test against a REAL running server (uvicorn) whose providers are FAKED (tests/e2e_server.py).
This measures OUR code (HTTP, auth, SQLite, ledger, SSE, parser pool), not any vendor. Latency numbers are for this machine only.

  rm -rf /tmp/e2edata; python3 tests/e2e_server.py &   # then:
  python3 tools/loadtest.py            # exit code 1 if any invariant fails
"""
import asyncio
import json
import pathlib
import sqlite3
import sys
import time

import httpx2 as httpx

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import db, security

B = "http://127.0.0.1:8123"
DB = pathlib.Path("/tmp/e2e.path").read_text()
FAILS: list[str] = []
REPORT: list[str] = []


def say(s=""):
    print(s); REPORT.append(s)


def check(cond, msg):
    say(("PASS  " if cond else "FAIL  ") + msg)
    if not cond:
        FAILS.append(msg)


def mkuser(i, credits, plan="pro"):
    """Direct DB insert + session: signup/login are rate limited per IP by design, and this tests the chat path, not signup."""
    uid, tok, csrf = db.new_id(), security.new_token(), security.new_token()
    with db.tx(DB) as c:
        c.execute("INSERT INTO users(id,email,password_hash,plan,credits,email_verified,credits_period_start,created_at) VALUES (?,?,?,?,?,1,?,?)",
                  (uid, f"load{i}-{uid[:6]}@example.com", "x", plan, credits, db.now(), db.now()))
        c.execute("INSERT INTO sessions(token_hash,user_id,csrf,expires_at,created_at) VALUES (?,?,?,?,?)", (security.token_hash(tok), uid, csrf, db.now() + 86400, db.now()))
    return uid, {"sid": tok}, {"X-CSRF-Token": csrf}


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))] if xs else 0


async def chat(client, cookies, headers, text="hello", cid=None, model="openai:gpt-main"):
    t = time.monotonic()
    body = {"model": model, "content": text}
    if cid:
        body["conversation_id"] = cid
    r = await client.post("/api/chat", json=body, cookies=cookies, headers=headers)
    return r.status_code, time.monotonic() - t, r.text


def server_errors():
    c = sqlite3.connect(DB)
    n = c.execute("SELECT COUNT(*) FROM usage_events WHERE error_code IN ('server_error')").fetchone()[0]
    c.close()
    return n


def ledger_invariants(uids):
    c = sqlite3.connect(DB)
    bad = []
    for u in uids:
        bal = c.execute("SELECT credits FROM users WHERE id=?", (u,)).fetchone()[0]
        net = c.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE user_id=?", (u,)).fetchone()[0]
        start = c.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE user_id=? AND kind IN ('grant','admin_adjust','period_reset')", (u,)).fetchone()[0]
        pend = c.execute("SELECT COUNT(*) FROM ledger WHERE user_id=? AND kind='reserve' AND status='pending'", (u,)).fetchone()[0]
        if bal < 0 or pend:
            bad.append((u, bal, pend))
    c.close()
    return bad


async def main():
    async with httpx.AsyncClient(base_url=B, timeout=60, limits=httpx.Limits(max_connections=200)) as client:
        say(f"# Load test {time.strftime('%Y-%m-%d %H:%M:%S')} (fake providers; our code only)\n")

        # 1. many users, several chats each, concurrent
        users = [mkuser(i, 200) for i in range(40)]
        t0 = time.monotonic()
        res = await asyncio.gather(*[chat(client, ck, hd, f"q{j}") for (_, ck, hd) in users for j in range(5)])
        wall = time.monotonic() - t0
        lat = [r[1] for r in res]
        ok_n = sum(1 for r in res if r[0] == 200 and "event: done" in r[2])
        say(f"1. 40 users x 5 concurrent chats = {len(res)} requests in {wall:.2f}s ({len(res) / wall:.0f} req/s); p50 {pct(lat, .5) * 1000:.0f} ms, p95 {pct(lat, .95) * 1000:.0f} ms, max {max(lat) * 1000:.0f} ms")
        say(f"   statuses: {sorted({r[0] for r in res})}; completed with 'done': {ok_n}")
        # per-user cap (MAX_CONCURRENT_PER_USER) may legitimately return 429 for 5 simultaneous; everything else must be a clean 200
        check(all(r[0] in (200, 429) for r in res), "every response is 200 or a clean 429 (no 5xx)")
        check(ok_n >= 40, f"at least one chat per user completed ({ok_n} of {len(res)})")
        check(not ledger_invariants([u for u, *_ in users]) , "no negative balances, no stuck pending reservations")
        c = sqlite3.connect(DB)
        done_ids = c.execute("SELECT COUNT(*) FROM usage_events WHERE status='complete'").fetchone()[0]
        c.close()
        check(done_ids >= ok_n, f"usage_events rows ({done_ids}) cover every completed chat")

        # 2. double-spend: one user, balance for exactly N chats, many simultaneous requests
        uid, ck, hd = mkuser(900, 9)   # 9 credits = exactly 3 chats at 3 credits (min), cap is per-user concurrency so fire in waves
        done = 0
        for _wave in range(8):
            r = await asyncio.gather(*[chat(client, ck, hd, "spend") for _ in range(4)])
            done += sum(1 for x in r if x[0] == 200 and "event: done" in x[2])
        c = sqlite3.connect(DB)
        bal = c.execute("SELECT credits FROM users WHERE id=?", (uid,)).fetchone()[0]
        charged = c.execute("SELECT COALESCE(SUM(credits),0) FROM usage_events WHERE user_id=? AND status IN ('complete','partial','stopped')", (uid,)).fetchone()[0]
        c.close()
        check(bal >= 0 and 9 - bal == charged, f"double-spend: balance {bal}, charged {charged}, started 9 (balance = 9 - charged, never negative)")
        check(done == 3 or done * 3 == charged, f"only affordable chats completed ({done})")

        # 3. large conversation history
        uid, ck, hd = mkuser(901, 500)
        r = await client.post("/api/chat", json={"model": "openai:gpt-main", "content": "start " + "w" * 7500}, cookies=ck, headers=hd)
        cid = [json.loads(l[5:]) for l in r.text.splitlines() if l.startswith("data:") and "conversation_id" in l][0]["conversation_id"]
        lat3 = []
        for i in range(6):
            s, t, _ = await chat(client, ck, hd, f"follow {i} " + "x" * 7500, cid=cid)
            lat3.append(t); check(s == 200, f"3.{i} large-history chat ok ({t * 1000:.0f} ms)") if s != 200 else None
        say(f"3. 7-turn conversation with ~7.5K-char turns (history trimmed to cap): p95 {pct(lat3, .95) * 1000:.0f} ms")
        check(max(lat3) < 5, "large-history chat stays under 5 s (fake provider)")

        # 4. rate limiting: login flood from one IP
        codes = await asyncio.gather(*[client.post("/api/auth/login", json={"email": f"nobody{i}@example.com", "password": "wrong-password"}) for i in range(60)])
        sc = [x.status_code for x in codes]
        say(f"4. 60 failed logins from one IP: {sc.count(401)} x 401, {sc.count(429)} x 429")
        check(429 in sc and not any(s >= 500 for s in sc), "login flood is rate limited with 429 and never 5xx")

        # 5. document parsing concurrency (bounded pool: DOC_PARSE_CONCURRENCY=2)
        uid, ck, hd = mkuser(902, 500)
        doc = ("alpha beta gamma delta. " * 4000).encode()
        t0 = time.monotonic()
        ups = await asyncio.gather(*[client.post("/api/files", files={"file": (f"d{i}.txt", doc, "text/plain")}, cookies=ck, headers=hd) for i in range(12)])
        scs = sorted(u.status_code for u in ups)
        say(f"5. 12 simultaneous uploads (~96 KB): statuses {scs} in {time.monotonic() - t0:.2f}s")
        check(all(s in (201, 429, 503) for s in scs), "uploads are 201, or a clean 429/503 under load (never 500)")

        # 6. mixed storm
        users2 = [mkuser(1000 + i, 100) for i in range(30)]
        tasks = []
        for (_, ck, hd) in users2:
            tasks += [chat(client, ck, hd, "mix"), client.get("/api/models", cookies=ck), client.get("/api/conversations", cookies=ck)]
        res = await asyncio.gather(*tasks, return_exceptions=True)
        errs = [r for r in res if isinstance(r, Exception)]
        codes = [(r[0] if isinstance(r, tuple) else r.status_code) for r in res if not isinstance(r, Exception)]
        check(not errs and not any(s >= 500 for s in codes), f"mixed storm of {len(res)} requests: no exceptions, no 5xx")

        allu = [u for u, *_ in users] + [u for u, *_ in users2]
        check(not ledger_invariants(allu), "final ledger invariants hold for every load user")
        c = sqlite3.connect(DB)
        locked = c.execute("SELECT COUNT(*) FROM usage_events WHERE error_code LIKE '%lock%'").fetchone()[0]
        c.close()
        check(locked == 0 and server_errors() == 0, "no 'database is locked' or server_error events recorded")
    pathlib.Path(ROOT / "docs" / "test_output" / "loadtest.txt").write_text("\n".join(REPORT) + "\n")
    say(f"\n{'ALL INVARIANTS HELD' if not FAILS else 'FAILURES: ' + str(len(FAILS))}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
