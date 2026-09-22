import pytest

from backend.core.best_bet_forward_metrics import promotion_gate, summarize


def test_summary_uses_flat_stake_profit_and_exposure():
    summary = summarize([
        {"profit_units": 0.9, "active_odds": 2.0, "clv": 0.03, "brier": 0.2},
        {"profit_units": -1.0, "active_odds": 2.1, "clv": -0.01, "brier": 0.3},
    ])
    assert summary.settled_picks == 2
    assert summary.coverage == 1.0
    assert summary.roi == pytest.approx(-0.05)
    assert summary.execution_rate == 1.0


def _row(*, profit=0.2, clv=0.02, brier=0.20, market_brier=0.25, odds=2.0):
    return {"profit_units": profit, "active_odds": odds, "clv": clv,
            "brier": brier, "market_brier": market_brier}


def _robust(n, **kw):
    # Brier model 0,20 < Brier pasar 0,25 → model menang atas harga.
    return summarize([_row(**kw)] * n)


def _legacy(n=1000, **kw):
    kw.setdefault("profit", 0.1)
    kw.setdefault("clv", 0.01)
    kw.setdefault("brier", 0.22)
    return summarize([_row(**kw)] * n)


def test_promotion_is_blocked_until_dual_evidence_exists():
    # Di bawah ambang match → diblokir.
    decision = promotion_gate(_robust(99), _legacy())
    assert not decision.eligible
    assert "INSUFFICIENT_FORWARD_MATCHES" in decision.reasons


def test_promotion_default_match_bar_is_100_after_budget_review():
    """Default 1000 → 100 (2026-09-20, alasan anggaran).

    Dikunci di sini supaya ambangnya tak bergeser diam-diam: 100 sampel sudah
    cukup untuk lolos, 99 belum. Kalau bar-nya dinaikkan lagi, test ini memerah
    dan pemanggil dipaksa membaca ulang konsekuensinya.
    """
    assert promotion_gate(_robust(99), _legacy()).eligible is False
    assert promotion_gate(_robust(100), _legacy()).eligible is True


def test_eligible_matches_bar_is_overridable_for_budget_changes():
    # Ambang bisa ditimpa eksplisit tanpa mengedit kode — mis. bila anggaran pulih
    # dan bar perlu dinaikkan lagi. (Di n=99 yang memblokir adalah `minimum_picks`,
    # bukan matches, jadi override diuji ke arah menaikkan bar.)
    raised = promotion_gate(_robust(100), _legacy(), minimum_matches=150)
    assert raised.eligible is False
    assert "INSUFFICIENT_FORWARD_MATCHES" in raised.reasons


def test_calibration_evidence_is_required_not_optional():
    """Dulu `brier` selalu None → cek CALIBRATION_DEGRADED praktis mati.

    Cukup match & pick, tapi label biner hanya sedikit → tetap diblokir, karena
    gate tak boleh mengklaim punya bukti kalibrasi yang sebenarnya tak ada.
    """
    rows = [_row()] * 10
    rows += [_row(brier=None, market_brier=None)] * 90
    robust = summarize(rows)
    assert robust.calibration_picks == 10          # hanya yang ber-label biner
    decision = promotion_gate(robust, _legacy())
    assert not decision.eligible
    assert "CALIBRATION_EVIDENCE_MISSING" in decision.reasons


def test_calibration_is_head_to_head_over_the_same_picks():
    """Brier model & pasar harus dari himpunan pick yang SAMA.

    Baris yang punya Brier model tapi tak punya Brier pasar tidak boleh ikut —
    kalau tidak, "model kalah dari pasar" bisa muncul dari komposisi sampel.
    """
    rows = [_row(brier=0.20, market_brier=0.25)] * 40
    rows += [_row(brier=0.99, market_brier=None)] * 60     # tak bisa dibandingkan
    s = summarize(rows)
    assert s.calibration_picks == 40
    assert s.brier == pytest.approx(0.20)
    assert s.market_brier == pytest.approx(0.25)


def test_model_significantly_worse_than_market_blocks():
    """Ujian kalibrasi sebenarnya: model harus mengalahkan HARGA.

    Selisih yang konsisten memburuk (di sini SD-nya nol) → batas bawah CI95 di
    atas nol → diblokir. Dua arm bisa sama-sama Brier≈0,25 (baseline tanpa skill)
    dan gate tetap 'lolos' kalau yang diuji cuma relative-vs-legacy.
    """
    robust = _robust(200, brier=0.26, market_brier=0.24)
    assert robust.brier_delta_ci_low == pytest.approx(0.02)
    decision = promotion_gate(robust, _legacy())
    assert not decision.eligible
    assert "MODEL_SIGNIFICANTLY_WORSE_THAN_MARKET" in decision.reasons


def test_point_estimate_worse_but_inside_noise_does_not_block():
    """KONTROL: selisih titik yang CI-nya mencakup nol BUKAN alasan memblokir.

    Ini bentuk "toleransi" yang tidak arbitrer: bukan ambang angka yang ditebak,
    melainkan selisih yang terbukti di luar derau.
    """
    rows = ([_row(brier=0.30, market_brier=0.10)] * 50      # +0,20
            + [_row(brier=0.10, market_brier=0.26)] * 50)   # −0,16 → mean +0,02
    robust = summarize(rows)
    assert robust.brier - robust.market_brier == pytest.approx(0.02)
    assert robust.brier_delta_ci_low < 0                    # CI mencakup nol
    decision = promotion_gate(robust, _legacy())
    assert decision.eligible is True
    assert "MODEL_SIGNIFICANTLY_WORSE_THAN_MARKET" not in decision.reasons


def test_calibration_degraded_still_flagged_when_evidence_exists():
    robust = _robust(200, brier=0.30, market_brier=0.20)
    legacy = _legacy(1000, brier=0.22)
    decision = promotion_gate(robust, legacy)
    assert "CALIBRATION_DEGRADED" in decision.reasons


def test_binary_brier_only_labels_outright_win_and_loss():
    """Push & half tak punya label biner — dikeluarkan, bukan diisi 0."""
    from backend.services.best_bet_forward_evaluation_service import _binary_brier

    assert _binary_brier(0.9, 1.9, 0.6) == pytest.approx(0.16)    # win  → (0,6−1)²
    assert _binary_brier(-1.0, 2.0, 0.6) == pytest.approx(0.36)   # loss → 0,6²
    assert _binary_brier(0.0, 2.0, 0.6) is None                   # push
    assert _binary_brier(0.45, 1.9, 0.6) is None                  # half win
    assert _binary_brier(-0.5, 1.9, 0.6) is None                  # half loss
    assert _binary_brier(-1.0, 2.0, None) is None                 # tanpa probabilitas model
