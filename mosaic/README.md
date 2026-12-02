# Mosaic

Multi-model AI workspace MVP. Read LAUNCH_CHECKLIST.md first for what is and is not verified.

    pip install -r requirements.txt
    cp .env.example .env   # fill keys + model ids, export them
    uvicorn app.main:app_factory --factory --port 8000
    python -m pytest tests -q            # counts: docs/test_output/SUMMARY.md (derived by tools/test_summary.py)
    # production start-up refuses unsafe settings (HTTPS URL, MONGODB_URI, ADMIN_REQUIRE_MFA=true, a valid MFA_ENCRYPTION_KEY): see ENVIRONMENT_VARIABLES.md
    # browser checks (fake providers): python3 tests/e2e_server.py &  node tests/e2e.js && node tests/e2e_compare.js

Docs: PROJECT_PLAN, ARCHITECTURE, SECURITY, DEPLOYMENT, ENVIRONMENT_VARIABLES, LAUNCH_CHECKLIST.
