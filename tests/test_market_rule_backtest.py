"""Harness uji aturan pasar — settlement & gerbang.

Bagian yang paling penting diuji adalah SETTLEMENT: aturan yang tampak untung
hanya karena push/quarter-ball dihitung sebagai win/loss biner adalah cara paling
mudah menipu diri sendiri. Karena itu quarter (half-win/half-loss) dan whole-ball
(push) diuji eksplisit untuk totals maupun spreads.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from backend.core.eval.market_rule_backtest import (
    H2H, SPREADS, TOTALS, MIN_N, Bet, MarketView,
    _asian_outcome, _classify, _summary, backtest, bet_implied, render, settle,
)


def _view(mid=1, *, hs=0, as_=0, bm="1xbet", date=None,
          ou_line=None, over_odds=2.0, under_odds=2.0, over_prob=0.5,
          ah_line=None, ah_home_odds=2.0, ah_away_odds=2.0, ah_home_prob=0.5,
          h2h_odds=None, h2h_probs=None):
    return MarketView(
        match_id=mid, bookmaker=bm, league="Uji", match_date=date,
        home_team="H", away_team="A", home_score=hs, away_score=as_,
        ou_line=ou_line, ou_over_odds=over_odds if ou_line is not None else None,
        ou_under_odds=under_odds if ou_line is not None else None,
        ou_over_prob=over_prob if ou_line is not None else None,
        ah_line=ah_line, ah_home_odds=ah_home_odds if ah_line is not None else None,
        ah_away_odds=ah_away_odds if ah_line is not None else None,
        ah_home_prob=ah_home_prob if ah_line is not None else None,
        h2h_odds=h2h_odds, h2h_probs=h2h_probs,
    )


# ── 1. klasifikasi margin Asian ──────────────────────────────────────────────

@pytest.mark.parametrize("margin,expected", [
    (0.5, "win"), (1.0, "win"), (0.25, "half_win"), (0.0, "push"),
    (-0.25, "half_loss"), (-0.5, "loss"), (-1.0, "loss"),
])
def test_asian_margin_classification(margin, expected):
    assert _asian_outcome(margin) == expected


# ── 2. 1X2 ───────────────────────────────────────────────────────────────────

def test_h2h_win_and_loss():
    o = _view(hs=2, as_=1)
    assert settle(o, Bet(H2H, "home", 2.5)) == pytest.approx(1.5)
    assert settle(o, Bet(H2H, "away", 3.0)) == pytest.approx(-1.0)
    assert settle(_view(hs=1, as_=1), Bet(H2H, "draw", 3.2)) == pytest.approx(2.2)


# ── 3. totals: push, quarter, half ───────────────────────────────────────────

def test_totals_over_win_loss():
    assert settle(_view(hs=2, as_=1, ou_line=2.5, over_odds=2.0), Bet(TOTALS, "over", 2.0)) == pytest.approx(1.0)
    assert settle(_view(hs=1, as_=1, ou_line=2.5, over_odds=2.0), Bet(TOTALS, "over", 2.0)) == pytest.approx(-1.0)


def test_totals_under_win():
    assert settle(_view(hs=1, as_=1, ou_line=2.5, under_odds=1.9), Bet(TOTALS, "under", 1.9)) == pytest.approx(0.9)


def test_totals_whole_line_push_refunds():
    assert settle(_view(hs=2, as_=1, ou_line=3.0, over_odds=1.9), Bet(TOTALS, "over", 1.9)) == pytest.approx(0.0)


def test_totals_quarter_line_half_win_and_half_loss():
    # line 2.75, total 3 → margin +0.25 → half win
    assert settle(_view(hs=2, as_=1, ou_line=2.75, over_odds=2.0), Bet(TOTALS, "over", 2.0)) == pytest.approx(0.5)
    # line 2.25, total 2 → margin −0.25 → half loss
    assert settle(_view(hs=1, as_=1, ou_line=2.25, over_odds=2.0), Bet(TOTALS, "over", 2.0)) == pytest.approx(-0.5)


# ── 4. spreads: sisi favorit & underdog, quarter, push ───────────────────────

def test_spreads_home_cover_and_fail():
    assert settle(_view(hs=3, as_=1, ah_line=-1.5, ah_home_odds=1.9), Bet(SPREADS, "home", 1.9)) == pytest.approx(0.9)
    assert settle(_view(hs=2, as_=1, ah_line=-1.5, ah_home_odds=1.9), Bet(SPREADS, "home", 1.9)) == pytest.approx(-1.0)


def test_spreads_whole_line_push():
    assert settle(_view(hs=2, as_=1, ah_line=-1.0, ah_home_odds=1.95), Bet(SPREADS, "home", 1.95)) == pytest.approx(0.0)


def test_spreads_away_covers_when_losing_by_less_than_line():
    # home −1.5, home menang 2-1 → away +1.5 menang
    assert settle(_view(hs=2, as_=1, ah_line=-1.5, ah_away_odds=1.95), Bet(SPREADS, "away", 1.95)) == pytest.approx(0.95)


def test_spreads_quarter_line_half_win():
    # home −0.75, home menang 1-0 → base 1 − 0.75 = +0.25 → half win
    assert settle(_view(hs=1, as_=0, ah_line=-0.75, ah_home_odds=2.0), Bet(SPREADS, "home", 2.0)) == pytest.approx(0.5)


# ── 5. implied ───────────────────────────────────────────────────────────────

def test_bet_implied_reads_devigged_probability():
    assert bet_implied(_view(ou_line=2.5, over_prob=0.43), Bet(TOTALS, "over", 2.0)) == pytest.approx(0.43)
    assert bet_implied(_view(ou_line=2.5, over_prob=0.43), Bet(TOTALS, "under", 2.0)) == pytest.approx(0.57)
    assert bet_implied(_view(ah_line=-1.5, ah_home_prob=0.48), Bet(SPREADS, "away", 2.0)) == pytest.approx(0.52)
    assert bet_implied(_view(hs=1, as_=1), Bet(H2H, "home", 2.0)) is None  # tanpa h2h_probs


# ── 5b. kalibrasi push-aware (HDP) ───────────────────────────────────────────

def test_classify_recognises_every_asian_outcome():
    assert _classify(0.9, 1.9) == "win"
    assert _classify(-1.0, 1.9) == "loss"
    assert _classify(0.0, 1.9) == "push"
    assert _classify(0.45, 1.9) == "half_win"      # (1.9−1)/2
    assert _classify(-0.5, 1.9) == "half_loss"


def _pick(profit, *, odds=2.0, implied=0.5):
    from datetime import datetime
    from backend.core.eval.market_rule_backtest import SettledPick
    return SettledPick(market=SPREADS, selection="home", odds=odds, profit=profit,
                       implied=implied, bookmaker="1xbet", match_date=datetime(2026, 1, 1))


def test_push_aware_calibration_does_not_punish_asian_settlement():
    """KONTROL bug ini: push & half-win dulu bikin 'hit rate' < implied padahal
    pasar wajar — artefak yang sempat membuat cover favorit HDP terlihat
    over-priced (hit 43,7% vs implied 48,8%)."""
    picks = [
        _pick(1.0),    # win
        _pick(0.0),    # push  → dibuang dari penyebut
        _pick(0.5),    # half win → bernilai 0,5
        _pick(-1.0),   # loss
    ]
    s = _summary(picks)
    assert s["n_push"] == 1
    assert s["cover_pct"] == pytest.approx(50.0)     # (1 + 0,5) / (4 − 1)
    assert s["hit_pct"] == pytest.approx(50.0)       # mentah: 2 dari 4 profit>0
    assert s["implied_pct"] == pytest.approx(50.0)
    assert s["edge_pp"] == pytest.approx(0.0)


def test_all_pushes_yield_no_calibration_edge():
    s = _summary([_pick(0.0) for _ in range(5)])
    assert s["n_push"] == 5
    assert s["cover_pct"] is None and s["edge_pp"] is None


# ── 6. gerbang & keputusan ───────────────────────────────────────────────────

def _over_rule(v):
    return Bet(TOTALS, "over", v.ou_over_odds) if v.ou_line is not None else None


def _views_with_over_rate(n_over, n_under, *, bm="1xbet"):
    """Total 3 (over 2.5 menang) untuk n_over match, total 2 (kalah) untuk sisanya."""
    out, mid = [], 1
    for _ in range(n_over):
        out.append(_view(mid, hs=2, as_=1, bm=bm, ou_line=2.5, over_odds=2.0)); mid += 1
    for _ in range(n_under):
        out.append(_view(mid, hs=1, as_=1, bm=bm, ou_line=2.5, over_odds=2.0)); mid += 1
    return out


def test_small_sample_needs_more_data():
    r = backtest(_views_with_over_rate(MIN_N // 4, MIN_N // 4), _over_rule, label="kecil")
    assert r["verdict"]["decision"] == "NEEDS_MORE_DATA"
    assert r["overall"]["n"] < MIN_N


def test_negative_roi_is_rejected():
    # over hanya menang 40% → ROI negatif
    r = backtest(_views_with_over_rate(80, 120), _over_rule, label="rugi")
    assert r["overall"]["roi_pct"] < 0
    assert r["verdict"]["decision"] == "REJECT"


def test_positive_but_insignificant_is_rejected_not_adopted():
    """Inti harness: +5% pada n sedang TIDAK boleh jadi ADOPT.

    Ini persis kasus anomali 1xbet (+5,5%) yang gagal CI/uji-silang.
    """
    r = backtest(_views_with_over_rate(120, 100), _over_rule, label="+5%")
    assert r["overall"]["roi_pct"] > 0
    assert r["verdict"]["gates"]["significant"] is False
    assert r["verdict"]["decision"] != "ADOPT"


def test_consistent_across_bookmakers_and_time_can_pass():
    """Kontrol diskriminatif: aturan yang konsisten kuat HARUS bisa lolos."""
    from datetime import datetime, timedelta
    views, mid = [], 1
    base = datetime(2026, 1, 1)
    for bm in ("1xbet", "bet365"):
        for i in range(200):
            won = i % 5 != 0            # 80% menang → ROI besar & signifikan
            views.append(_view(mid, hs=2 if won else 1, as_=1, bm=bm,
                               date=base + timedelta(days=i),
                               ou_line=2.5, over_odds=2.0))
            mid += 1
    r = backtest(views, _over_rule, label="kuat")
    assert r["verdict"]["gates"]["cross_bookmaker"] is True
    assert r["verdict"]["gates"]["out_of_sample"] is True
    assert r["verdict"]["gates"]["significant"] is True
    assert r["verdict"]["decision"] == "ADOPT"


def test_single_bookmaker_cannot_pass_the_cross_bookmaker_gate():
    """Satu bandar ≠ bukti. Ini kesalahan yang membuat anomali 1xbet terlihat temuan."""
    r = backtest(_views_with_over_rate(160, 40), _over_rule, label="satu-bandar")
    assert r["overall"]["roi_pct"] > 0
    assert r["verdict"]["gates"]["cross_bookmaker"] is False
    assert r["verdict"]["decision"] != "ADOPT"


def test_render_does_not_crash_and_mentions_decision():
    r = backtest(_views_with_over_rate(60, 60), _over_rule, label="laporan")
    text = render(r)
    assert "laporan" in text and "REJECT" in text or "NEEDS_MORE_DATA" in text
    assert "[gerbang]" in text
