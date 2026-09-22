"""Invarian O/U: arah pick tak boleh melawan probabilitasnya sendiri.

Arah O/U dipilih dari `λ_sum` (ambang 2.65/2.80), sedangkan probabilitas yang
dilaporkan untuk arah itu adalah `P(O2.5)` (dari `total_distribution`). Di jalur
fallback (tak ada garis lolos ≥55%) keduanya bisa berselisih: λ=2.65 → P(O2.5)=49,4%
(<50) → pick "Over" yang modelnya sendiri nilai lebih mungkin "Under".

Terukur 2026-09-20 pada forward-eval: 58 dari 386 pick settled (15%) terbit
"Over 2.5" dengan `model_pct`≈47%. Guard `[OU-DIR-CONSISTENCY]` membalik arah agar
komplemennya di garis yang sama dipakai, sehingga arah dan probabilitas sepakat.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.services.market_service import _python_select_markets

# P(total>2.5): 0,47 — tepat di zona kontradiksi untuk λ_sum ≥ ambang 2.65.
_DIST_OVER_47 = {"0": 0.14, "1": 0.19, "2": 0.20, "3": 0.14, "4": 0.11, "5": 0.12, "6": 0.10}
# P(total>2.5): 0,35 → P(Under 2.5)=0,65
_DIST_OVER_35 = {"0": 0.20, "1": 0.25, "2": 0.20, "3": 0.15, "4": 0.10, "5": 0.06, "6": 0.04}


def _select(dist, *, lam_home, lam_away):
    return _python_select_markets(
        poisson_data={
            "p1x2": {"home": 45.0, "draw": 27.0, "away": 28.0},
            "p_btts": {"yes": 50.0},
            "total_distribution": dist,
            "at_table": {}, "ah_table": {}, "eu_table": {},
            "lambda_home": lam_home, "lambda_away": lam_away,
            "expected_margin": 0.2,
            "top_scores": [{"score": "1-1", "prob_pct": 10.0}],
            "p_1_1_pct": 10.0,
        },
        market_odds=None,
        h2h=[], turn1_verdict="", home_team="A", away_team="B",
        match_league="Championship", home_xga_pm=1.2, away_xga_pm=1.2,
        n_home_matches=20, n_away_matches=20,
        home_form="W W D L W", away_form="D D D D D",
    )["over_under"]


def test_contradictory_direction_is_flipped_to_match_its_probability():
    # λ_sum = 2.7 ≥ 2.65 → arah mentah "Over"; P(O2.5)=47 <50 → guard membalik ke
    # "Under" @ 53% (komplemennya di garis 2.5 yang sama).
    r = _select(_DIST_OVER_47, lam_home=1.4, lam_away=1.3)
    assert r["prediction"] == "Under"
    assert r["model_pct"] >= 50.0
    trace = r.get("rule_trace") or []
    assert any(e.get("rule") == "direction_probability_consistency" for e in trace), trace


def test_consistent_direction_is_left_alone():
    # KONTROL: λ_sum = 2.3 < 2.65 → arah "Under"; P(U2.5)=65 (>50) → tanpa flip.
    r = _select(_DIST_OVER_35, lam_home=1.2, lam_away=1.1)
    assert r["prediction"] == "Under"
    assert r["model_pct"] >= 50.0
    trace = r.get("rule_trace") or []
    assert not any(e.get("rule") == "direction_probability_consistency" for e in trace), trace


def test_emitted_pick_never_disagrees_with_its_own_probability():
    """Invarian intinya: arah yang diterbitkan selalu sisi yang model nilai ≥50%."""
    for dist, lh, la in (
        (_DIST_OVER_47, 1.4, 1.3),    # λ tinggi + P rendah → kontradiksi
        (_DIST_OVER_35, 1.2, 1.1),    # λ rendah + P tinggi → konsisten
        (_DIST_OVER_35, 1.4, 1.3),    # λ tinggi + P rendah (sisi Over)
    ):
        r = _select(dist, lam_home=lh, lam_away=la)
        assert r["model_pct"] >= 50.0, (dist, lh, la, r["prediction"], r["model_pct"])
