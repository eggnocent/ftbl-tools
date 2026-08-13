import pytest

from backend.core.bet_candidate import (
    build_candidate,
    market_economic_fingerprint,
    ou_settlement_probabilities,
    settlement_economics,
    validate_assessment,
)


MARGINS = {-2: 0.10, -1: 0.15, 0: 0.20, 1: 0.25, 2: 0.30}
TOTALS = {0: 0.10, 1: 0.10, 2: 0.20, 3: 0.30, 4: 0.30}


def _ah(line=-0.25):
    return {"side": "Home", "line": line, "entry_odds": 1.93, "quote_source": "1xBet", "execution_status": "EXACT"}


def _candidate(*, line=-0.25, snapshot_at="2026-08-11T00:00:00+00:00"):
    return build_candidate(
        match_id=9, market="asian_handicap", result=_ah(line), settlement_distribution=MARGINS,
        odds_snapshot={"spreads_lines": [{"line": line, "home": 1.93}]}, odds_snapshot_at=snapshot_at,
    )


def test_exact_candidate_is_settlement_aware_and_preserves_quarter_line():
    candidate = _candidate()
    assert candidate["selection"] == "Home -0.25"
    assert "python_probability" not in candidate
    assert candidate["settlement_probabilities"] == {
        "win": 0.55, "half_win": 0.0, "push": 0.0, "half_loss": 0.2, "loss": 0.25,
    }
    # EV = .55*.93 - .20*.5 - .25; fair = 1 + (.25 + .5*.20)/.55.
    assert candidate["python_expected_return"] == pytest.approx(0.1615)
    assert candidate["python_edge"] == candidate["python_expected_return"]
    assert candidate["python_fair_odds"] == pytest.approx(1 + 0.35 / 0.55)


@pytest.mark.parametrize("side,line,expected", [
    ("Home", -0.25, {"win": .55, "half_win": 0, "push": 0, "half_loss": .2, "loss": .25}),
    ("Home", -0.75, {"win": .30, "half_win": .25, "push": 0, "half_loss": 0, "loss": .45}),
    ("Away", +0.25, {"win": .25, "half_win": .2, "push": 0, "half_loss": 0, "loss": .55}),
    ("Away", +0.75, {"win": .45, "half_win": 0, "push": 0, "half_loss": .25, "loss": .3}),
])
def test_ah_quarter_lines_are_exact_split_settlements(side, line, expected):
    economics = settlement_economics(
        market="asian_handicap", selection=f"{side} {line:+g}", line=line, odds=1.91, distribution=MARGINS
    )
    assert economics["settlement_class"] == "quarter"
    assert economics["settlement_probabilities"] == expected
    assert sum(economics["settlement_probabilities"].values()) == pytest.approx(1.0)


@pytest.mark.parametrize("direction,line,expected", [
    ("Over", 2.25, {"win": .60, "half_win": 0, "push": 0, "half_loss": .2, "loss": .2}),
    ("Under", 2.25, {"win": .20, "half_win": .2, "push": 0, "half_loss": 0, "loss": .6}),
    ("Over", 2.75, {"win": .30, "half_win": .3, "push": 0, "half_loss": 0, "loss": .4}),
    ("Under", 2.75, {"win": .40, "half_win": 0, "push": 0, "half_loss": .3, "loss": .3}),
])
def test_ou_quarter_lines_are_exact_split_settlements(direction, line, expected):
    actual = ou_settlement_probabilities(TOTALS, direction, line)
    assert actual == expected
    assert sum(actual.values()) == pytest.approx(1.0)


@pytest.mark.parametrize("market,selection,line,distribution", [
    ("asian_handicap", "Home +0", 0.0, MARGINS),
    ("asian_handicap", "Home -1", -1.0, MARGINS),
    ("asian_handicap", "Away +1", +1.0, MARGINS),
    ("over_under", "Over 2", 2.0, TOTALS),
    ("over_under", "Under 3", 3.0, TOTALS),
])
def test_integer_lines_include_push_and_fair_odds_zeroes_ev(market, selection, line, distribution):
    first = settlement_economics(market=market, selection=selection, line=line, odds=1.91, distribution=distribution)
    assert first["settlement_class"] == "push"
    assert first["settlement_probabilities"]["push"] > 0
    fair = first["python_fair_odds"]
    at_fair = settlement_economics(market=market, selection=selection, line=line, odds=fair, distribution=distribution)
    assert at_fair["python_expected_return"] == pytest.approx(0.0, abs=2e-8)


def test_binary_half_line_reduces_to_reciprocal_probability():
    economics = settlement_economics(
        market="over_under", selection="Over 2.5", line=2.5, odds=1.9, distribution=TOTALS
    )
    assert economics["settlement_class"] == "binary"
    assert economics["settlement_probabilities"]["push"] == 0
    assert economics["settlement_probabilities"]["half_win"] == 0
    assert economics["settlement_probabilities"]["half_loss"] == 0
    assert economics["python_fair_odds"] == pytest.approx(1 / economics["python_full_win_probability"])


def test_market_identity_is_quote_only_but_evaluation_identity_changes_with_model():
    a = _candidate(snapshot_at="2026-08-11T00:00:00+00:00")
    b = build_candidate(
        match_id=9, market="asian_handicap", result=_ah(),
        settlement_distribution={-1: .20, 0: .20, 1: .30, 2: .30},
        odds_snapshot={"spreads_lines": [{"line": -.25, "home": 1.93}]},
        odds_snapshot_at="2026-08-11T00:00:00+00:00",
    )
    assert a["market_candidate_id"] == b["market_candidate_id"]
    assert a["candidate_evaluation_id"] != b["candidate_evaluation_id"]
    assert a["candidate_id"] == a["candidate_evaluation_id"]


def test_percentage_probability_is_rejected_not_silently_converted():
    with pytest.raises(ValueError, match="INVALID_PROBABILITY_UNIT"):
        settlement_economics(
            market="over_under", selection="Under 2.75", line=2.75, odds=1.9, distribution={2: 54, 3: 46}
        )


def test_case2_economic_fingerprint_detects_any_forbidden_market_mutation():
    result = {
        "1x2": {"prediction": "Home", "model_probability": .51},
        "asian_handicap": {"side": "Home", "line": -.25, "entry_odds": 1.93, "edge": 2.1},
        "over_under": {"prediction": "Under", "line": 2.75},
        "btts": {"prediction": "No"}, "eu_handicap": {}, "double_chance": {},
        "best_bet": {"market": "asian_handicap"},
    }
    baseline = market_economic_fingerprint(result)
    result["asian_handicap"]["line"] = -.75
    assert market_economic_fingerprint(result) != baseline


def test_candidate_mismatch_and_unsupported_evidence_fail_closed():
    candidate = build_candidate(
        match_id=9, market="over_under",
        result={"prediction": "Under", "line": 2.75, "entry_odds": 1.9, "quote_source": "1xBet"},
        settlement_distribution=TOTALS, odds_snapshot={}, odds_snapshot_at="2026-08-11T00:00:00+00:00",
    )
    payload = {"candidate_id": "wrong", "assessment": "support", "reason_codes": [], "evidence_refs": [], "analysis": "x"}
    with pytest.raises(ValueError, match="LLM_CANDIDATE_MISMATCH"):
        validate_assessment(payload, candidate=candidate, evidence_snapshot={"stats.home.xg": 1.2}, allowlist={"stats.home.xg"})
    payload["candidate_id"] = candidate["candidate_id"]
    payload["evidence_refs"] = ["bad.ref"]
    with pytest.raises(ValueError, match="LLM_CANDIDATE_EVIDENCE_INVALID"):
        validate_assessment(payload, candidate=candidate, evidence_snapshot={"stats.home.xg": 1.2}, allowlist={"stats.home.xg"})
