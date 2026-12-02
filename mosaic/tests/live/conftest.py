"""Spending gate for the live suite: nothing is called until a person has approved at least the worst-case cost (tools/live_cost_estimate.py)."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def pytest_collection_modifyitems(config, items):
    if os.environ.get("LIVE_TESTS") != "1":
        return
    import live_cost_estimate as lce

    from app.config import Settings
    s = Settings()
    keyed = {p for p in ("openai", "anthropic", "gemini", "deepseek") if s.provider_key(p)}
    ok, msg = lce.check_approval(dict(os.environ), keyed, s.max_output_tokens)
    if not ok:
        pytest.exit("LIVE TESTS NOT STARTED, NO MONEY SPENT: " + msg, returncode=4)
    print(f"\n[LIVE gate] {msg}; providers with keys: {sorted(keyed)}")
