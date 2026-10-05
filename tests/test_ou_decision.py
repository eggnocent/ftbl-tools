"""Invariant interface `estimate_ou` (deep module O/U, arm ou_v2).

Test menembak lewat interface, bukan internal: arah selalu sepakat dengan
probabilitas terkalibrasi, edge diturunkan dari p_calibrated, fail-closed saat
tanpa quote, dan abstain saat edge tipis.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.prediction.ou_decision import (  # noqa: E402
    OuCalibration,
    OuEvidence,
    OuLine,
    OuMarket,
    estimate_ou,
    settle_line_side,
)

# P(Over 2.5) = 0.20; pasar 2.5 seimbang (devig 0.50).
_DIST_LOW = {"0": 0.20, "1": 0.30, "2": 0.30, "3": 0.20}
# P(Over 2.5) = 0.70
_DIST_HIGH = {"0": 0.05, "1": 0.10, "2": 0.15, "3": 0.30, "4": 0.40}
_EVEN = OuMarket((OuLine(2.5, 2.0, 2.0, 0.50),))


def test_side_always_matches_calibrated_probability():
    # Invarian #1: arah = sisi dengan p_calibrated >= 0.5, diberbagai bobot.
    for w in (0.0, 0.25, 0.5, 0.75, 1.0):
        for dist in (_DIST_LOW, _DIST_HIGH):
            r = estimate_ou(OuEvidence(dist), _EVEN, config=OuCalibration(model_weight=w))
            assert r.side in ("Over", "Under")
            assert r.p_calibrated >= 0.5, (w, dist, r)
            # Over dipilih hanya bila p_cal_over >= 0.5 (konsisten dgn internal trace)
            line_rec = r.trace["lines"][0]
            assert (r.side == "Over") == (line_rec["p_cal_over"] >= 0.5)


def test_edge_is_derived_from_calibrated_probability_and_devig():
    r = estimate_ou(OuEvidence(_DIST_LOW), _EVEN, config=OuCalibration(model_weight=1.0))
    # p_cal_over = 0.20 -> Under, p_side = 0.80, implied = 0.50, edge = 0.30
    assert r.side == "Under"
    assert r.p_calibrated == pytest.approx(0.80)
    assert r.edge == pytest.approx(0.30)


def test_market_weight_pulls_probability_toward_devig():
    # model 0.70 Over, pasar 0.50 -> w=0.5 memberi 0.60 (>0.5, tetap Over)
    r = estimate_ou(OuEvidence(_DIST_HIGH), _EVEN, config=OuCalibration(model_weight=0.5))
    assert r.side == "Over"
    assert r.p_calibrated == pytest.approx(0.60)


def test_no_quote_is_fail_closed():
    r = estimate_ou(OuEvidence(_DIST_LOW), OuMarket(()))
    assert r.eligible is False
    assert r.abstain_reason == "NO_EXACT_QUOTE"
    assert r.side is None and r.line is None


def test_no_distribution_is_fail_closed():
    r = estimate_ou(OuEvidence({}), _EVEN)
    assert r.eligible is False and r.abstain_reason == "NO_DISTRIBUTION"


def test_thin_edge_abstains():
    # model == pasar -> edge 0 -> abstain (fail-closed)
    r = estimate_ou(OuEvidence(_DIST_LOW), _EVEN, config=OuCalibration(model_weight=0.0))
    assert r.eligible is False
    assert r.abstain_reason == "EDGE_BELOW_ABSTAIN"


def test_line_selection_picks_max_edge_and_respects_line_filter():
    dist = {"0": 0.05, "1": 0.10, "2": 0.15, "3": 0.35, "4": 0.20, "5": 0.15}
    # P(>2.5)=0.70 → Over edge 0.20 ; P(>3.5)=0.35 → Under edge 0.15 → max = 2.5
    market = OuMarket((OuLine(2.5, 2.0, 2.0, 0.50), OuLine(3.5, 2.0, 2.0, 0.50)))
    r = estimate_ou(OuEvidence(dist), market, config=OuCalibration(model_weight=1.0, lines=(2.5, 3.5)))
    assert r.line == 2.5
    # baris di luar `config.lines` diabaikan
    r2 = estimate_ou(OuEvidence(dist), OuMarket((OuLine(1.5, 2.0, 2.0, 0.5),)),
                     config=OuCalibration(lines=(2.5, 3.5)))
    assert r2.eligible is False and r2.abstain_reason == "NO_ELIGIBLE_LINE"


def test_deterministic_same_inputs_same_output():
    a = estimate_ou(OuEvidence(_DIST_HIGH), _EVEN, config=OuCalibration(model_weight=0.5))
    b = estimate_ou(OuEvidence(_DIST_HIGH), _EVEN, config=OuCalibration(model_weight=0.5))
    assert a == b


def test_settle_line_side_binary():
    assert settle_line_side("Over", 2.5, 2, 1) == 1
    assert settle_line_side("Over", 2.5, 1, 1) == 0
    assert settle_line_side("Under", 3.5, 1, 0) == 1
    assert settle_line_side("Under", 2.5, 3, 1) == 0
