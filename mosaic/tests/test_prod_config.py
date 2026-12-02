"""Production start-up refuses unsafe admin-MFA configuration. Dev stays usable. No secrets are used or printed (the key below is generated per run)."""
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from starlette.testclient import TestClient

from app.config import Settings, parse_bool
from app.main import create_app, production_problems


def prod(monkeypatch, tmp_path, **env):
    base = {"APP_ENV": "production", "APP_BASE_URL": "https://mosaic.example", "MAIL_FROM": "a@mosaic.example", "SMTP_URL": "smtp://u:p@h:587",
            "MONGODB_URI": "fakemongo://prodcfg", "UPLOAD_DIR": str(tmp_path), "ADMIN_REQUIRE_MFA": "true", "MFA_ENCRYPTION_KEY": Fernet.generate_key().decode(), "ALLOW_LOCAL_STORAGE": "true", "STORAGE_BACKEND": "local"}
    base.update(env)
    for k in ("ADMIN_REQUIRE_MFA", "MFA_ENCRYPTION_KEY", "DATABASE_PATH"):
        monkeypatch.delenv(k, raising=False)
    for k, v in base.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)
    return Settings()


def test_a_valid_production_mfa_configuration_has_no_problems(monkeypatch, tmp_path):
    assert production_problems(prod(monkeypatch, tmp_path)) == []


@pytest.mark.parametrize("val", [None, "", "false", "0", "no", "off"])
def test_production_refuses_to_start_with_admin_mfa_off_or_unset(monkeypatch, tmp_path, val):
    p = production_problems(prod(monkeypatch, tmp_path, ADMIN_REQUIRE_MFA=val))
    assert any("ADMIN_REQUIRE_MFA must be true" in x for x in p)


@pytest.mark.parametrize("val", ["ture", "2", "enabled", "yes please"])
def test_a_typo_in_admin_mfa_is_an_error_not_silently_off(monkeypatch, tmp_path, val):
    p = production_problems(prod(monkeypatch, tmp_path, ADMIN_REQUIRE_MFA=val))
    assert any("not a recognised boolean" in x for x in p) and not any("must be true" in x for x in p)


@pytest.mark.parametrize("val", ["true", "TRUE", "1", "yes", "on", " True "])
def test_every_documented_true_spelling_is_accepted(monkeypatch, tmp_path, val):
    assert production_problems(prod(monkeypatch, tmp_path, ADMIN_REQUIRE_MFA=val)) == []


def test_missing_and_malformed_mfa_encryption_keys_are_refused_without_echoing_the_key(monkeypatch, tmp_path):
    assert any("MFA_ENCRYPTION_KEY is not set" in x for x in production_problems(prod(monkeypatch, tmp_path, MFA_ENCRYPTION_KEY=None)))
    for bad in ("short", "not-base64!!" * 4, Fernet.generate_key().decode()[:-4]):
        p = production_problems(prod(monkeypatch, tmp_path, MFA_ENCRYPTION_KEY=bad))
        assert any("not a valid Fernet key" in x for x in p) and not any(bad in x for x in p)


def test_the_app_will_not_boot_in_production_with_unsafe_mfa_settings(monkeypatch, tmp_path):
    s = prod(monkeypatch, tmp_path, ADMIN_REQUIRE_MFA="false", MFA_ENCRYPTION_KEY="short")
    with pytest.raises(RuntimeError, match="Refusing to start in production"):
        with TestClient(create_app(s)):
            pass


def test_development_is_unchanged_no_mfa_settings_needed(monkeypatch, tmp_path):
    for k in ("ADMIN_REQUIRE_MFA", "MFA_ENCRYPTION_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("APP_ENV", "development")
    s = Settings()
    assert production_problems(s) == [] and s.admin_require_mfa is False


def test_parse_bool_contract():
    assert [parse_bool(x) for x in ("true", "1", "Yes", "ON")] == [True] * 4 and [parse_bool(x) for x in ("", "false", "0", "off")] == [False] * 4
    assert parse_bool("maybe") is None


# ---- storage: uploads must survive a redeploy
def test_production_refuses_local_storage_unless_the_operator_declares_a_persistent_volume(monkeypatch, tmp_path):
    assert any("would lose uploads" in x for x in production_problems(prod(monkeypatch, tmp_path, ALLOW_LOCAL_STORAGE=None)))
    assert any("would lose uploads" in x for x in production_problems(prod(monkeypatch, tmp_path, ALLOW_LOCAL_STORAGE="false")))
    assert production_problems(prod(monkeypatch, tmp_path, ALLOW_LOCAL_STORAGE="true")) == []


def test_s3_storage_requires_its_settings_and_the_driver(monkeypatch, tmp_path):
    p = production_problems(prod(monkeypatch, tmp_path, STORAGE_BACKEND="s3", S3_BUCKET=None, S3_ACCESS_KEY_ID=None, S3_SECRET_ACCESS_KEY=None))
    assert any("S3_BUCKET" in x and "S3_SECRET_ACCESS_KEY" in x for x in p)


def test_s3_storage_without_boto3_is_refused_at_boot_not_at_the_first_upload(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "boto3", None)
    p = production_problems(prod(monkeypatch, tmp_path, STORAGE_BACKEND="s3", S3_BUCKET="b", S3_ACCESS_KEY_ID="k", S3_SECRET_ACCESS_KEY="s"))
    assert any("boto3 is not installed" in x for x in p)


def test_s3_storage_fully_configured_with_the_driver_present_has_no_problems(monkeypatch, tmp_path):
    import types
    monkeypatch.setitem(sys.modules, "boto3", types.ModuleType("boto3"))
    assert production_problems(prod(monkeypatch, tmp_path, STORAGE_BACKEND="s3", S3_BUCKET="b", S3_ACCESS_KEY_ID="k", S3_SECRET_ACCESS_KEY="s", ALLOW_LOCAL_STORAGE=None)) == []


def test_unknown_storage_backend_is_an_error(monkeypatch, tmp_path):
    assert any("must be 's3' or 'local'" in x for x in production_problems(prod(monkeypatch, tmp_path, STORAGE_BACKEND="gcs")))
