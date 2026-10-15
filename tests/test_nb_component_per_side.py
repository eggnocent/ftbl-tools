"""Komponen overdispersi NB dibangun PER SISI (fix bug penggandengan).

Bug yang ditutup: `use_nb = nb_params_home is not None and nb_params_away is not None`
membuang overdispersi sisi yang SAH begitu sisi lain punya variance ≤ mean (NB tidak
terdefinisi di sisi itu) — dan karena `not use_nb` memaksa `w_nb = 1.0`, seluruh
distribusi jatuh ke Poisson murni. Docstring modul dan komentar penjaganya menyebut
syarat itu per-sisi, dan `home_pmfs`/`away_pmfs` memang daftar pmf per sisi.

Kontrol diskriminatif (`test_legacy_flag_restores_all_or_nothing`) memastikan test ini
benar-benar memerah kalau perbaikannya dibalik.

Terukur pada korpus PIT-safe 281 laga (payload beku, `reports/experiments/
nb_dispersion_candidate_20261015.md`): 60 laga berubah, Δlog-loss -0.00557,
var(distribusi) +4.40%, mean tidak bergeser.
"""

import pytest

from backend.core.math import ensemble as ens
from backend.core.math.ensemble import _compute_ensemble_markets

LAM_HOME, LAM_AWAY = 1.9, 1.8
VAR_HOME_OVER = 2.5      # > lam_home → NB sah di sisi home
VAR_AWAY_UNDER = 1.6     # <= lam_away → NB TIDAK sah di sisi away


def _run(var_home=VAR_HOME_OVER, var_away=VAR_AWAY_UNDER):
    return _compute_ensemble_markets(LAM_HOME, LAM_AWAY, var_home=var_home, var_away=var_away)


def _moments(dist):
    values = {int(k): float(v) for k, v in dist.items()}
    total = sum(values.values())
    values = {k: v / total for k, v in values.items()}
    mean = sum(goals * p for goals, p in values.items())
    variance = sum((goals - mean) ** 2 * p for goals, p in values.items())
    return mean, variance


def test_one_overdispersed_side_keeps_its_nb_component():
    """Sisi yang variannya sah tidak boleh dibuang gara-gara sisi lain."""
    fixed = _run()
    assert "NegBinomial" in fixed["model_used"]
    assert "hybrid" in fixed["model_used"]
    total = sum(float(v) for v in fixed["total_distribution"].values())
    assert total == pytest.approx(1.0, abs=1e-9)
    assert 0.0 <= float(fixed["p_btts"]["yes"]) <= 100.0


def test_hybrid_widens_the_distribution_without_moving_the_mean(monkeypatch):
    """Properti yang dimaksud fix: lebar naik, mean tetap."""
    legacy = _run()
    monkeypatch.setattr(ens, "NB_COMPONENT_ALL_OR_NOTHING", True)
    all_or_nothing = _run()

    mean_hybrid, var_hybrid = _moments(legacy["total_distribution"])
    mean_flat, var_flat = _moments(all_or_nothing["total_distribution"])

    # Mean bergeser <1e-3 (terukur 4,3e-4): NB-nya sendiri mean-preserving (mean=r(1-p)/p=λ),
    # sisa pergeseran datang dari koreksi Dixon-Coles + pemotongan support di ekor baru.
    # Yang diuji: tidak ada pergeseran yang berarti, bukan nol sempurna.
    assert mean_hybrid == pytest.approx(mean_flat, abs=1e-3)
    assert var_hybrid > var_flat
    # overdispersion yang diabaikan sebelumnya cukup terasa, bukan pembulatan
    assert var_hybrid / var_flat > 1.05


def test_legacy_flag_restores_all_or_nothing(monkeypatch):
    """Kontrol diskriminatif: tanpa ini, regresi ke perilaku lama akan lolos."""
    monkeypatch.setattr(ens, "NB_COMPONENT_ALL_OR_NOTHING", True)
    legacy = _run()
    assert legacy["model_used"] == "Poisson+DixonColes"
    assert "NegBinomial" not in legacy["model_used"]


def test_both_sides_overdispersed_is_unchanged(monkeypatch):
    """Jalur NB normal tidak boleh bergeser sama sekali."""
    fixed = _run(var_home=2.5, var_away=2.4)
    assert fixed["model_used"] == "NegBinomial+DixonColes"
    monkeypatch.setattr(ens, "NB_COMPONENT_ALL_OR_NOTHING", True)
    legacy = _run(var_home=2.5, var_away=2.4)
    assert legacy["model_used"] == "NegBinomial+DixonColes"
    assert fixed["total_distribution"] == pytest.approx(legacy["total_distribution"], abs=1e-12)


def test_no_variance_stays_pure_poisson():
    result = _compute_ensemble_markets(LAM_HOME, LAM_AWAY, var_home=None, var_away=None)
    assert result["model_used"] == "Poisson+DixonColes"


def test_both_sides_underdispersed_stays_pure_poisson():
    """Variance ≤ mean di KEDUA sisi: tidak ada NB yang boleh dipaksakan."""
    result = _run(var_home=1.2, var_away=1.1)
    assert result["model_used"] == "Poisson+DixonColes"
