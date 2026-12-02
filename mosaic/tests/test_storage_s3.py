"""S3 storage: MOCKED. An in-memory fake client stands in for boto3, so this proves OUR code (key validation, error mapping, SSE header,
ownership/isolation through the app, compensation on failure, cleanup). It does NOT prove behaviour against a real bucket, IAM, TLS or
signed URLs (none are used: downloads go through the authenticated app route)."""

import pytest
from conftest import Client, upgrade
from test_costs_retries import make, ok_openai

from app import storage
from app.storage import LocalStorage, S3Storage, StorageError


class NoSuchKey(Exception):
    pass


class FakeBody:
    def __init__(self, b): self.b = b
    def read(self): return self.b


class FakeS3:
    def __init__(self):
        self.objs, self.calls, self.fail = {}, [], None
    def _maybe(self, op):
        if self.fail == op:
            raise ConnectionError("simulated outage")
    def put_object(self, **kw):
        self.calls.append(("put", kw)); self._maybe("put"); self.objs[kw["Key"]] = kw["Body"]
    def get_object(self, **kw):
        self._maybe("get")
        if kw["Key"] not in self.objs:
            raise NoSuchKey()
        return {"Body": FakeBody(self.objs[kw["Key"]])}
    def delete_object(self, **kw):
        self._maybe("delete"); self.objs.pop(kw["Key"], None)


def test_roundtrip_missing_key_and_large_object():
    s3 = FakeS3(); st = S3Storage("b", None, None, "k", "s", client=s3)
    big = bytes(range(256)) * 200_000          # 51 MB
    st.put("abc123.pdf", big)
    assert st.get("abc123.pdf") == big
    assert st.get("nope.pdf") is None
    st.delete("abc123.pdf"); st.delete("abc123.pdf")  # idempotent
    assert st.get("abc123.pdf") is None


@pytest.mark.parametrize("key", ["../etc/passwd", "/abs", "a/b", "a\\b", "", ".hidden", "x" * 200, "a..b", "a\x00b", "a b"])
def test_invalid_object_keys_are_refused_before_any_network_call(key):
    s3 = FakeS3(); st = S3Storage("b", None, None, "k", "s", client=s3)
    for op in (lambda: st.put(key, b"x"), lambda: st.get(key), lambda: st.delete(key)):
        with pytest.raises(ValueError):
            op()
    assert s3.calls == []
    with pytest.raises(ValueError):
        LocalStorage("/tmp/x").put(key, b"x")


def test_sse_header_only_when_configured_and_errors_never_leak_content():
    s3 = FakeS3(); S3Storage("b", None, None, "k", "s", sse="AES256", client=s3).put("k1.txt", b"secret body")
    assert s3.calls[0][1]["ServerSideEncryption"] == "AES256" and s3.calls[0][1]["Bucket"] == "b"
    s3b = FakeS3(); S3Storage("b", None, None, "k", "s", client=s3b).put("k1.txt", b"x")
    assert "ServerSideEncryption" not in s3b.calls[0][1]
    s3.fail = "put"
    with pytest.raises(StorageError) as e:
        S3Storage("b", None, None, "k", "s", client=s3).put("k2.txt", b"secret body")
    assert "secret" not in str(e.value)
    s3.fail = "get"
    with pytest.raises(StorageError):
        S3Storage("b", None, None, "k", "s", client=s3).get("k1.txt")


@pytest.fixture()
def s3app(env, monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(storage, "make_storage", lambda settings: S3Storage("bucket", None, None, "k", "s", client=fake))  # lifespan builds storage at startup
    app = make(env, monkeypatch, lambda r: ok_openai())
    return app, fake


def up(c, name="n.txt", body=b"alpha beta gamma"):
    return c.post("/api/files", files={"file": (name, body, "text/plain")})


def test_upload_download_isolation_and_cleanup_through_the_app(s3app):
    app, fake = s3app
    with Client(app) as a, Client(app) as b:
        a.signup("a@example.com"); b.signup("b@example.com"); upgrade(app, "a@example.com"); upgrade(app, "b@example.com")
        r = up(a); assert r.status_code == 201
        fid = r.json()["id"]
        assert len(fake.objs) == 1 and all(k.endswith(".txt") and "/" not in k for k in fake.objs), "random server-side key, no user-controlled name"
        assert a.get(f"/api/files/{fid}/download").status_code == 200
        assert b.get(f"/api/files/{fid}/download").status_code == 404, "another user cannot fetch the object"
        assert b.delete(f"/api/files/{fid}").status_code == 404 and len(fake.objs) == 1
        assert a.delete(f"/api/files/{fid}").status_code == 200 and fake.objs == {}, "delete removes the stored object"


def test_failed_upload_returns_503_and_leaves_no_row_and_no_object(s3app):
    app, fake = s3app
    fake.fail = "put"
    with Client(app) as a:
        a.signup(); upgrade(app, "a@example.com")
        r = up(a)
        assert r.status_code == 503 and r.json()["error"]["code"] == "storage_unavailable"
        assert a.get("/api/files").json()["items"] == [] and fake.objs == {}


def test_database_failure_after_upload_removes_the_object(s3app, monkeypatch):
    app, fake = s3app
    from app import files as filelib
    monkeypatch.setattr(filelib, "chunk_text", lambda t: (_ for _ in ()).throw(RuntimeError("db boom")))
    with Client(app) as a:
        a.signup(); upgrade(app, "a@example.com")
        assert up(a).status_code == 500
    assert fake.objs == {}, "compensating delete: no orphaned object"


def test_download_outage_is_503_not_500(s3app):
    app, fake = s3app
    with Client(app) as a:
        a.signup(); upgrade(app, "a@example.com"); fid = up(a).json()["id"]
        fake.fail = "get"
        assert a.get(f"/api/files/{fid}/download").status_code == 503


def test_account_deletion_still_completes_when_storage_is_down(s3app):
    app, fake = s3app
    with Client(app) as a:
        a.signup(); upgrade(app, "a@example.com"); up(a); up(a, "m.txt", b"delta epsilon")
        fake.fail = "delete"
        assert a.delete("/api/account", {"password": "correct-horse-battery"}).status_code == 200
    from app import db
    with db.read(app.state.settings.db_path) as c:
        assert c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0 and c.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 0


def test_make_storage_selects_backend_and_passes_sse(monkeypatch, tmp_path):
    import sys
    import types
    seen = {}
    fake_boto = types.SimpleNamespace(client=lambda *a, **k: seen.update(k) or FakeS3())
    monkeypatch.setitem(sys.modules, "boto3", fake_boto)
    for k, v in dict(STORAGE_BACKEND="s3", S3_BUCKET="bk", S3_ACCESS_KEY_ID="id", S3_SECRET_ACCESS_KEY="sec", S3_SSE="AES256", S3_ENDPOINT="http://minio:9000").items():
        monkeypatch.setenv(k, v)
    st = storage.make_storage(types.SimpleNamespace(upload_dir=str(tmp_path)))
    assert isinstance(st, S3Storage) and st.sse == "AES256" and seen["endpoint_url"] == "http://minio:9000"
