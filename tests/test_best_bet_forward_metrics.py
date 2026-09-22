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


def _robust(n):
    return summarize([{"profit_units": 0.2, "active_odds": 2.0, "clv": 0.02, "brier": 0.2}] * n)


def _legacy(n=1000):
    return summarize([{"profit_units": 0.1, "active_odds": 2.0, "clv": 0.01, "brier": 0.2}] * n)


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
    rows = [{"profit_units": 0.2, "active_odds": 2.0, "clv": 0.02, "brier": 0.2}] * 10
    rows += [{"profit_units": 0.2, "active_odds": 2.0, "clv": 0.02, "brier": None}] * 90
    robust = summarize(rows)
    assert robust.calibration_picks == 10
    decision = promotion_gate(robust, _legacy())
    assert not decision.eligible
    assert "CALIBRATION_EVIDENCE_MISSING" in decision.reasons


def test_calibration_degraded_still_flagged_when_evidence_exists():
    robust = summarize([{"profit_units": 0.2, "active_odds": 2.0, "clv": 0.02, "brier": 0.30}] * 100)
    legacy = summarize([{"profit_units": 0.1, "active_odds": 2.0, "clv": 0.01, "brier": 0.20}] * 1000)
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
