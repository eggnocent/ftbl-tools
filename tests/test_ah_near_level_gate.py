"""Gate garis level untuk AH (`|line| < 0,50`).

Latar terukur — `ah_forward_evaluations`, permukaan yang BENAR-BENAR boleh jadi
best-bet (`|line|<1,00`, bukan `Away +0,50`, ungated; n=265, ROI −14,1%):

    band |line| 0,00–0,49 : n=212  ROI −19,6%  CI95 [−31,2%, −8,0%]   ← signifikan
    band |line| 0,50–0,99 : n= 53  ROI  +7,6%  CI95 [−44,6%, +59,8%]

Negatif signifikan di KEDUA sisi (Away −22,6% [−39,7%, −5,5%]; Home −16,8%
[−32,7%, −1,0%]), dan di Agustus −26,6% [−40,0%, −13,2%].

Yang gate ini TIDAK lakukan: ia tidak membuat AH menguntungkan. Sisa permukaan
cuma +7,6% pada n=53 — tak terbukti. Yang dibeli adalah pembuangan komponen yang
terbukti rugi, plus keterukuran: gate ini men-set `gated`, beda dari exclusion
BB-only (`LINE_DEPTH_AT_LEAST_ONE`, `AWAY_PLUS_HALF`) yang tak terlihat oleh
`is_gated` sehingga efeknya mustahil diverifikasi dari tabel forward-eval.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import backend.services.market_service as ms

MARGIN_DIST = {"-2": 0.10, "-1": 0.20, "0": 0.28, "1": 0.24, "2": 0.18}

FULL_TABLE = {
    "+0.25": 58.0, "+0.50": 62.0, "+0.75": 66.0, "+1.00": 70.0,
    "-0.25": 42.0, "-0.50": 38.0, "-0.75": 34.0, "-1.00": 30.0,
    "+0.00": 50.0,
}

# Ladder yang menguotasikan garis level → seleksi mendarat di |line| < 0,50.
NEAR_LADDER = [
    {"line": 0.0, "home": 1.61, "away": 2.30, "implied_home": 0.558, "implied_away": 0.442},
    {"line": -0.25, "home": 1.80, "away": 2.10, "implied_home": 0.525, "implied_away": 0.475},
    {"line": 0.25, "home": 1.80, "away": 2.10, "implied_home": 0.525, "implied_away": 0.475},
]

STRONG_TABLE = {
    "-1.50": 45.0, "-1.25": 55.0, "-1.00": 62.0, "-0.75": 68.0,
    "-0.50": 74.0, "-0.25": 80.0, "+0.00": 85.0, "+0.25": 89.0,
    "+0.50": 92.0, "+0.75": 95.0,
}
STRONG_MARGIN_DIST = {
    "-3": 0.01, "-2": 0.03, "-1": 0.10, "0": 0.18, "1": 0.24,
    "2": 0.24, "3": 0.14, "4": 0.06,
}
# Menguotasikan −0,50 → |line| tepat 0,50, yaitu TEPI: harus TIDAK kena gate.
SHALLOW_LADDER = [
    {"line": -0.50, "home": 1.90, "away": 2.00, "implied_home": 0.51, "implied_away": 0.49},
]

_LOGGER = "backend.services.market_service"


def _ah(table, margin, ladder, *, margin_dist=MARGIN_DIST,
        p1x2=None, lambdas=(1.3, 1.1)):
    poisson = {
        "p1x2": p1x2 or {"home": 40.0, "draw": 25.0, "away": 35.0},
        "p_btts": {"yes": 45.0},
        "ou_table": {"1.5": 85.0, "2.5": 62.0, "3.5": 30.0},
        "at_table": {}, "ah_table": table, "eu_table": {},
        "lambda_home": lambdas[0], "lambda_away": lambdas[1],
        "expected_margin": margin,
        "margin_distribution": margin_dist,
        "top_scores": [{"score": "1-0", "prob_pct": 9.0}],
        "p_1_1_pct": 10.0,
    }
    return ms._python_select_markets(
        poisson_data=poisson,
        market_odds=({"spreads_lines": ladder} if ladder else None),
        h2h=[], turn1_verdict="", home_team="A", away_team="B",
        match_league="Championship", n_home_matches=20, n_away_matches=20,
    )["asian_handicap"]


def _near(monkeypatch, gate):
    monkeypatch.setattr(ms, "_AH_NEAR_LEVEL_GATE_CFG", gate)
    return _ah(FULL_TABLE, 0.20, NEAR_LADDER)


def _edge(monkeypatch, gate):
    monkeypatch.setattr(ms, "_AH_NEAR_LEVEL_GATE_CFG", gate)
    return _ah(STRONG_TABLE, 1.40, SHALLOW_LADDER, margin_dist=STRONG_MARGIN_DIST,
               p1x2={"home": 70.0, "draw": 18.0, "away": 12.0}, lambdas=(2.4, 0.6))


# ── gate menyala ─────────────────────────────────────────────────────────────

def test_near_level_line_is_gated_and_excluded_from_best_bet(monkeypatch, caplog):
    with caplog.at_level("INFO", logger=_LOGGER):
        r = _near(monkeypatch, 1)
    assert abs(float(r["line"])) < 0.50, r["line"]      # fixture benar-benar garis level
    assert r["gated"] is True
    assert r["confidence"] == 0.52
    assert "AH_NEAR_LEVEL_LINE_NO_EDGE" in r["best_bet_hard_exclusion_reasons"]
    assert r["best_bet_hard_eligible"] is False
    assert any("[AH-NearLevel]" in rec.getMessage() for rec in caplog.records)


def test_existing_gate_reason_is_not_overwritten(monkeypatch):
    """Konvensi repo: alasan gate PERTAMA yang bertahan.

    Di fixture ini pick sudah di-gate oleh aturan tier, jadi `gate_reason` HARUS
    tetap alasan itu — alasan baru masuk lewat daftar exclusion, bukan menimpanya.
    """
    r = _near(monkeypatch, 1)
    assert r["gate_reason"], "gate_reason harus terisi"
    assert r["gate_reason"] != "AH_NEAR_LEVEL_LINE_NO_EDGE", r["gate_reason"]
    assert "AH_NEAR_LEVEL_LINE_NO_EDGE" in r["best_bet_hard_exclusion_reasons"]


# ── kontrol: gate mati, dan tepi 0,50 ───────────────────────────────────────

def test_gate_off_adds_no_exclusion(monkeypatch):
    on = _near(monkeypatch, 1)
    off = _near(monkeypatch, 0)
    assert "AH_NEAR_LEVEL_LINE_NO_EDGE" in on["best_bet_hard_exclusion_reasons"]
    assert "AH_NEAR_LEVEL_LINE_NO_EDGE" not in off["best_bet_hard_exclusion_reasons"]


def test_mid_line_at_exactly_half_is_untouched(monkeypatch, caplog):
    """Kontrol diskriminatif: |line| = 0,50 TIDAK kena gate.

    Tanpa kasus tepi ini, implementasi yang selalu menyala — atau yang menulis
    `< 0.50` sebagai `<= 0.50` — tetap lolos hijau.
    """
    with caplog.at_level("INFO", logger=_LOGGER):
        r = _edge(monkeypatch, 1)
    assert abs(float(r["line"])) == 0.50, r["line"]
    assert "AH_NEAR_LEVEL_LINE_NO_EDGE" not in (r["best_bet_hard_exclusion_reasons"] or [])
    assert r["best_bet_hard_eligible"] is True
    assert not any("[AH-NearLevel]" in rec.getMessage() for rec in caplog.records)
