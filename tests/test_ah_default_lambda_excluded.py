"""Gate AH saat λ placeholder (`DEFAULT_1.3`) — model_pct konstan, bukan estimasi match."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import backend.services.market_service as ms

STRONG_TABLE = {
    "-1.50": 45.0, "-1.25": 55.0, "-1.00": 62.0, "-0.75": 68.0,
    "-0.50": 74.0, "-0.25": 80.0, "+0.00": 85.0, "+0.25": 89.0,
    "+0.50": 92.0, "+0.75": 95.0,
}
STRONG_MARGIN_DIST = {
    "-3": 0.01, "-2": 0.03, "-1": 0.10, "0": 0.18, "1": 0.24,
    "2": 0.24, "3": 0.14, "4": 0.06,
}
# −0,50 di harga 1,95 → di luar gate near-level (<0,50) dan high-odds (<2,00).
LADDER = [{"line": -0.50, "home": 1.95, "away": 1.90, "implied_home": 0.513, "implied_away": 0.487}]

_LOGGER = "backend.services.market_service"


def _ah(monkeypatch, *, gate, placeholder):
    monkeypatch.setattr(ms, "_AH_DEFAULT_LAMBDA_EXCLUDED", gate)
    poisson = {
        "p1x2": {"home": 70.0, "draw": 18.0, "away": 12.0},
        "p_btts": {"yes": 45.0},
        "ou_table": {"1.5": 85.0, "2.5": 62.0, "3.5": 30.0},
        "at_table": {}, "ah_table": STRONG_TABLE, "eu_table": {},
        "lambda_home": 2.4, "lambda_away": 0.6,
        "expected_margin": 1.40,
        "margin_distribution": STRONG_MARGIN_DIST,
        "top_scores": [{"score": "1-0", "prob_pct": 9.0}],
        "p_1_1_pct": 10.0,
        "lambda_placeholder_default": placeholder,
    }
    return ms._python_select_markets(
        poisson_data=poisson, market_odds={"spreads_lines": LADDER},
        h2h=[], turn1_verdict="", home_team="A", away_team="B",
        match_league="Championship", n_home_matches=20, n_away_matches=20,
    )["asian_handicap"]


def test_placeholder_lambda_is_gated_and_excluded(monkeypatch, caplog):
    with caplog.at_level("INFO", logger=_LOGGER):
        r = _ah(monkeypatch, gate=1, placeholder=True)
    assert r["gated"] is True
    assert r["confidence"] == 0.52
    assert "AH_DEFAULT_LAMBDA_EXCLUDED" in r["best_bet_hard_exclusion_reasons"]
    assert r["best_bet_hard_eligible"] is False
    assert any("DEFAULT_1.3" in rec.getMessage() for rec in caplog.records)


def test_non_placeholder_is_untouched(monkeypatch):
    r = _ah(monkeypatch, gate=1, placeholder=False)
    assert "AH_DEFAULT_LAMBDA_EXCLUDED" not in (r["best_bet_hard_exclusion_reasons"] or [])


def test_gate_off_adds_no_exclusion(monkeypatch):
    on = _ah(monkeypatch, gate=1, placeholder=True)
    off = _ah(monkeypatch, gate=0, placeholder=True)
    assert "AH_DEFAULT_LAMBDA_EXCLUDED" in on["best_bet_hard_exclusion_reasons"]
    assert "AH_DEFAULT_LAMBDA_EXCLUDED" not in (off["best_bet_hard_exclusion_reasons"] or [])


# ── helper kriterion (cerminan `_lam_source`) ────────────────────────────────

def test_helper_true_when_both_sides_no_xg():
    from backend.services.llm_service import lambda_placeholder_default

    assert lambda_placeholder_default({}, {}) is True


def test_helper_false_when_xg_present():
    from backend.services.llm_service import lambda_placeholder_default

    assert lambda_placeholder_default({"xg_home_pm": 1.5}, {"xg_away_pm": 1.2}) is False
    assert lambda_placeholder_default({"xg_per_match": 1.5}, {"xg_per_match": 1.2}) is False


def test_helper_dc_rescued_is_not_placeholder():
    from backend.services.llm_service import lambda_placeholder_default

    assert lambda_placeholder_default({"dc_lambda": 1.4}, {"dc_lambda": 1.1}) is False


def test_helper_one_side_dc_missing_is_placeholder():
    from backend.services.llm_service import lambda_placeholder_default

    assert lambda_placeholder_default({"dc_lambda": 1.4}, {}) is True
