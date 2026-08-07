"""Guard untuk `backend/core/ah_settlement.py`.

Test yang PALING penting di file ini adalah `test_coarsening_matches_production_evaluator`:
ia menyapu seluruh kombinasi (side × garis × skor) dan menuntut hasil kasar modul
ini identik dengan `PredictionService._evaluate_prediction`. Tanpa itu, modul ini
menjadi sumber kebenaran KEDUA yang bebas menyimpang diam-diam — kelas bug yang
sudah berulang di repo ini (`_XGA_LEAGUES`, dua daftar cup, `eval_ah` duplikat).
"""

import pytest

from backend.core.ah_settlement import (
    AhSettlement, settle_ah, effective_rate, parse_selection,
    WIN, HALF_WIN, PUSH, HALF_LOSS, LOSS,
)

_LINES = [-2.0, -1.75, -1.5, -1.25, -1.0, -0.75, -0.5, -0.25,
          0.0, 0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0]
_SCORES = [(h, a) for h in range(5) for a in range(5)]


# ── Kontrak inti: modul ini penghalusan, bukan pesaing ────────────────────────

def test_coarsening_matches_production_evaluator():
    """Sweep menyeluruh, bukan spot-check: 2 sisi × 17 garis × 25 skor = 850 kasus."""
    from backend.services.prediction_service import PredictionService

    class _M:
        pass

    class _P:
        prediction_type = "asian_handicap"

    svc = PredictionService.__new__(PredictionService)  # tanpa __init__ (butuh DB)
    checked = 0
    for side in ("Home", "Away"):
        for line in _LINES:
            for hs, a_s in _SCORES:
                m, p = _M(), _P()
                m.home_score, m.away_score = hs, a_s
                p.prediction_value = f"{side} {line}"
                expected = svc._evaluate_prediction(m, p)
                got = settle_ah(side, line, hs, a_s).as_bool()
                assert got == expected, (
                    f"divergen di {side} {line} pada {hs}-{a_s}: "
                    f"modul={got} evaluator={expected}"
                )
                checked += 1
    assert checked == 850


def test_coarsening_is_not_vacuous():
    """Kontrol diskriminatif: sweep di atas harus benar-benar menemui KETIGA hasil.

    Tanpa ini, implementasi yang selalu mengembalikan True juga bisa lolos kalau
    korpus sweep-nya kebetulan berat sebelah.
    """
    seen = {settle_ah(s, l, h, a).as_bool()
            for s in ("Home", "Away") for l in _LINES for h, a in _SCORES}
    assert seen == {True, False, None}


# ── Semantik half ─────────────────────────────────────────────────────────────

def test_minus_quarter_draw_is_half_loss():
    """Inti bug: seri di garis −0.25 adalah half-LOSS, bukan kalah penuh."""
    s = settle_ah("Home", -0.25, 1, 1)
    assert s.outcome == HALF_LOSS
    assert (s.won_stake, s.risked_stake) == (0.0, 0.5)
    assert s.as_bool() is False  # evaluator produksi memang mencatatnya kalah


def test_plus_quarter_draw_is_half_win():
    """Sisi lain bug: seri di garis +0.25 adalah half-WIN, bukan menang penuh."""
    s = settle_ah("Home", 0.25, 1, 1)
    assert s.outcome == HALF_WIN
    assert (s.won_stake, s.risked_stake) == (0.5, 0.5)
    assert s.as_bool() is True


def test_half_outcomes_risk_only_half_the_stake():
    """Pembeda dari 'full-only': half TIDAK dibuang, ia dihitung separuh."""
    assert settle_ah("Home", -0.25, 1, 1).risked_stake == 0.5
    assert settle_ah("Home", 0.25, 1, 1).risked_stake == 0.5
    assert settle_ah("Home", -0.5, 1, 1).risked_stake == 1.0   # kalah penuh


def test_whole_line_push_risks_nothing():
    s = settle_ah("Home", 0.0, 2, 2)
    assert s.outcome == PUSH and s.risked_stake == 0.0 and s.as_bool() is None
    s2 = settle_ah("Away", 1.0, 2, 1)
    assert s2.outcome == PUSH and s2.risked_stake == 0.0


def test_full_win_and_full_loss():
    assert settle_ah("Home", -0.5, 3, 1).outcome == WIN
    assert settle_ah("Home", -0.5, 1, 3).outcome == LOSS
    assert settle_ah("Away", 0.5, 1, 1).outcome == WIN


def test_quarter_legs_never_split_win_and_loss():
    """Mengunci asumsi yang membuat cabang win+loss tak ditulis di modul.

    Kalau invarian ini pernah gugur, `settle_ah` akan diam-diam jatuh ke cabang
    PUSH terakhir dan salah menyettle — jadi ia diuji, bukan cuma dikomentari.
    """
    for side in ("Home", "Away"):
        for line in [l for l in _LINES if abs(abs(l) % 1 - 0.25) < 0.01
                     or abs(abs(l) % 1 - 0.75) < 0.01]:
            for hs, a_s in _SCORES:
                s = settle_ah(side, line, hs, a_s)
                assert s.outcome in (WIN, HALF_WIN, HALF_LOSS, LOSS), \
                    f"{side} {line} @ {hs}-{a_s} → {s.outcome}"


# ── effective_rate: sebanding lintas market ───────────────────────────────────

def test_effective_rate_reduces_to_hit_rate_for_binary_outcomes():
    """Syarat agar prior AH boleh dibandingkan dgn O/U/BTTS/DC di `_bb_scores`."""
    binary = [AhSettlement(WIN, 1.0, 1.0)] * 7 + [AhSettlement(LOSS, 0.0, 1.0)] * 3
    rate, won, risked = effective_rate(binary)
    assert (won, risked) == (7.0, 10.0)
    assert rate == pytest.approx(0.7)


def test_effective_rate_sits_between_the_two_naive_conventions():
    """15W / 10 half-loss / 6L — angka nyata `Home -0.25`, 90 hari."""
    rows = ([AhSettlement(WIN, 1.0, 1.0)] * 15
            + [AhSettlement(HALF_LOSS, 0.0, 0.5)] * 10
            + [AhSettlement(LOSS, 0.0, 1.0)] * 6)
    rate, _, _ = effective_rate(rows)
    evaluator = 15 / 31          # half-loss dihitung kalah penuh  = 48,4%
    full_only = 15 / 21          # half dibuang dari penyebut      = 71,4%
    assert evaluator < rate < full_only
    assert rate == pytest.approx(15 / 26)


def test_effective_rate_none_when_nothing_at_risk():
    assert effective_rate([AhSettlement(PUSH, 0.0, 0.0)] * 3)[0] is None
    assert effective_rate([])[0] is None


# ── Parsing & input rusak ─────────────────────────────────────────────────────

def test_parse_selection():
    assert parse_selection("Home -0.25") == ("Home", -0.25)
    assert parse_selection("Away +0.50") == ("Away", 0.5)
    for bad in ("", "Home", "Draw -0.5", "Home abc", None, "Home -0.5 extra"):
        assert parse_selection(bad) is None


def test_bad_input_returns_none_not_a_guess():
    assert settle_ah("Draw", -0.5, 1, 0) is None
    assert settle_ah("Home", "abc", 1, 0) is None
    assert settle_ah("Home", -0.5, None, 0) is None
