"""Safety + capability check that must pass before the real-MongoDB tests run. It never reads or writes application data.
  1. MOSAIC_CONFIRM_DISPOSABLE_MONGODB must equal the exact confirmation phrase (a person said this database may be written to and dropped).
  2. The URI must be mongodb:// or mongodb+srv://, must not name a database that does not end in _test, and a host that contains "prod" is refused (a typo guard, not a security control).
  3. The server must be a replica set (or mongos): multi-document transactions are required.
  4. The cluster may hold only system databases, mosaic_test_* databases and Atlas sample_* databases; anything else is refused unless MOSAIC_TEST_ALLOW_OTHER_DBS=1.
  5. A probe transaction is run in a throwaway mosaic_test_preflight_* database, then that database is dropped.
Writes docs/test_output/real_mongo_preflight.json (host and server facts only; the URI and any password are never written)."""
from __future__ import annotations

import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

PHRASE = "yes-this-database-is-disposable"
SYSTEM_DBS = {"admin", "local", "config"}
ROOT = Path(__file__).resolve().parent.parent


class Refused(Exception):
    pass


def check_uri(uri: str, env: dict) -> str:
    """Pure policy check. Returns the host (credential-free) or raises Refused."""
    if env.get("MOSAIC_CONFIRM_DISPOSABLE_MONGODB") != PHRASE:
        raise Refused(f"set MOSAIC_CONFIRM_DISPOSABLE_MONGODB={PHRASE} to confirm this MongoDB may be written to and dropped")
    if not uri:
        raise Refused("MONGODB_TEST_URI is not set")
    if not uri.startswith(("mongodb://", "mongodb+srv://")):
        raise Refused("MONGODB_TEST_URI must start with mongodb:// or mongodb+srv://")
    parts = urlsplit(uri)
    host = parts.hostname or ""
    if not host:
        raise Refused("MONGODB_TEST_URI has no host")
    if re.search(r"prod", host, re.I):
        raise Refused(f"host {host!r} looks like production; refusing")
    dbname = parts.path.lstrip("/")
    if dbname and not dbname.endswith("_test"):
        raise Refused(f"the URI names database {dbname!r}; a disposable test URI must name no database or one ending in _test")
    return host


def foreign_databases(names: list[str]) -> list[str]:
    return [n for n in names if n not in SYSTEM_DBS and not n.startswith(("mosaic_test_", "sample_"))]


def main() -> int:
    uri = os.environ.get("MONGODB_TEST_URI", "")
    out: dict = {"checked_at": int(time.time())}
    try:
        host = check_uri(uri, dict(os.environ))
        out["host"] = host
        try:
            from pymongo import MongoClient
        except ImportError:
            raise Refused("pymongo is not installed: pip install -r requirements.txt")
        client = MongoClient(uri, serverSelectionTimeoutMS=15000, appname="mosaic-preflight")
        hello = client.admin.command("hello")
        out["server_version"] = client.server_info().get("version")
        out["replica_set"] = hello.get("setName")
        if not (hello.get("setName") or hello.get("msg") == "isdbgrid"):
            raise Refused("the server is a standalone mongod: multi-document transactions need a replica set")
        foreign = foreign_databases(client.list_database_names())
        out["foreign_databases"] = foreign
        if foreign and os.environ.get("MOSAIC_TEST_ALLOW_OTHER_DBS") != "1":
            raise Refused(f"the cluster contains other databases {foreign}; use an empty disposable cluster (or MOSAIC_TEST_ALLOW_OTHER_DBS=1 if you are certain they do not matter)")
        probe = f"mosaic_test_preflight_{uuid.uuid4().hex[:8]}"
        try:
            with client.start_session() as s:
                with s.start_transaction():
                    client[probe].p.insert_one({"x": 1}, session=s)
            out["transactions"] = "ok"
        finally:
            client.drop_database(probe)
        out["verdict"] = "OK"
    except Refused as e:
        out.update(verdict="REFUSED", reason=str(e))
    except Exception as e:  # network, auth, TLS, DNS: report the class and message, never the URI
        out.update(verdict="ERROR", reason=f"{type(e).__name__}: {str(e)[:300].replace(uri, '<uri>') if uri else str(e)[:300]}")
    d = ROOT / "docs" / "test_output"
    d.mkdir(parents=True, exist_ok=True)
    (d / "real_mongo_preflight.json").write_text(json.dumps(out, indent=2))
    print(json.dumps(out, indent=2))
    return 0 if out["verdict"] == "OK" else 2


if __name__ == "__main__":
    sys.exit(main())
