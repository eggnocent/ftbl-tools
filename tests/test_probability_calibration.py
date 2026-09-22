"""Test matematika kalibrasi model-vs-pasar dan pemuatan korpusnya."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.eval.probability_calibration import (
    PRODUCTION_ARMS, SPREADS, TOTALS, CalibrationRow, anchored_brier, analyze,
    brier, brier_diff_diffs, edge_pct, exposure_sweep, load_calibration_rows,
    paired_bootstrap_ci, render_exposure, subsets,
)


def row(pm, pk, y, *, market=TOTALS, mid=1, gated=False, profit=0.0, arm=None,
        status="win", selection="Over"):
    return CalibrationRow(
        match_id=mid, market=market, selection=selection, outcome=y,
        model_prob=pm, market_prob=pk, profit=profit, odds=1.9,
        gated=gated, observed_at=f"2026-09-0{mid}T00:00:00",
    )


# ── matematika ───────────────────────────────────────────────────────────────

def test_brier_matches_hand_computation():
    rows = [row(0.8, 0.6, 1.0), row(0.3, 0.4, 0.0)]
    assert brier(rows, key="model_prob") == pytest.approx((0.04 + 0.09) / 2)
    assert brier(rows, key="market_prob") == pytest.approx((0.16 + 0.16) / 2)


def test_brier_rejects_empty():
    with pytest.raises(ValueError):
        brier([], key="model_prob")


def test_diff_is_model_minus_market_per_row():
    d = brier_diff_diffs([row(0.8, 0.6, 1.0)])
    assert d == [pytest.approx((0.8 - 1) ** 2 - (0.6 - 1) ** 2)]


def test_bootstrap_ci_degenerate_when_all_diffs_equal():
    lo, hi = paired_bootstrap_ci([0.25] * 40, iterations=500, seed=1)
    assert lo == pytest.approx(0.25)
    assert hi == pytest.approx(0.25)


def test_bootstrap_ci_brackets_the_mean():
    diffs = [0.1, 0.2, -0.05, 0.3, 0.15, 0.0, 0.22, -0.1, 0.08, 0.12]
    lo, hi = paired_bootstrap_ci(diffs, iterations=2000, seed=7)
    m = sum(diffs) / len(diffs)
    assert lo <= m <= hi
    assert lo < hi


def test_bootstrap_rejects_empty():
    with pytest.raises(ValueError):
        paired_bootstrap_ci([])


def test_anchored_brier_endpoints_are_the_originals():
    rows = [row(0.8, 0.6, 1.0, mid=1), row(0.2, 0.5, 0.0, mid=2)]
    assert anchored_brier(rows, 0.0) == pytest.approx(brier(rows, key="model_prob"))
    assert anchored_brier(rows, 1.0) == pytest.approx(brier(rows, key="market_prob"))


def test_anchored_brier_rejects_out_of_range():
    rows = [row(0.8, 0.6, 1.0)]
    for bad in (-0.01, 1.01, 2.0):
        with pytest.raises(ValueError):
            anchored_brier(rows, bad)


def test_anchoring_improves_brier_when_market_is_better():
    # model overconfident, pasar lebih dekat ke kebenaran → makin ke pasar makin baik
    rows = [row(0.9, 0.6, 1.0, mid=1), row(0.85, 0.55, 0.0, mid=2),
            row(0.9, 0.58, 1.0, mid=3), row(0.88, 0.6, 0.0, mid=4)]
    vals = [anchored_brier(rows, lam) for lam in (0.0, 0.5, 1.0)]
    assert vals[0] > vals[1] > vals[2]


# ── analisis ─────────────────────────────────────────────────────────────────

def test_analyze_flags_market_significantly_better():
    rows = [row(0.95, 0.6, 1.0 - (i % 2), mid=i + 1, profit=0.5) for i in range(60)]
    report = analyze(rows, market=TOTALS, subset="semua", iterations=800, seed=3)
    assert report is not None
    assert report.n == 60
    assert report.brier_diff > 0
    assert report.market_significantly_better is True
    assert set(report.anchored) == {0.0, 0.25, 0.5, 0.75, 1.0}


def test_analyze_roi_significance_flag():
    losing = [row(0.6, 0.6, 0.0, mid=i + 1, profit=-1.0) for i in range(50)]
    r1 = analyze(losing, market=TOTALS, subset="diterbitkan", iterations=400, seed=5)
    assert r1.roi == pytest.approx(-1.0)
    assert r1.roi_significant is True

    flat = [row(0.6, 0.6, 0.0, mid=i + 1, profit=0.0) for i in range(50)]
    r2 = analyze(flat, market=TOTALS, subset="diterbitkan", iterations=400, seed=5)
    assert r2.roi_significant is False


def test_analyze_returns_none_for_empty_subset():
    assert analyze([], market=TOTALS, subset="gated") is None


def test_subsets_partition_every_row():
    rows = [row(0.6, 0.6, 1.0, mid=i + 1, gated=(i % 2 == 0)) for i in range(7)]
    parts = subsets(rows)
    assert len(parts["semua"]) == 7
    assert len(parts["diterbitkan"]) + len(parts["gated"]) == 7
    assert {id(r) for r in parts["diterbitkan"]}.isdisjoint({id(r) for r in parts["gated"]})


# ── sweep exposure per λ ─────────────────────────────────────────────────────

def test_edge_pct_is_model_minus_market():
    assert edge_pct(row(0.60, 0.55, 1.0)) == pytest.approx(5.0)


def test_exposure_sweep_threshold_scales_as_floor_over_lambda():
    rows = [row(0.65, 0.60, 1.0, mid=1, profit=1.0),   # edge 5.0pp → lolos di semua λ
            row(0.63, 0.60, 0.0, mid=2, profit=-1.0),   # edge 3.0pp
            row(0.62, 0.60, 0.0, mid=3, profit=-1.0)]   # edge 2.0pp
    sweep = {e.lam: e for e in exposure_sweep(rows, floor_pct=1.5,
                                              lambdas=(0.25, 0.5, 1.0))}
    assert sweep[1.0].threshold_pct == pytest.approx(1.5)
    assert sweep[0.5].threshold_pct == pytest.approx(3.0)
    assert sweep[0.25].threshold_pct == pytest.approx(6.0)

    assert sweep[1.0].n_kept == 3 and sweep[1.0].n_dropped == 0
    assert sweep[0.5].n_kept == 2 and sweep[0.5].n_dropped == 1
    assert sweep[0.25].n_kept == 0 and sweep[0.25].n_dropped == 3


def test_exposure_sweep_reports_roi_of_kept_and_dropped():
    rows = [row(0.65, 0.60, 1.0, mid=1, profit=2.0),   # edge 5.0 → kept di λ=0.5
            row(0.62, 0.60, 0.0, mid=2, profit=-1.0)]   # edge 2.0 → dropped di λ=0.5
    e = exposure_sweep(rows, floor_pct=1.5, lambdas=(0.5,))[0]
    assert e.n_kept == 1 and e.roi_kept == pytest.approx(2.0)
    assert e.n_dropped == 1 and e.roi_dropped == pytest.approx(-1.0)


def test_exposure_sweep_zero_floor_leaves_set_unchanged():
    rows = [row(0.60, 0.50, 1.0, mid=1), row(0.40, 0.50, 0.0, mid=2)]
    for e in exposure_sweep(rows, floor_pct=0.0):
        assert e.n_kept == 1  # tanda edge tak berubah → hanya edge>=0 yang lolos
        assert e.n_dropped == 1


def test_exposure_sweep_rejects_lambda_out_of_range():
    for bad in (0.0, -0.5, 1.5):
        with pytest.raises(ValueError):
            exposure_sweep([row(0.6, 0.5, 1.0)], floor_pct=1.5, lambdas=(bad,))


def test_render_exposure_mentions_lambda_and_floor():
    text = render_exposure(TOTALS, 1.5, exposure_sweep([row(0.6, 0.55, 1.0)],
                                                       floor_pct=1.5, lambdas=(0.5,)))
    assert "floor=1.50%" in text
    assert "0.50" in text
    assert "3.00%" in text


# ── pemuatan korpus (db palsu) ───────────────────────────────────────────────

class _Q:
    def __init__(self, rows):
        self._rows = rows

    def filter(self, *a, **k):
        return self

    def all(self):
        return self._rows


class _DB:
    def __init__(self, by_model):
        self._by = by_model

    def query(self, model):
        return _Q(self._by.get(model, []))


class _Raw:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _raw(mid, arm, status="win", gated=False, pm=0.6, pk=0.5, created="2026-09-01T00:00:00"):
    return _Raw(match_id=mid, selector_arm=arm, settlement_result=status, is_gated=gated,
                model_probability=pm, entry_devig_implied_prob=pk, profit_units=1.0,
                entry_odds=1.9, created_at=created, side="Home", direction="Over")


def _db_with(ah_rows, ou_rows):
    from backend.models.database import AhForwardEvaluation, OuForwardEvaluation
    return _DB({AhForwardEvaluation: ah_rows, OuForwardEvaluation: ou_rows})


def test_load_keeps_only_production_arms():
    prod = PRODUCTION_ARMS[SPREADS][0]
    db = _db_with([_raw(1, prod), _raw(2, "price_aware_shadow_v1")], [])
    rows = load_calibration_rows(db)
    assert [r.match_id for r in rows] == [1]


def test_load_excludes_push_and_unknown():
    prod = PRODUCTION_ARMS[SPREADS][0]
    db = _db_with([_raw(1, prod, status="push"), _raw(2, prod, status="win"),
                   _raw(3, prod, status="half_loss")], [])
    got = {r.match_id: r.outcome for r in load_calibration_rows(db)}
    assert got == {2: 1.0, 3: 0.0}  # push = 0 TIDAK dimasukkan


def test_load_dedupes_keeping_latest_observation():
    prod = PRODUCTION_ARMS[SPREADS][0]
    db = _db_with([
        _raw(1, prod, created="2026-09-01T00:00:00", pm=0.55),
        _raw(1, prod, created="2026-09-05T00:00:00", pm=0.75),
        _raw(1, prod, created="2026-09-03T00:00:00", pm=0.65),
    ], [])
    rows = load_calibration_rows(db)
    assert len(rows) == 1
    assert rows[0].model_prob == pytest.approx(0.75)


def test_load_all_arms_mode_skips_filter():
    db = _db_with([_raw(1, "price_aware_shadow_v1"), _raw(2, "anything")], [])
    rows = load_calibration_rows(db, arms_by_market={SPREADS: None, TOTALS: None})
    assert sorted(r.match_id for r in rows) == [1, 2]


def test_load_market_scoped_to_requested_markets():
    prod = PRODUCTION_ARMS[SPREADS][0]
    db = _db_with([_raw(1, prod)], [_raw(2, PRODUCTION_ARMS[TOTALS][0])])
    rows = load_calibration_rows(db, arms_by_market={SPREADS: (prod,)})
    assert [r.market for r in rows] == [SPREADS]
