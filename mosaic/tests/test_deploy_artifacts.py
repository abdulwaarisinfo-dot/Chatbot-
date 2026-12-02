"""Static checks on deployment artifacts and the S3 self-test logic. TESTED LOCALLY. The images, compose stack and Render blueprint themselves have NOT been built or deployed."""
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools")); sys.path.insert(0, str(ROOT))
import s3_selftest

from app import storage


def test_every_variable_in_the_production_template_is_documented_and_no_value_is_a_secret():
    tpl = (ROOT / "deploy/production.env.example").read_text()
    names = re.findall(r"^([A-Z][A-Z0-9_]+)=", tpl, re.M)
    doc = (ROOT / "ENVIRONMENT_VARIABLES.md").read_text()
    undocumented = [n for n in names if n not in doc]
    assert not undocumented, f"add to ENVIRONMENT_VARIABLES.md: {undocumented}"
    for line in tpl.splitlines():
        if re.match(r"^(MONGODB_URI|SMTP_URL)=", line):
            assert "PASSWORD" in line or "USER" in line, "templates must carry placeholders, never real credentials"


def test_dockerfile_is_production_shaped():
    d = (ROOT / "Dockerfile").read_text()
    assert "USER mosaic" in d and "--workers\", \"1\"" in d and "DATABASE_PATH" not in d and "APP_ENV=production" in d


def test_compose_and_blueprint_parse_and_keep_one_instance_and_no_inline_secrets():
    c = yaml.safe_load((ROOT / "deploy/docker-compose.production.yml").read_text())
    assert c["services"]["app"]["read_only"] is True and "app" in c["services"] and "caddy" in c["services"]
    r = yaml.safe_load((ROOT / "render.yaml").read_text())
    svc = r["services"][0]
    assert svc["numInstances"] == 1
    secrets_ = {e["key"] for e in svc["envVars"] if e.get("sync") is False}
    assert {"MONGODB_URI", "S3_SECRET_ACCESS_KEY", "SMTP_URL", "MFA_ENCRYPTION_KEY", "BILLING_WEBHOOK_SECRET"} <= secrets_
    assert not any(e.get("value") and re.search(r"(secret|password|token|key)", e["key"], re.I) for e in svc["envVars"] if e["key"] not in ("STORAGE_BACKEND",))


def test_requirements_include_the_production_drivers():
    r = (ROOT / "requirements.txt").read_text()
    for pkg in ("pymongo", "boto3", "cryptography", "starlette", "uvicorn"):
        assert pkg in r
    assert "pytest" not in r, "test tooling belongs in requirements-dev.txt"


class MemClient:
    """In-memory stand-in for the boto3 client interface S3Storage uses."""
    def __init__(self): self.o = {}
    def put_object(self, Bucket, Key, Body, **kw): self.o[Key] = Body
    def get_object(self, Bucket, Key):
        if Key not in self.o:
            e = type("NoSuchKey", (Exception,), {})(); raise e
        import io
        return {"Body": io.BytesIO(self.o[Key])}
    def delete_object(self, Bucket, Key): self.o.pop(Key, None)


def test_s3_selftest_passes_on_a_correct_store_and_fails_when_reads_are_wrong():
    ok = s3_selftest.run(storage.S3Storage("b", None, None, "k", "s", client=MemClient()), lambda key: (True, "HTTP 403"))
    assert all(x[1] for x in ok) and len(ok) == 5

    class Corrupt(MemClient):
        def put_object(self, Bucket, Key, Body, **kw): self.o[Key] = Body[::-1]
    bad = s3_selftest.run(storage.S3Storage("b", None, None, "k", "s", client=Corrupt()), None)
    assert not all(x[1] for x in bad)


def test_s3_selftest_fails_when_the_object_is_publicly_readable():
    r = s3_selftest.run(storage.S3Storage("b", None, None, "k", "s", client=MemClient()), lambda key: (False, "HTTP 200"))
    assert [x for x in r if "anonymous" in x[0]][0][1] is False
