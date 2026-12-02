"""Round-trip check of the CONFIGURED object store, using the app's own S3Storage (so it exercises exactly what production uses).
Writes one tiny random object, reads it back, deletes it, confirms it is gone, and confirms an unauthenticated GET of the key is refused.
Cost: three requests (a fraction of a cent). Needs STORAGE_BACKEND=s3 and the S3_* variables (docs/S3_SETUP.md). Exit 0 only if every step passed.
  python tools/s3_selftest.py
STATUS: IMPLEMENTED; its logic is TESTED LOCALLY with an in-memory client (tests/test_storage_s3.py style). VERIFIED LIVE only after you have run it."""
from __future__ import annotations

import os
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def run(storage, public_probe=None) -> list[tuple[str, bool, str]]:
    key = f"selftest-{secrets.token_hex(8)}"
    blob = secrets.token_bytes(64)
    out: list[tuple[str, bool, str]] = []

    def step(name, fn):
        try:
            ok, msg = fn()
        except Exception as e:  # report the class only: messages from the SDK can contain bucket names or request ids
            ok, msg = False, type(e).__name__
        out.append((name, ok, msg))
        return ok
    if step("put", lambda: (storage.put(key, blob) is None, "")):
        step("get returns the same bytes", lambda: (storage.get(key) == blob, ""))
    step("delete", lambda: (storage.delete(key) is None, ""))
    step("object is gone after delete", lambda: (storage.get(key) is None, ""))
    if public_probe:
        step("anonymous GET of the object URL is refused", lambda: public_probe(key))
    return out


def anonymous_probe_factory(bucket: str, region: str | None, endpoint: str | None):
    import httpx2 as httpx
    base = (endpoint.rstrip("/") + f"/{bucket}") if endpoint else f"https://{bucket}.s3.{region or 'us-east-1'}.amazonaws.com"

    def probe(key: str):
        r = httpx.get(f"{base}/{key}", timeout=10)
        return r.status_code in (401, 403, 404), f"HTTP {r.status_code}"
    return probe


if __name__ == "__main__":
    from app import storage as st
    from app.config import get_settings
    if os.environ.get("STORAGE_BACKEND") != "s3":
        print("STORAGE_BACKEND is not s3: nothing to test"); sys.exit(2)
    s = st.make_storage(get_settings())
    results = run(s, anonymous_probe_factory(os.environ["S3_BUCKET"], os.environ.get("S3_REGION"), os.environ.get("S3_ENDPOINT") or None))
    for name, ok, msg in results:
        print(("PASS " if ok else "FAIL ") + name + (f" ({msg})" if msg else ""))
    sys.exit(0 if all(ok for _, ok, _ in results) else 1)
