"""The live-spend gate and cost estimator. TESTED LOCALLY; no network, no keys, no spend."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import live_cost_estimate as lce


def test_estimate_covers_every_model_of_a_provider_and_is_a_ceiling_not_zero():
    e = lce.estimate({"openai", "anthropic", "gemini", "deepseek"}, 1500)
    assert e["worst_case_total_usd"] > 0 and {r["model"] for r in e["rows"]} >= {"openai:gpt-6-luna", "anthropic:sonnet-5-5", "gemini:3.8-flash", "deepseek:flash"}
    assert e["worst_case_total_usd"] < 1.0, "the whole live suite is expected to cost cents; a jump means the test or the prices changed and a person must look"


def test_estimate_grows_with_output_cap_and_with_providers():
    a, b = lce.estimate({"openai"}, 200)["worst_case_total_usd"], lce.estimate({"openai"}, 1500)["worst_case_total_usd"]
    assert b > a > 0
    assert lce.estimate({"openai", "gemini"}, 200)["worst_case_total_usd"] > a


def test_no_keys_means_nothing_to_spend():
    assert lce.estimate(set(), 1500)["worst_case_total_usd"] == 0


@pytest.mark.parametrize("env,ok", [({}, False), ({"LIVE_APPROVED_USD": ""}, False), ({"LIVE_APPROVED_USD": "abc"}, False), ({"LIVE_APPROVED_USD": "0"}, False),
                                    ({"LIVE_APPROVED_USD": "0.001"}, False), ({"LIVE_APPROVED_USD": "5"}, True)])
def test_gate_requires_an_explicit_approval_at_least_the_worst_case(env, ok):
    assert lce.check_approval(env, {"openai", "anthropic", "gemini", "deepseek"}, 1500)[0] is ok


def test_a_model_with_no_price_aborts_instead_of_being_estimated_as_free():
    with pytest.raises(SystemExit):
        lce.usd({"id": "x", "pricing_versions": [{"effective_from": "2099-01-01", "input": 1, "output": 1}]}, 10, 10)
