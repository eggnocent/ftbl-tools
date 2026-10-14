"""Gerbang "minimal 10 laga" yang dihapus 2026-10-14 (kebijakan operator).

Konteks: xG/xGA musim berjalan harus dipakai apa adanya tanpa minimal laga. Tiga
gerbang dicabut:
  1. NB di `ensemble` (`n_matches < 10` — dulu mematikan arm Negative-Binomial),
  2. advisory `_SAMPLE_LIMITED` (`sample < 10`) di `xg_quality`,
  3. tier MEDIUM data-quality (`mp_min < 10`) di `prediction_service`.

Penjaga yang bersifat DATA tetap ada dan diuji di sini juga:
  - `variance <= mean` → Poisson (bukan overdispersed),
  - `sample < minimum_matches` → blocking `SAMPLE_TOO_SMALL`,
  - `mp_min < 5` → tier LOW (diuji di `test_data_quality_seasonal_blend.py`).
"""
from backend.core.math.ensemble import _compute_ensemble_markets
from backend.core.prediction.xg_quality import assess_xg_evidence


def _markets(**kw):
    return _compute_ensemble_markets(
        1.5, 1.2, is_cup=False, match_league="Serie A", **kw
    )


def test_nb_is_used_with_thin_sample_when_variance_is_overdispersed():
    out = _markets(var_home=3.0, var_away=2.5, n_matches=4)
    assert out["model_used"] == "NegBinomial+DixonColes"


def test_nb_still_falls_back_when_variance_is_not_overdispersed():
    """Penjaga data yang tersisa: variance <= mean → Poisson."""
    out = _markets(var_home=1.0, var_away=1.0, n_matches=4)
    assert out["model_used"] == "Poisson+DixonColes"


def test_nb_used_for_mature_sample_too():
    out = _markets(var_home=3.0, var_away=2.5, n_matches=20)
    assert out["model_used"] == "NegBinomial+DixonColes"


def _xg_stats(samples: int) -> dict:
    return {
        "matches_played": 12,
        "xg_per_match": 1.5,
        "xg_home_pm": 1.6,
        "xg_away_pm": 1.4,
        "_current_xg_matches": samples,
        "_current_score_matches": 12,
        "_current_xg_age_days": 7,
        "_current_matches_since_xg": 0,
    }


def test_thin_xg_sample_no_longer_emits_sample_limited():
    evidence = assess_xg_evidence(_xg_stats(4), "home", minimum_matches=3)
    assert not any(
        code.endswith("_SAMPLE_LIMITED") for code in evidence["advisory_reason_codes"]
    )
    assert evidence["blocking_reason_codes"] == []


def test_blocking_thin_sample_guard_is_kept():
    evidence = assess_xg_evidence(_xg_stats(2), "home", minimum_matches=3)
    assert "XG_HOME_SAMPLE_TOO_SMALL" in evidence["blocking_reason_codes"]
