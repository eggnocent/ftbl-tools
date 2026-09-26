"""Counterfactual selector arms must start from independent input snapshots."""

from backend.services.llm_service import _selector_input_snapshot


def test_selector_input_snapshot_deep_copies_mutable_market_inputs():
    source = {
        "poisson_data": {"p1x2": {"home": 55.0}},
        "market_odds": {"spreads_lines": [{"line": -0.5}]},
        "h2h": [{"home_team": "Home"}],
        "turn1_verdict": "Home advantage",
    }

    snapshot = _selector_input_snapshot(source)
    snapshot["poisson_data"]["p1x2"]["home"] = 1.0
    snapshot["market_odds"]["spreads_lines"][0]["line"] = 99.0
    snapshot["h2h"][0]["home_team"] = "Changed"

    assert source["poisson_data"]["p1x2"]["home"] == 55.0
    assert source["market_odds"]["spreads_lines"][0]["line"] == -0.5
    assert source["h2h"][0]["home_team"] == "Home"
