"""Gate plafon harga AH (`AH_MAX_ENTRY_ODDS`) — ekor odds tinggi.

Dasar terukur (`reports/diagnostics/ah_decision_path_audit_20260929.md`):
kontrak odds ≥ 2,00 (n=124, 30,1% pasangan) menanggung 59,4% net loss; model
mengklaim effective cover 51,4% vs aktual 30,6%. Gate ini membuang ekor itu dan
menyetel `gated`+conf 0.52 supaya terukur di ledger forward, bukan exclusion
BB-only yang tak terlihat `is_gated`.
"""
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

# −0,50 di harga home 2,10 → entry odds ≥ plafon 2,00 pada sisi terpilih.
HIGH_ODDS_LADDER = [
    {"line": -0.50, "home": 2.10, "away": 1.75, "implied_home": 0.4762, "implied_away": 0.5238},
]
# −0,50 di harga home 1,90 → di bawah plafon, harus tak tersentuh.
SUB_CEILING_LADDER = [
    {"line": -0.50, "home": 1.90, "away": 2.00, "implied_home": 0.5128, "implied_away": 0.4872},
]
# Tepi persis: home = 2,00 → `>=` berarti gate MENYALA.
BOUNDARY_LADDER = [
    {"line": -0.50, "home": 2.00, "away": 1.83, "implied_home": 0.50, "implied_away": 0.50},
]

_LOGGER = "backend.services.market_service"


def _ah(ladder, monkeypatch, ceiling):
    monkeypatch.setattr(ms, "_AH_MAX_ENTRY_ODDS", ceiling)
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
    }
    return ms._python_select_markets(
        poisson_data=poisson,
        market_odds=({"spreads_lines": ladder} if ladder else None),
        h2h=[], turn1_verdict="", home_team="A", away_team="B",
        match_league="Championship", n_home_matches=20, n_away_matches=20,
    )["asian_handicap"]


# ── gate menyala ─────────────────────────────────────────────────────────────

def test_high_odds_contract_is_gated_and_excluded_from_best_bet(monkeypatch, caplog):
    with caplog.at_level("INFO", logger=_LOGGER):
        r = _ah(HIGH_ODDS_LADDER, monkeypatch, 2.00)
    assert r["entry_odds"] is not None and r["entry_odds"] >= 2.00, r["entry_odds"]
    assert r["gated"] is True
    assert r["confidence"] == 0.52
    assert r["gate_reason"] == "AH_HIGH_ODDS_CEILING"
    assert "AH_HIGH_ODDS_CEILING" in r["best_bet_hard_exclusion_reasons"]
    assert r["best_bet_hard_eligible"] is False
    assert any("entry odds" in rec.getMessage() for rec in caplog.records)


def test_ceiling_boundary_is_inclusive(monkeypatch):
    """`>=` bukan `>`: harga tepat di plafon tetap dibuang."""
    r = _ah(BOUNDARY_LADDER, monkeypatch, 2.00)
    assert r["entry_odds"] == 2.00, r["entry_odds"]
    assert "AH_HIGH_ODDS_CEILING" in r["best_bet_hard_exclusion_reasons"]


# ── kontrol: di bawah plafon, dan gate mati ──────────────────────────────────

def test_below_ceiling_is_untouched(monkeypatch):
    r = _ah(SUB_CEILING_LADDER, monkeypatch, 2.00)
    assert r["entry_odds"] is not None and r["entry_odds"] < 2.00, r["entry_odds"]
    assert "AH_HIGH_ODDS_CEILING" not in (r["best_bet_hard_exclusion_reasons"] or [])


def test_gate_off_adds_no_exclusion(monkeypatch):
    on = _ah(HIGH_ODDS_LADDER, monkeypatch, 2.00)
    off = _ah(HIGH_ODDS_LADDER, monkeypatch, 0)
    assert "AH_HIGH_ODDS_CEILING" in on["best_bet_hard_exclusion_reasons"]
    assert "AH_HIGH_ODDS_CEILING" not in (off["best_bet_hard_exclusion_reasons"] or [])


def test_lower_ceiling_moves_the_boundary(monkeypatch):
    """Plafon dapat disetel: 1,80 tetap menyala di harga 1,90."""
    r = _ah(SUB_CEILING_LADDER, monkeypatch, 1.80)
    assert "AH_HIGH_ODDS_CEILING" in r["best_bet_hard_exclusion_reasons"]
