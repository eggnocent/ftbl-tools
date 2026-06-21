"""Tests for candidate market universe audit (Phase 28.5).

Covers _build_market_audit() and --include-market-audit flag on run().
"""
from __future__ import annotations

import json
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

import pytest

_NOW = datetime(2026, 6, 21, 10, 0, 0, tzinfo=timezone.utc)
_KICKOFF_IN_5H = _NOW + timedelta(hours=5)

# ── Minimal odds fixture ───────────────────────────────────────────────────────
_ODDS_MINIMAL = {
    "h2h": {
        "home": 2.10, "draw": 3.40, "away": 3.20,
        "implied_home": 0.46, "implied_draw": 0.29, "implied_away": 0.25,
    },
    "totals": {"line": 2.5, "over": 1.85, "under": 1.95,
                "implied_over": 0.53, "implied_under": 0.47},
    "btts": {"home_odds": 1.80, "away_odds": 2.05,
              "implied_yes": 0.54, "implied_no": 0.46},
    "fetched_at": _NOW.isoformat(),
}

# ── Full odds fixture with totals_lines ladder ────────────────────────────────
_ODDS_FULL = {
    "h2h": {
        "home": 2.10, "draw": 3.40, "away": 3.20,
        "implied_home": 0.46, "implied_draw": 0.29, "implied_away": 0.25,
    },
    "totals": {"line": 2.5, "over": 1.85, "under": 1.95,
                "implied_over": 0.53, "implied_under": 0.47},
    "totals_lines": [
        {"line": 0.5, "over": 1.10, "under": 6.50,
         "implied_over": 0.90, "implied_under": 0.15},
        {"line": 1.5, "over": 1.40, "under": 2.90,
         "implied_over": 0.69, "implied_under": 0.34},
        {"line": 2.5, "over": 1.85, "under": 1.95,
         "implied_over": 0.53, "implied_under": 0.47},
        {"line": 3.5, "over": 3.10, "under": 1.35,
         "implied_over": 0.32, "implied_under": 0.74},
        {"line": 4.5, "over": 7.50, "under": 1.09,
         "implied_over": 0.13, "implied_under": 0.92},
    ],
    "spreads_lines": [
        {"line": -1.5, "home": 2.80, "away": 1.45,
         "implied_home": 0.35, "implied_away": 0.69},
        {"line": -0.5, "home": 1.60, "away": 2.30,
         "implied_home": 0.62, "implied_away": 0.43},
    ],
    "double_chance": {"1X": 1.20, "X2": 1.50, "12": 1.10},
    "btts": {"home_odds": 1.80, "away_odds": 2.05,
              "implied_yes": 0.54, "implied_no": 0.46},
    "fetched_at": _NOW.isoformat(),
}

_PIT_OK = {
    "available": True, "lambda_home": 1.2, "lambda_away": 1.0,
    "lambda_source": "compute_production_compatible_lambda_pit",
    "dc_applied": True, "opponent_adjustment_applied": True,
}


def _call_audit(odds_summary=None, lh=1.2, la=1.0, required_edge=0.05):
    from backend.tools.freeze_shadow_candidate_evidence import _build_market_audit
    return _build_market_audit(
        match_id=999,
        home_team="Home",
        away_team="Away",
        lh=lh,
        la=la,
        odds_summary=odds_summary or _ODDS_MINIMAL,
        required_edge=required_edge,
    )


def _mk_match(mid=1):
    m = MagicMock()
    m.id = mid
    m.home_team = f"H{mid}"
    m.away_team = f"A{mid}"
    m.match_date = _KICKOFF_IN_5H.replace(tzinfo=None)
    m.status = "scheduled"
    m.league = "FIFA World Cup"
    m.home_score = None
    m.away_score = None
    return m


def _patched_run(matches, odds_sum=None, include_market_audit=True, **kwargs):
    from backend.tools import freeze_shadow_candidate_evidence as mod
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = matches
    db.query.return_value.filter.return_value.first.return_value = None
    with patch("backend.tools.freeze_shadow_candidate_evidence._get_nt_leagues",
               return_value={"FIFA World Cup"}), \
         patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.freeze_shadow_candidate_evidence.get_odds_summary",
               return_value=odds_sum or _ODDS_FULL), \
         patch("backend.tools.freeze_shadow_candidate_evidence._production_pit_lambda",
               return_value=_PIT_OK), \
         patch("backend.tools.freeze_shadow_candidate_evidence._aware_v",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None), \
         patch("backend.tools.freeze_shadow_candidate_evidence._utc_now",
               return_value=_NOW):
        return mod.run(
            dry_run=True,
            include_market_audit=include_market_audit,
            **kwargs,
        )


# ── 1. _build_market_audit returns required keys ─────────────────────────────

def test_audit_output_keys():
    audit = _call_audit()
    assert "match_id" in audit
    assert "fixture" in audit
    assert "funnel" in audit
    assert "accounting" in audit
    assert "evaluated_markets" in audit
    assert "not_evaluated_markets" in audit
    assert "raw_market_inventory" in audit
    assert "rejection_summary" in audit


# ── 2. Raw inventory: minimal odds produces 7 selections ─────────────────────
# h2h×3 + totals 2.5×2 + btts×2 = 7; no AH, no DC in minimal

def test_raw_inventory_minimal_count():
    audit = _call_audit(_ODDS_MINIMAL)
    raw = audit["raw_market_inventory"]
    # 3 (h2h) + 2 (totals O/U 2.5 — totals fallback) + 2 (btts) = 7
    assert len(raw) == 7


# ── 3. Raw inventory: full odds with ladder has correct count ─────────────────
# h2h×3 + totals_lines 5×2 + spreads 2×2 + dc 3 + btts×2 = 20

def test_raw_inventory_full_count():
    audit = _call_audit(_ODDS_FULL)
    raw = audit["raw_market_inventory"]
    expected = 3 + (5 * 2) + (2 * 2) + 3 + 2  # h2h + O/U ladder + AH + DC + btts
    assert len(raw) == expected


# ── 4. Selector evaluates exactly 7 markets ──────────────────────────────────

def test_selector_evaluates_7():
    audit = _call_audit(_ODDS_FULL)
    ev = audit["evaluated_markets"]
    assert len(ev) == 7  # h2h×3 + O/U 2.5×2 + btts×2


# ── 5. 1x2 selections in evaluated_markets ───────────────────────────────────

def test_evaluated_contains_1x2():
    audit = _call_audit()
    ev_markets = {(e["market"], e["selection"]) for e in audit["evaluated_markets"]}
    assert ("1x2", "Home") in ev_markets
    assert ("1x2", "Draw") in ev_markets
    assert ("1x2", "Away") in ev_markets


# ── 6. O/U 2.5 in evaluated, O/U 3.5 in not_evaluated ───────────────────────

def test_ou_25_evaluated_35_not():
    audit = _call_audit(_ODDS_FULL)
    ev_sel = {(e["market"], e["line"]) for e in audit["evaluated_markets"]}
    not_ev_sel = {(e["market"], e["line"]) for e in audit["not_evaluated_markets"]
                  if e["market"] == "over_under"}
    assert ("over_under", 2.5) in ev_sel
    assert ("over_under", 3.5) in not_ev_sel
    assert ("over_under", 0.5) in not_ev_sel


# ── 7. AH in not_evaluated_markets (not model scope) ─────────────────────────

def test_ah_in_not_evaluated():
    audit = _call_audit(_ODDS_FULL)
    ne_markets = {e["market"] for e in audit["not_evaluated_markets"]}
    assert "asian_handicap" in ne_markets


# ── 8. Double chance in not_evaluated_markets ─────────────────────────────────

def test_dc_in_not_evaluated():
    audit = _call_audit(_ODDS_FULL)
    ne_markets = {e["market"] for e in audit["not_evaluated_markets"]}
    assert "double_chance" in ne_markets


# ── 9. Final status correctness ───────────────────────────────────────────────
# With lh=1.2, la=1.0 at required_edge=0.05, check that status is ELIGIBLE or REJECTED

def test_final_status_values():
    audit = _call_audit(_ODDS_FULL, required_edge=0.05)
    for e in audit["evaluated_markets"]:
        assert e["final_status"] in ("ELIGIBLE", "REJECTED"), f"Bad status: {e}"


# ── 10. AH has NOT_SELECTOR_EVALUATED status ─────────────────────────────────

def test_ah_status_not_selector_evaluated():
    audit = _call_audit(_ODDS_FULL)
    ah_entries = [e for e in audit["not_evaluated_markets"]
                  if e["market"] == "asian_handicap"]
    assert len(ah_entries) > 0
    for e in ah_entries:
        assert e["final_status"] == "NOT_SELECTOR_EVALUATED"
        assert e["final_reason"] == "AH_NOT_IN_CANDIDATE_V1_SCOPE"


# ── 11. Funnel counts add up ──────────────────────────────────────────────────

def test_funnel_counts_add_up():
    audit = _call_audit(_ODDS_FULL)
    f = audit["funnel"]
    # raw_balanced: priceable + unsupported = total
    assert f["model_priceable_count"] + f["not_in_model_scope_count"] == f["raw_1xbet_market_count"]
    # selector_balanced: eligible + rejected = evaluated
    assert f["eligible_count"] + f["rejected_count"] == f["selector_evaluated_count"]


# ── 12. Accounting status OK when balanced ───────────────────────────────────

def test_accounting_ok():
    audit = _call_audit(_ODDS_FULL)
    assert audit["accounting"]["status"] == "OK"
    assert audit["accounting"]["raw_balanced"] is True
    assert audit["accounting"]["selector_balanced"] is True


# ── 13. run() with include_market_audit returns market_audit_summary ──────────

def test_run_includes_audit_summary():
    m = _mk_match(1)
    out = _patched_run([m], include_market_audit=True)
    assert "market_audit_summary" in out
    assert "market_audits" in out
    assert out["market_audit_summary"]["matches_with_audit"] == 1


# ── 14. run() without flag omits audit keys ────────────────────────────────────

def test_run_no_flag_omits_audit():
    m = _mk_match(2)
    out = _patched_run([m], include_market_audit=False)
    assert "market_audit_summary" not in out
    assert "market_audits" not in out


# ── 15. Aggregate rejection reasons populated ────────────────────────────────

def test_aggregate_rejection_reasons():
    m = _mk_match(3)
    # Use very high required_edge so all are rejected
    out = _patched_run([m], required_edge=0.99, include_market_audit=True)
    if "market_audit_summary" in out:
        agg = out["market_audit_summary"]["aggregate_rejection_reasons"]
        # All 7 selector-evaluated should be rejected
        total_rej = sum(agg.values())
        assert total_rej > 0


# ── 16. Audit JSON serializable ──────────────────────────────────────────────

def test_audit_json_serializable():
    m = _mk_match(4)
    out = _patched_run([m], include_market_audit=True)
    parsed = json.loads(json.dumps(out, default=str))
    assert "market_audit_summary" in parsed


# ── 17. model_can_price flag set correctly ────────────────────────────────────

def test_model_can_price_flags():
    audit = _call_audit(_ODDS_FULL)
    for r in audit["raw_market_inventory"]:
        mkt = r["normalized_market"]
        if mkt in ("1x2", "over_under", "btts"):
            assert r["model_can_price"] is True, f"{mkt} should be priceable"
        elif mkt in ("asian_handicap", "double_chance"):
            assert r["model_can_price"] is False, f"{mkt} should not be priceable"


# ── 18. in_candidate_selector flag set correctly ──────────────────────────────

def test_in_candidate_selector_flags():
    audit = _call_audit(_ODDS_FULL)
    for r in audit["raw_market_inventory"]:
        mkt = r["normalized_market"]
        sel = r.get("raw_selection", "")
        if mkt == "1x2" or mkt == "btts":
            assert r["in_candidate_selector"] is True
        elif mkt == "over_under":
            is_25 = r.get("line") == 2.5
            assert r["in_candidate_selector"] is is_25
        elif mkt in ("asian_handicap", "double_chance"):
            assert r["in_candidate_selector"] is False
