"""Plafon per-market harus bertahan melewati Platt + kontrak floor 1x2.

**Bug 3** — blok re-enforce pasca-Platt dulu hanya memulihkan cap GLOBAL
(NT / data-poor / early-season). `EdgeCap` (edge>20% → 0.55) dan `Cup-E` adalah
cap PER-MARKET dan tak terdaftar, sehingga Platt meregangkannya kembali dan
capnya lenyap dari angka yang dilaporkan. Terukur di match 23565:
`Platt_OU(0.55)=0.6279` vs `Platt_OU(0.60)=0.6521` — dua-duanya di-clamp cap
early-season 0.60, jadi EdgeCap benar-benar nol pengaruh.

**Bug 4** — floor global 0.52 TIDAK berlaku untuk `1x2`: sesudah floor,
`1x2.confidence` di-override jadi `P(pick)` apa adanya (sengaja — "Norway 41%
→ 0.41 = jujur"). CLAUDE.md sempat mengklaim "no prediction below 0.52" untuk
SEMUA market. Klaim dokumen yang tak diuji itulah yang membuatnya bisa basi
tanpa ketahuan → di sini dijadikan guard yang bisa dieksekusi.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.services.market_service import _python_select_markets

_LEAGUE = "Premier League"


def _poisson(*, p1x2=None, p_yes=50.0):
    return {
        "p1x2": p1x2 or {"home": 45.0, "draw": 28.0, "away": 27.0},
        "p_btts": {"yes": p_yes},
        "ou_table": {"1.5": 70.0, "2.5": 45.0, "3.5": 22.0},
        "at_table": {}, "ah_table": {}, "eu_table": {},
        "lambda_home": 1.5, "lambda_away": 1.4,
        "expected_margin": 0.2,
        "top_scores": [{"score": "1-0", "prob_pct": 9.0}],
        "p_1_1_pct": 12.0,
    }


def _run(pdata, odds=None, **kw):
    return _python_select_markets(
        poisson_data=pdata, market_odds=odds, h2h=[], turn1_verdict="",
        home_team="TeamA", away_team="TeamB", match_league=_LEAGUE,
        n_home_matches=30, n_away_matches=30,      # hindari cap early-season/data-poor
        **kw,
    )


# ── Bug 3 ────────────────────────────────────────────────────────────────────
# Vehicle-nya BTTS, bukan O/U: BTTS tak punya seleksi garis, jadi payload-nya
# deterministik. (Di O/U, seleksi garis mudah mendarat di garis tak-terkuotasi
# sehingga edge-nya di-nol-kan lebih dulu oleh semantik `executable` — kondisi
# EdgeCap tak pernah tercapai dan test-nya jadi menguji hal lain.)

_EDGE_EXTREME = dict(p_yes=88.0, home_btts_rate=0.30, away_btts_rate=0.30,
                     home_xga_pm=1.9, away_xga_pm=1.9)
_EDGE_NORMAL = dict(p_yes=75.0, home_btts_rate=0.55, away_btts_rate=0.55,
                    home_xga_pm=1.5, away_xga_pm=1.5)


def _btts(cfg):
    cfg = dict(cfg)
    return _run(_poisson(p_yes=cfg.pop("p_yes")), **cfg)


def test_edge_cap_survives_platt():
    """Edge ekstrem → conf FINAL tak boleh melebihi 0.55 walau Platt mengangkat.

    Tanpa fix, Platt meregangkan 0.55 kembali ke atas karena tak ada cap GLOBAL
    yang mengikat di payload ini (n_matches=30, liga biasa, bukan cup/NT).
    """
    r = _btts(_EDGE_EXTREME)["btts"]

    assert abs(r["edge"]) > 20.0, f"payload harus ber-edge ekstrem: {r['edge']}"
    assert r["confidence"] <= 0.55 + 1e-9, (
        f"EdgeCap tak bertahan melewati Platt: conf={r['confidence']} edge={r['edge']}"
    )


def test_extreme_reference_edge_is_excluded_from_best_bet(monkeypatch):
    from backend.core.math.ensemble import _compute_ensemble_markets
    from backend.services import market_service as _ms
    # Anchor OU dipatok MATI (λ=1.0). Dengan λ=0.5 dari .env produksi, `edge` di
    # laporan adalah setengah edge mentah (26.6 → 13.3), sehingga ambang ">20" di
    # bawah mengukur konfigurasi .env, bukan aturan cap yang sedang diuji.
    monkeypatch.setattr(_ms, '_OU_MARKET_ANCHOR_LAMBDA_CFG', 1.0)
    odds = {
        'totals': {'line': 2.5, 'over': 2.1, 'under': 1.705,
                   'implied_over': .4343, 'implied_under': .5657},
        'totals_lines': [{'line': 2.5, 'over': 2.1, 'under': 1.705,
                          'implied_over': .4343, 'implied_under': .5657,
                          'fetched_at': '2026-09-28T00:00:00'}],
        'fetched_at': '2026-09-28T00:00:00',
    }
    result = _run(_compute_ensemble_markets(.826, .582), odds=odds)
    assert result['over_under']['edge'] > 20
    assert result['over_under']['best_bet_edge_cap_excluded'] is True
    assert 'over_under' in result['bb_excluded_markets']


def test_normal_edge_is_not_capped():
    """Anti-over-fix: edge wajar TIDAK boleh ikut ter-clamp ke 0.55.

    Tanpa kontrol ini, implementasi yang meng-clamp semua market ke 0.55 juga
    akan lolos test di atas.
    """
    r = _btts(_EDGE_NORMAL)["btts"]

    assert abs(r["edge"]) <= 20.0, f"payload kontrol harus ber-edge wajar: {r['edge']}"
    assert r["confidence"] > 0.55, f"conf ter-clamp padahal edge wajar: {r}"


def test_best_bet_confidence_never_exceeds_its_market():
    """`best_bet` menyimpan SALINAN confidence — harus ikut di-clamp.

    Ketidaksinkronan `best_bet.confidence` vs `markets.<mkt>.confidence` persis
    cacat yang ditutup audit #7; re-enforce pasca-Platt tak boleh membukanya lagi.
    """
    res = _btts(_EDGE_EXTREME)
    bb = res.get("best_bet")
    if not bb or not bb.get("market"):
        import pytest
        pytest.skip("payload tak menghasilkan best_bet")
    mkt = res.get(bb["market"])
    assert mkt is not None, bb
    assert bb["confidence"] <= mkt["confidence"] + 1e-9, (bb, mkt["confidence"])


# ── 1X2 probability / confidence contract ───────────────────────────────────

def test_1x2_exposes_pick_probability_without_bypassing_risk_confidence():
    """P(pick) tetap dapat diaudit tanpa membocorkan floor/cap confidence."""
    res = _run(_poisson(p1x2={"home": 45.0, "draw": 24.0, "away": 31.0}),
               turn1_1x2="Away")
    r1x2 = res["1x2"]
    if r1x2["prediction"] != "Away" or r1x2.get("gated"):
        import pytest
        pytest.skip("payload tak menghasilkan pick Away yang un-gated")

    assert abs(r1x2["model_probability"] - 0.31) < 0.011, r1x2
    assert r1x2["confidence"] >= 0.52, r1x2["confidence"]
    assert r1x2["raw_confidence"] == r1x2["confidence"]
    assert r1x2.get("confidence_basis") == "risk_adjusted", r1x2


def test_other_markets_still_respect_the_global_floor():
    """Kontrol asimetri: floor 0.52 tetap berlaku untuk 5 market non-1x2."""
    res = _run(_poisson(p1x2={"home": 45.0, "draw": 24.0, "away": 31.0}),
               turn1_1x2="Away")
    for mkt in ("over_under", "asian_handicap", "eu_handicap", "btts", "double_chance"):
        assert res[mkt]["confidence"] >= 0.52 - 1e-9, (mkt, res[mkt]["confidence"])
