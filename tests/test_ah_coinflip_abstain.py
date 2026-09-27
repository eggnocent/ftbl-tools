"""Regression tests for the AH coin-flip abstain arm (default-off).

`AH_COINFLIP_ABSTAIN_MARGIN` (env) makes AH abstain when |expected_margin| is
below the threshold, instead of betting the marginal favorite at a shallow line.
Default 0 = off (production behavior unchanged).
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.core.math.ensemble import _compute_ensemble_markets
from backend.services import market_service as ms


def _run(lam_h, lam_a, monkeypatch, threshold):
    monkeypatch.setattr(ms, "_AH_COINFLIP_ABSTAIN_MARGIN", threshold)
    pdata = _compute_ensemble_markets(lam_h, lam_a)
    return ms._python_select_markets(
        pdata, None, [], "", "Home", "Away",
        match_league="Premier League", n_home_matches=30, n_away_matches=30,
    )


def test_coinflip_abstain_off_by_default(monkeypatch):
    """Default threshold 0 → arm off; AH never abstains."""
    r = _run(1.50, 1.48, monkeypatch, 0.0)
    ah = r["asian_handicap"]
    assert ah["coinflip_abstained"] is False


def test_coinflip_abstain_fires_for_small_margin(monkeypatch):
    """|margin| below threshold → abstain, conf collapsed, gate reason set."""
    r = _run(1.50, 1.48, monkeypatch, 0.15)  # margin ≈ 0.02 < 0.15
    ah = r["asian_handicap"]
    assert ah["coinflip_abstained"] is True
    assert ah["confidence"] <= 0.52 + 1e-9
    assert "AH-Coinflip-Abstain" in (ah.get("reasoning") or "") or ah.get("gated")


def test_coinflip_abstain_skips_large_margin(monkeypatch):
    """|margin| above threshold → AH selected normally, no abstain."""
    r = _run(1.80, 1.20, monkeypatch, 0.15)  # margin ≈ 0.6 >= 0.15
    ah = r["asian_handicap"]
    assert ah["coinflip_abstained"] is False


def test_coinflip_abstain_reason_not_overwritten_by_tier_gate(monkeypatch):
    """Abstain reason survives the later AH tier gate (or, not overwrite).

    A small-margin match also trips the AH confidence tier gate (pct < 58%, low
    edge).  The abstain is the stronger signal and must remain the gate reason;
    otherwise the forward audit cannot distinguish abstain from tier-collapse.
    """
    r = _run(1.50, 1.48, monkeypatch, 0.15)
    ah = r["asian_handicap"]
    assert ah["coinflip_abstained"] is True
    assert "AH-Coinflip-Abstain" in (ah.get("gate_reason") or "")
    assert "tier MED/LOW" not in (ah.get("gate_reason") or "")
