"""Uji fungsi murni shadow arm `ou_edge_ceiling_v1`.

Arm ini pembanding terukur (read-only), bukan jalur produksi. Test mengunci
semantik layar: hanya kontrak dengan edge diketahui dan ≤ ceiling yang diambil,
`fit_ceiling` memilih dari train (ROI terbesar, seri → ceiling terbesar), dan
statistik dasar benar.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.tools.ou_edge_ceiling_shadow import (  # noqa: E402
    brier,
    bootstrap_ci,
    edge_pp,
    fit_ceiling,
    roi_pct,
    select,
    win_pct,
)


def _row(model, market, profit, result="WIN"):
    return {"model_probability": model, "entry_devig_implied_prob": market,
            "profit_units": profit, "settlement_result": result}


def test_edge_pp_basic_and_missing():
    assert edge_pp(_row(0.65, 0.55, 0.8)) == pytest.approx(10.0)
    assert edge_pp(_row(0.55, 0.65, -1.0)) == pytest.approx(-10.0)
    assert edge_pp({"model_probability": None, "entry_devig_implied_prob": 0.5}) is None
    assert edge_pp({"model_probability": 0.5, "entry_devig_implied_prob": None}) is None


def test_select_only_takes_known_edge_at_or_below_ceiling():
    rows = [_row(0.65, 0.55, 1.0),   # +10pp
            _row(0.56, 0.55, 1.0),   # +1pp
            _row(0.55, 0.65, 1.0),   # -10pp
            {"model_probability": None, "entry_devig_implied_prob": 0.5,
             "profit_units": 1.0, "settlement_result": "WIN"}]  # edge unknown
    taken = select(rows, 5.0)
    assert len(taken) == 2                      # +1pp dan -10pp
    assert all(edge_pp(r) is not None and edge_pp(r) <= 5.0 for r in taken)


def test_fit_ceiling_picks_best_train_roi_and_tie_goes_loosest():
    # Kontrak edge besar rugi, edge kecil untung → ceiling ketat menang telak.
    train = [_row(0.75, 0.55, -1.0),   # +20pp rugi (dibuang oleh 3 & 10)
             _row(0.63, 0.55, -1.0),   # +8pp rugi (dibuang hanya oleh 3)
             _row(0.58, 0.55, 1.0),    # +3pp untung
             _row(0.56, 0.55, 1.0)]    # +1pp untung
    assert fit_ceiling(train, ceilings=(3.0, 10.0, 1000.0)) == 3.0
    # Semua sama → seri → ceiling terbesar (paling longgar).
    flat = [_row(0.60, 0.55, 1.0)]
    assert fit_ceiling(flat, ceilings=(5.0, 1000.0)) == 1000.0


def test_roi_win_brier_and_ci():
    rows = [_row(0.6, 0.5, 1.0, "WIN"), _row(0.7, 0.6, -1.0, "LOSS")]
    assert roi_pct(rows) == 0.0
    assert win_pct(rows) == 50.0
    # Brier model: (0.6-1)^2 + (0.7-0)^2 = 0.16 + 0.49 = 0.65 / 2 = 0.325
    assert abs(brier(rows, "model_probability") - 0.325) < 1e-9
    ci = bootstrap_ci([1.0, -1.0, 1.0, -1.0])
    assert ci is not None and len(ci) == 2 and ci[0] <= ci[1]
    assert roi_pct([]) is None
    assert win_pct([]) is None
    assert brier([], "model_probability") is None
