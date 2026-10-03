"""Snap AH ke kuotasi eksak terdekat (2026-08-09).

LATAR: selektor AH produksi memilih garis dari `ah_table` tanpa memedulikan
apakah bandar menguotasinya. Terukur di 33 match upcoming ber-ladder: **33/33**
target produksi TIDAK ada di ladder (dan `ah_forward_evaluations` mencatat arm
`legacy_production` 27/27 `MISSING_EXACT_QUOTE` vs `exact_shadow` 25/27 `VALID`).
Mekanismenya: model memilih ±0.25/±0.50/±0.75 sementara ladder 1xBet berisi
`0.0, ±1.0, ±1.5, −2.0…`. Akibatnya `edge` selalu tak diketahui → seluruh
konsumen ber-edge mati, dan garis yang direkomendasikan tak bisa dipasang.

Fix: sebelum mengikat harga, geser garis ke kuotasi eksak TERDEKAT di sisi yang
sama, memakai `select_target_matched_exact_ah` yang sudah ada (kebijakan
first-cutover yang sudah disepakati: pertahankan target-depth, batasi kontrak ke
garis terkuotasi; tie → handicap lebih dangkal → model probability lebih besar).

Yang dikunci di sini:
  1. garis pindah ke kuotasi eksak dan `execution_status` jadi EXECUTABLE
  2. `model_pct` DIHITUNG ULANG untuk garis snapped ← kontrol terpenting;
     mewarisi pct garis target = melaporkan probabilitas kontrak yang BERBEDA
     dari yang dipasang (kelas bug form-blend BTTS)
  3. SATUAN: `edge` dalam poin persen — bukan fraksi 0-1, bukan EV/odds
  4. sisi TIDAK PERNAH terbalik
  5. target yang SUDAH terkuotasi tak bergeser ← kontrol diskriminatif; tanpa
     ini, implementasi yang selalu memindahkan garis juga lolos hijau
  6. tanpa ladder → tetap tak executable, AH ter-gate (jalur suppress lama)
  7. `AH_SNAP_LEGACY=1` memulihkan perilaku lama
"""

import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from backend.services.market_service import _python_select_markets  # noqa: E402

# Ladder kasar yang mencerminkan 1xBet di korpus: bulat + setengah, TANPA quarter.
LADDER = [
    {"line": -1.0, "home": 1.95, "away": 1.85, "implied_home": 0.50, "implied_away": 0.50},
    {"line": 0.0, "home": 1.61, "away": 2.30, "implied_home": 0.558, "implied_away": 0.442},
    {"line": 1.0, "home": 1.30, "away": 3.40, "implied_home": 0.75, "implied_away": 0.25},
]


# Kandidat sisi Away dibangun dari kunci CERMIN (`-x`), bukan `+x` — tabel yang
# hanya berisi kunci `+` membuat `_valid_ah` KOSONG dan seleksi jatuh ke default
# `+0.25 / 52.0`. Versi pertama fixture ini melakukan itu, sehingga test-nya hijau
# tanpa pernah menguji seleksi kandidat sama sekali.
MARGIN_DIST = {"-2": 0.10, "-1": 0.20, "0": 0.28, "1": 0.24, "2": 0.18}

FULL_TABLE = {
    "+0.25": 58.0, "+0.50": 62.0, "+0.75": 66.0, "+1.00": 70.0,
    "-0.25": 42.0, "-0.50": 38.0, "-0.75": 34.0, "-1.00": 30.0,
    "+0.00": 50.0,
}

# Strong home favourite with an L* target at -0.75.  It gives the snap
# regression a meaningful *shallower* fallback (-0.50), rather than relying on
# the former (unsafe) behaviour of jumping an underdog +0.25 to +0.50.
STRONG_TABLE = {
    "-1.50": 45.0, "-1.25": 55.0, "-1.00": 62.0, "-0.75": 68.0,
    "-0.50": 74.0, "-0.25": 80.0, "+0.00": 85.0, "+0.25": 89.0,
    "+0.50": 92.0, "+0.75": 95.0,
}
STRONG_MARGIN_DIST = {
    "-3": 0.01, "-2": 0.03, "-1": 0.10, "0": 0.18, "1": 0.24,
    "2": 0.24, "3": 0.14, "4": 0.06,
}
SHALLOW_FALLBACK_LADDER = [
    {"line": -0.50, "home": 1.90, "away": 2.00, "implied_home": 0.51, "implied_away": 0.49},
]


def _poisson(ah_table, margin=0.20):
    # margin_distribution WAJIB — snap menghitung ulang model_pct darinya.
    return {
        "p1x2": {"home": 40.0, "draw": 25.0, "away": 35.0},
        "p_btts": {"yes": 45.0},
        "ou_table": {"1.5": 85.0, "2.5": 62.0, "3.5": 30.0},
        "at_table": {}, "ah_table": ah_table, "eu_table": {},
        "lambda_home": 1.3, "lambda_away": 1.1,
        "expected_margin": margin,
        "margin_distribution": MARGIN_DIST,
        "top_scores": [{"score": "1-0", "prob_pct": 9.0}],
        "p_1_1_pct": 10.0,
    }


def ah(ah_table, *, ladder=LADDER, margin=0.20):
    return _python_select_markets(
        poisson_data=_poisson(ah_table, margin),
        market_odds=({"spreads_lines": ladder} if ladder else None),
        h2h=[], turn1_verdict="", home_team="A", away_team="B",
        match_league="Championship", n_home_matches=20, n_away_matches=20,
    )["asian_handicap"]


def strong_favourite_ah(*, ladder, league="Championship"):
    poisson = _poisson(STRONG_TABLE, 1.40)
    poisson.update({
        "p1x2": {"home": 70.0, "draw": 18.0, "away": 12.0},
        "lambda_home": 2.4,
        "lambda_away": 0.6,
        "margin_distribution": STRONG_MARGIN_DIST,
    })
    return _python_select_markets(
        poisson_data=poisson,
        market_odds={"spreads_lines": ladder},
        h2h=[], turn1_verdict="", home_team="A", away_team="B",
        match_league=league, n_home_matches=20, n_away_matches=20,
    )["asian_handicap"]


# ── 1-2. snap terjadi & pct dihitung ulang ──────────────────────────────────

def test_snap_moves_to_quoted_line_and_becomes_executable():
    r = strong_favourite_ah(ladder=SHALLOW_FALLBACK_LADDER)
    assert r["execution_status"] == "EXECUTABLE"
    assert r["side"] == "Home"
    assert float(r["line"]) == -0.50
    assert r["target_line"] == "-0.75"
    assert r["entry_odds"] is not None and r["quote_source"] == "exact_ladder"
    assert r["selector_arm"] == "target_matched_exact_v2"
    assert r["edge_metric"] == "effective_cover_pp"
    assert r["was_snapped"] is True
    assert r["target_line"] != r["line"]
    assert r["depth_cap"] == 0.75
    assert r["snap_status"] == "FALLBACK_QUOTED"
    assert r["snap_fallback_used"] is True
    assert "MISSING_ALLOWED_EXACT_QUOTE" not in r["best_bet_hard_exclusion_reasons"]


def test_model_pct_is_recomputed_for_the_snapped_line():
    """Kontrol terpenting: pct harus milik kontrak yang BENAR-BENAR dipasang.

    Diuji dengan menurunkan nilai yang BENAR dari `margin_distribution` untuk
    garis hasil snap, bukan sekadar "berbeda dari `ah_table`" — versi pertama
    test ini memakai `not in table.values()`, yang lolos/gagal karena kebetulan
    angka dan tak menyatakan apa pun tentang kebenaran nilainya.
    """
    from backend.core.prediction.ah_margin_surface import (
        effective_cover_probability,
        settlement_probabilities,
    )

    r = strong_favourite_ah(ladder=SHALLOW_FALLBACK_LADDER)
    probs = settlement_probabilities(STRONG_MARGIN_DIST, r["side"], float(r["line"]))
    expected = effective_cover_probability(probs, float(r["line"])) * 100
    assert r["model_pct"] == pytest.approx(expected, abs=0.11), (
        f"model_pct={r['model_pct']} bukan probabilitas garis {r['side']} {r['line']} "
        f"(seharusnya {expected:.1f}) — kemungkinan diwarisi dari ah_table"
    )


# ── 3. satuan ───────────────────────────────────────────────────────────────

def test_edge_is_percentage_points_not_fraction_or_ev():
    """`edge` produksi = pct − implied dalam POIN PERSEN.

    Modul surface mengembalikan fraksi 0-1 dan punya field `edge` yang artinya
    EV/odds. Menukarnya menggeser setiap gate ber-edge dua orde besaran.
    """
    r = strong_favourite_ah(ladder=SHALLOW_FALLBACK_LADDER)
    assert r["edge"] is not None and r["implied_pct"] is not None
    assert r["edge"] == pytest.approx(r["model_pct"] - r["implied_pct"], abs=0.11)
    assert abs(r["edge"]) > 0.001 or r["model_pct"] == r["implied_pct"]
    assert 0.0 < r["model_pct"] <= 100.0, "model_pct harus persen, bukan fraksi"
    assert 0.0 < r["implied_pct"] <= 100.0


# ── 4. sisi tak pernah terbalik ─────────────────────────────────────────────

@pytest.mark.parametrize("margin,expect_side", [(0.20, "Home"), (-0.20, "Away")])
def test_snap_never_flips_side(margin, expect_side):
    """Sisi mengikuti margin model, termasuk margin kecil; snap tak boleh membaliknya."""
    r = ah(FULL_TABLE, margin=margin)
    assert r["side"] == expect_side


# ── 5. KONTROL DISKRIMINATIF: target yang sudah terkuotasi tak bergeser ─────

def test_already_quoted_target_is_left_alone():
    """Tanpa test ini, implementasi yang SELALU memindahkan garis juga lolos hijau.

    Ladder dibuat memuat persis garis yang akan dipilih target-depth (±0.25),
    jadi snap seharusnya no-op.
    """
    lad = [
        {"line": -0.25, "home": 1.90, "away": 1.90, "implied_home": 0.50, "implied_away": 0.50},
        {"line": 0.25, "home": 1.80, "away": 2.00, "implied_home": 0.53, "implied_away": 0.47},
    ]
    r = ah(FULL_TABLE, ladder=lad)
    assert abs(float(r["line"])) == 0.25, f"garis bergeser ke {r['line']} padahal sudah diquote"
    assert r["execution_status"] == "EXECUTABLE"


def test_snap_does_not_use_zero_main_quote_as_fallback():
    result = _python_select_markets(
        poisson_data=_poisson(FULL_TABLE, 0.20),
        market_odds={
            "spreads": {
                "line": 0.0,
                "home": 1.61,
                "away": 2.30,
                "implied_home": 0.558,
                "implied_away": 0.442,
            },
        },
        h2h=[],
        turn1_verdict="",
        home_team="A",
        away_team="B",
        match_league="Championship",
        n_home_matches=20,
        n_away_matches=20,
    )

    ah_result = result["asian_handicap"]
    assert ah_result["execution_status"] == "MISSING_ALLOWED_EXACT_QUOTE"
    assert float(ah_result["line"]) == -0.25
    assert ah_result["entry_odds"] is None
    assert ah_result["quote_source"] == "missing"
    assert ah_result["snap_status"] == "NO_ALLOWED_QUOTE"
    assert ah_result["snap_policy_rejections"] == {"ZERO_LINE_FORBIDDEN": 1}


def test_normal_club_depth_cap_refuses_only_deeper_quote():
    r = strong_favourite_ah(ladder=[
        {"line": -1.25, "home": 2.10, "away": 1.70, "implied_home": 0.45, "implied_away": 0.55},
    ])

    assert r["execution_status"] == "MISSING_ALLOWED_EXACT_QUOTE"
    assert r["target_line"] == "-0.75"
    assert r["line"] == "-0.75"
    assert r["entry_odds"] is None
    assert r["depth_cap"] == 0.75
    assert r["snap_status"] == "NO_ALLOWED_QUOTE"
    assert r["snap_policy_rejections"] == {"OUTSIDE_DEPTH_CAP": 1}
    assert r["best_bet_hard_exclusion_reasons"] == ["MISSING_ALLOWED_EXACT_QUOTE"]


def test_nt_extreme_mismatch_can_execute_explicit_deep_quote():
    r = strong_favourite_ah(
        league="FIFA World Cup",
        ladder=[
            {"line": -1.25, "home": 2.10, "away": 1.70, "implied_home": 0.45, "implied_away": 0.55},
        ],
    )

    assert r["execution_status"] == "EXECUTABLE"
    assert r["side"] == "Home"
    assert r["line"] == "-1.25"
    assert r["target_line"] == "-1.25"
    assert r["depth_cap"] == 2.75
    assert r["snap_status"] == "TARGET_QUOTED"


def test_fwb_disagreement_flip_is_quarantined_as_shadow_not_production():
    ladder = [
        {"line": -0.25, "home": 2.10, "away": 1.92, "implied_home": 0.48, "implied_away": 0.52},
        *[dict(item) for item in LADDER],
    ]
    for item in ladder:
        if item["line"] == 0.0:
            item.update({"home": 1.61, "away": 2.63, "implied_home": 0.62, "implied_away": 0.38})

    result = _python_select_markets(
        poisson_data=_poisson(FULL_TABLE, 0.20),
        market_odds={"spreads_lines": ladder},
        h2h=[], turn1_verdict="", turn1_ah_side="Home", turn1_ah_conv="strong",
        home_team="A", away_team="B", match_league="Championship",
        n_home_matches=20, n_away_matches=20,
        ah_direction_policy="legacy_underdog_diagnostic", legacy_diagnostic_authorized=True,
    )["asian_handicap"]

    # Explicit legacy replay retains Away; the old
    # 5-8pp FwB flip is preserved only as an auditable counterfactual.
    assert result["side"] == "Away"
    assert result["fwb_policy_shadow"]["fwb_action"] == "FLIP"
    assert result["fwb_policy_shadow"]["side"] == "Home"
    assert "FWB_DISAGREEMENT_SKIP" not in result["best_bet_hard_exclusion_reasons"]
    assert result["gated"] is False
    assert result["best_bet_line_policy_shadow_eligible"] is False


def test_production_line_never_exceeds_depth_cap_after_snap():
    """Bug audit 2026-08-09: cap tak boleh dilampaui hanya karena kuotasi lebih dalam.

    Snap produksi boleh memindahkan garis, tapi hasil akhirnya WAJIB masih di dalam
    `depth_cap`. Diuji untuk kasus "hanya kuotasi lebih dalam" (harus no-bet) dan
    "ada kuotasi lebih dangkal" (harus snap ke dangkal, bukan dalam).
    """
    deep_only = [
        {"line": -1.25, "home": 2.10, "away": 1.70, "implied_home": 0.45, "implied_away": 0.55},
    ]
    mixed = [
        {"line": -1.25, "home": 2.10, "away": 1.70, "implied_home": 0.45, "implied_away": 0.55},
        {"line": -0.50, "home": 1.90, "away": 2.00, "implied_home": 0.51, "implied_away": 0.49},
    ]
    for ladder in (deep_only, mixed):
        r = strong_favourite_ah(ladder=ladder)
        assert abs(float(r["line"])) <= r["depth_cap"] + 1e-9, (
            f"line={r['line']} melampaui depth_cap={r['depth_cap']}"
        )
    assert strong_favourite_ah(ladder=deep_only)["snap_status"] == "NO_ALLOWED_QUOTE"


# ── 6. tanpa ladder → tetap tak executable & ter-gate ───────────────────────

def test_no_ladder_stays_unexecutable_and_gated():
    r = ah(FULL_TABLE, ladder=None)
    assert r["execution_status"] == "NO_AH_QUOTES"
    assert r["edge"] is None and r["entry_odds"] is None
    assert r["gated"] is True


# ── 7. killswitch ───────────────────────────────────────────────────────────

def test_legacy_killswitch_restores_pre_snap_behaviour():
    """Subprocess: `_AH_SNAP_LEGACY` dibaca saat import."""
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "from tests.test_ah_exact_quote_snap import ah, FULL_TABLE\n"
        "r = ah(FULL_TABLE)\n"
        "print(r['execution_status'], r['line'])\n"
    ) % os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {**os.environ, "AH_SNAP_LEGACY": "1"}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, env=env,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert out.returncode == 0, out.stderr[-600:]
    assert "MISSING_EXACT_QUOTE" in out.stdout, (
        f"killswitch tak memulihkan perilaku lama: {out.stdout!r}"
    )
