"""Central configuration. Secrets come only from environment variables."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


@dataclass
class Settings:
    env: str = field(default_factory=lambda: _env("APP_ENV", "development"))
    # MongoDB is the production database: set MONGODB_URI (never logged, never committed). DATABASE_PATH (SQLite) is for local development and tests only
    # and is refused when APP_ENV=production. The field keeps its historical name because every data-access call passes it through unchanged.
    db_path: str = field(default_factory=lambda: _env("MONGODB_URI") or _env("DATABASE_PATH", str(ROOT / "data" / "mosaic.db")))
    upload_dir: str = field(default_factory=lambda: _env("UPLOAD_DIR", str(ROOT / "data" / "uploads")))
    base_url: str = field(default_factory=lambda: _env("APP_BASE_URL", "http://localhost:8000"))
    require_email_verification: bool = field(default_factory=lambda: _env("REQUIRE_EMAIL_VERIFICATION", "true").lower() == "true")
    turnstile_secret: str = field(default_factory=lambda: _env("TURNSTILE_SECRET"))
    blocked_email_domains: str = field(default_factory=lambda: _env("BLOCKED_EMAIL_DOMAINS"))
    provider_max_attempts: int = field(default_factory=lambda: max(1, int(_env("PROVIDER_MAX_ATTEMPTS", "3"))))
    provider_retry_base_s: float = field(default_factory=lambda: float(_env("PROVIDER_RETRY_BASE_S", "0.4")))
    trusted_proxy_hops: int = field(default_factory=lambda: int(_env("TRUSTED_PROXY_HOPS", "0")))
    max_user_storage_mb: int = field(default_factory=lambda: int(_env("MAX_USER_STORAGE_MB", "200")))
    max_user_files: int = field(default_factory=lambda: int(_env("MAX_USER_FILES", "100")))
    reaper_interval_s: int = field(default_factory=lambda: int(_env("REAPER_INTERVAL_S", "300")))          # 0 disables the periodic stale-reserve reaper
    orphan_sweep_interval_s: int = field(default_factory=lambda: int(_env("ORPHAN_SWEEP_INTERVAL_S", "3600")))  # 0 disables the periodic orphan sweep
    storage_cleanup_interval_s: int = field(default_factory=lambda: int(_env("STORAGE_CLEANUP_INTERVAL_S", "300")))  # 0 disables the deferred object deletion job
    reconcile_interval_s: int = field(default_factory=lambda: int(_env("RECONCILE_INTERVAL_S", "900")))           # 0 disables
    reconcile_page: int = field(default_factory=lambda: int(_env("RECONCILE_PAGE", "500")))                      # users per database read
    reconcile_max_users_per_run: int = field(default_factory=lambda: int(_env("RECONCILE_MAX_USERS_PER_RUN", "5000")))  # bounds work per run; the cursor resumes
    session_days: int = field(default_factory=lambda: int(_env("SESSION_DAYS", "14")))
    max_prompt_chars: int = field(default_factory=lambda: int(_env("MAX_PROMPT_CHARS", "8000")))
    max_output_tokens: int = field(default_factory=lambda: int(_env("MAX_OUTPUT_TOKENS", "1500")))
    # Anthropic prompt caching is opt-in on the wire (cache_control). Writes cost 1.25x input and reads 0.1x (Sonnet 5.5: 0.05x), so it pays
    # off from the second turn; requests below the vendor's minimum cacheable length are processed uncached at no extra charge.
    mfa_encryption_key: str = field(default_factory=lambda: _env("MFA_ENCRYPTION_KEY"))
    admin_require_mfa_raw: str = field(default_factory=lambda: _env("ADMIN_REQUIRE_MFA").strip().lower())
    admin_require_mfa: bool = field(default_factory=lambda: parse_bool(_env("ADMIN_REQUIRE_MFA")) is True)
    anthropic_prompt_cache: bool = field(default_factory=lambda: _env("ANTHROPIC_PROMPT_CACHE", "true").lower() == "true")
    anthropic_cache_min_chars: int = field(default_factory=lambda: int(_env("ANTHROPIC_CACHE_MIN_CHARS", "12000")))
    # Document parsing runs in a separate resource-limited process (app/docparse.py)
    doc_parse_timeout_s: float = field(default_factory=lambda: float(_env("DOC_PARSE_TIMEOUT_S", "30")))
    doc_parse_cpu_s: int = field(default_factory=lambda: int(_env("DOC_PARSE_CPU_S", "20")))
    doc_parse_mem_mb: int = field(default_factory=lambda: int(_env("DOC_PARSE_MEM_MB", "1024")))
    doc_parse_concurrency: int = field(default_factory=lambda: max(1, int(_env("DOC_PARSE_CONCURRENCY", "2"))))
    provider_timeout_s: float = field(default_factory=lambda: float(_env("PROVIDER_TIMEOUT_S", "60")))
    max_concurrent_per_user: int = field(default_factory=lambda: int(_env("MAX_CONCURRENT_PER_USER", "4")))
    webhook_secret: str = field(default_factory=lambda: _env("BILLING_WEBHOOK_SECRET"))
    webhook_tolerance_s: int = field(default_factory=lambda: int(_env("WEBHOOK_TOLERANCE_S", "300")))
    admin_bootstrap_email: str = field(default_factory=lambda: _env("ADMIN_BOOTSTRAP_EMAIL").lower())
    smtp_url: str = field(default_factory=lambda: _env("SMTP_URL"))
    catalog_path: str = field(default_factory=lambda: _env("CATALOG_PATH", str(ROOT / "config" / "catalog.json")))
    # "Continue with Google": OFF unless BOTH the client id and the client secret are set. The secret is never logged.
    google_client_id: str = field(default_factory=lambda: _env("GOOGLE_CLIENT_ID").strip())
    google_client_secret: str = field(default_factory=lambda: _env("GOOGLE_CLIENT_SECRET").strip(), repr=False)
    google_redirect_uri: str = field(default_factory=lambda: _env("GOOGLE_REDIRECT_URI").strip())

    def __post_init__(self) -> None:
        if not self.google_redirect_uri:
            self.google_redirect_uri = f"{self.base_url.rstrip('/')}/api/auth/google/callback"

    @property
    def google_enabled(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def secure_cookies(self) -> bool:
        return self.env == "production"

    def provider_key(self, provider: str) -> str:
        return _env(f"{provider.upper()}_API_KEY")

    def api_model(self, placeholder: str) -> str:
        """Model IDs are env vars so they can be changed without a deploy."""
        return _env(placeholder)

    def catalog(self) -> dict:
        with open(self.catalog_path, encoding="utf-8") as f:
            return json.load(f)


_TRUE, _FALSE = {"1", "true", "yes", "on"}, {"", "0", "false", "no", "off"}


def parse_bool(raw: str) -> bool | None:
    """True / False for the accepted spellings, None for anything else (so production can refuse a typo instead of reading it as 'off')."""
    v = (raw or "").strip().lower()
    return True if v in _TRUE else False if v in _FALSE else None


def get_settings() -> Settings:
    return Settings()
