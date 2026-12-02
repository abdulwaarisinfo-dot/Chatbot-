"""Runs the real app with FAKE provider transport so the UI can be exercised end-to-end without API keys.
Test tooling only. Never used in production (production builds the real httpx client)."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
tmp = tempfile.mkdtemp()
for p in ("OPENAI", "ANTHROPIC", "GEMINI", "DEEPSEEK"):
    os.environ[f"{p}_API_KEY"] = "fake"; os.environ[f"{p}_MODEL_MAIN"] = "fake-model"
os.environ["CATALOG_PATH"] = os.path.join(os.path.dirname(__file__), "fixtures", "catalog.json")
os.environ["REQUIRE_EMAIL_VERIFICATION"] = "false"
os.environ.update(DATABASE_PATH=("fakemongo://e2e" if os.environ.get("MOSAIC_TEST_DB") == "fakemongo" else f"{tmp}/e2e.db"), UPLOAD_DIR=f"{tmp}/up", BILLING_WEBHOOK_SECRET="x" * 16, MFA_ENCRYPTION_KEY=__import__("cryptography.fernet", fromlist=["Fernet"]).Fernet.generate_key().decode())
open("/tmp/e2e.path","w").write(f"{tmp}/e2e.db")
import conftest
import httpx2 as httpx
import uvicorn

conftest.BEHAVIOUR["gemini"] = "ok"
if os.environ.get("E2E_FAKE_CHECKOUT") == "1":  # test-only vendor stand-in so the Upgrade button path can be driven; it never talks to a network
    from app import billing
    class _E2EProvider:
        name = "e2e"
        def checkout_ready(self): return True
        def verify_and_parse(self, raw, headers, secret): raise billing.BillingError(401, "bad_signature", "n/a")
        def create_checkout(self, *, user_id, plan, success_url, cancel_url, currency="USD"): return f"https://pay.invalid/checkout?plan={plan}&back={success_url}"
    billing.register_provider(_E2EProvider()); os.environ["BILLING_PROVIDER"] = "e2e"
from app.config import Settings
from app.main import create_app

app = create_app(Settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(conftest.handler)))
if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8123, log_level="warning")
