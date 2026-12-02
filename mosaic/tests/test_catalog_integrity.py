"""config/catalog.json integrity. This does NOT prove prices are current (only a human reading the vendor page does); it catches
structural mistakes: missing fields, unsorted/duplicate effective dates, cached price above input price, unknown prices left silently null."""
import datetime
import json
from pathlib import Path

import pytest

CAT = json.loads((Path(__file__).resolve().parent.parent / "config" / "catalog.json").read_text())
MODELS = CAT["models"]
REQUIRED = ["id", "provider", "label", "api_model_env", "min_plan", "credits", "context_window", "max_output", "capabilities", "pricing_versions", "sources", "verified_on"]


@pytest.mark.parametrize("m", MODELS, ids=lambda m: m["id"])
def test_model_entry_is_complete_and_consistent(m):
    for k in REQUIRED:
        assert k in m and m[k] not in (None, "", []), f"{m['id']}: missing {k}"
    assert m["id"].split(":")[0] == m["provider"]
    assert m["max_output"] <= m["context_window"]
    datetime.date.fromisoformat(m["verified_on"])
    assert all(s.startswith("https://") for s in m["sources"])
    dates = [v["effective_from"] or "0000-00-00" for v in m["pricing_versions"]]
    assert dates == sorted(dates) and len(set(dates)) == len(dates), "pricing versions must be unique and ascending"
    for v in m["pricing_versions"]:
        assert v["input"] > 0 and v["output"] > 0
        assert v["cached_input"] is not None, f"{m['id']}: cached input price unknown - set it or document why in the note"
        assert 0 < v["cached_input"] <= v["input"], "cached price must be positive and not above the input price"


def test_credits_schedule_matches_a_pricing_version_date():
    """credits_schedule and pricing_versions are maintained separately; a scheduled credit change must land on a price-change date."""
    for m in MODELS:
        for step in m.get("credits_schedule", []):
            eff = step.get("effective_from") or step.get("from")
            assert eff in [v["effective_from"] for v in m["pricing_versions"]], f"{m['id']}: credits_schedule {eff} has no matching price version"
