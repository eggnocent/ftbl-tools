"""
audit_shadow_probability_context.py — Phase 8.5

Per-match audit of shadow probability engine v2 context:
  - odds_context: is 1xBet available? source path? market count?
  - variance_context: valid? fallback? extreme?
  - dc_context: rho, source, competition_key
  - probability sensitivity: 4 scenarios (legacy/shadow × v1/v2)
  - BTTS shift detection

Shadow-only. No DB writes. No LLM. No production prediction changes.

Usage:
    venv/bin/python -m backend.tools.audit_shadow_probability_context \\
      --match-ids 15796,15789,15786,15787 \\
      --snapshot-json /tmp/shadow_prediction_snapshots.json \\
      --output-json /tmp/shadow_prob_context_audit.json
"""
from __future__ import annotations

import json
import logging
import argparse
from typing import Any

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.WARNING, format="%(levelname)-8s %(message)s")

_BOOKMAKER = "1xBet"
_SNAPSHOT_CACHE: dict[int, dict] = {}

# ── Snapshot loading ───────────────────────────────────────────────────────────

def load_snapshot_cache(path: str) -> None:
    with open(path) as f:
        rows = json.load(f)
    if isinstance(rows, dict) and "results" in rows:
        rows = rows["results"]
    if not isinstance(rows, list):
        rows = [rows]
    for r in rows:
        mid = r.get("match_id")
        if mid:
            _SNAPSHOT_CACHE[int(mid)] = r


def _get_legacy_lambda(match_id: int) -> tuple[float | None, float | None, str]:
    snap = _SNAPSHOT_CACHE.get(match_id, {})
    ll = snap.get("legacy_lambda", {})
    lh = ll.get("home") or ll.get("lambda_home")
    la = ll.get("away") or ll.get("lambda_away")
    if lh and la:
        return float(lh), float(la), "snapshot"
    return None, None, "missing"


def _get_shadow_lambda(match_id: int) -> tuple[float | None, float | None, str]:
    """Try to extract shadow v2 lambda from a prior evaluate or simulate output."""
    snap = _SNAPSHOT_CACHE.get(match_id, {})
    # Check for trace_v2 result or direct shadow_lambda key
    ltr = snap.get("lambda_trace_v2_result") or {}
    sl = ltr.get("shadow_lambda") or snap.get("shadow_lambda") or {}
    sh = sl.get("home") or sl.get("lambda_home")
    sa = sl.get("away") or sl.get("lambda_away")
    if sh and sa:
        return float(sh), float(sa), "snapshot_trace_v2"
    return None, None, "missing"


# ── Odds audit ────────────────────────────────────────────────────────────────

def get_odds_summary(match_id: int, db):
    """Wrapper — allows patching in tests."""
    from backend.services.odds_service import get_odds_summary as _gos
    return _gos(match_id, db)


def _audit_odds_context(match_id: int, db) -> dict:
    """Check 1xBet odds availability and surface issues."""
    issues: list[str] = []
    try:
        odds = get_odds_summary(match_id, db)
    except Exception as e:
        return {
            "available": False, "bookmaker": _BOOKMAKER,
            "source_path": "db_error", "market_count": 0,
            "snapshot_at": None, "implied_home": None,
            "vig_pct": None, "issues": [f"odds_service_error: {e}"],
        }
    if not odds:
        return {
            "available": False, "bookmaker": _BOOKMAKER,
            "source_path": "no_odds_in_db", "market_count": 0,
            "snapshot_at": None, "implied_home": None,
            "vig_pct": None, "issues": ["NO_1XBET_ODDS_AVAILABLE"],
        }

    h2h = odds.get("h2h") or {}
    totals_lines = odds.get("totals_lines") or []
    spreads_lines = odds.get("spreads_lines") or []
    btts_odds = odds.get("btts") or {}

    market_count = (
        (1 if h2h.get("implied_home") else 0)
        + len(totals_lines)
        + len(spreads_lines)
        + (1 if btts_odds.get("implied_yes") else 0)
    )

    if not h2h.get("implied_home"):
        issues.append("H2H_IMPLIED_MISSING")
    if market_count < 3:
        issues.append(f"LOW_MARKET_COUNT_{market_count}")

    return {
        "available": bool(h2h.get("implied_home")),
        "bookmaker": _BOOKMAKER,
        "source_path": "db_odds_service",
        "market_count": market_count,
        "snapshot_at": odds.get("scraped_at"),
        "implied_home": h2h.get("implied_home"),
        "implied_draw": h2h.get("implied_draw"),
        "implied_away": h2h.get("implied_away"),
        "vig_pct": h2h.get("vig_pct"),
        "totals_line_count": len(totals_lines),
        "spreads_line_count": len(spreads_lines),
        "btts_available": bool(btts_odds.get("implied_yes")),
        "issues": issues,
    }


# ── Variance context from DB ──────────────────────────────────────────────────

def _get_variance_context(db, match_id: int) -> dict:
    """Read variance from DB TeamStats for enrichment context."""
    try:
        from backend.tools.evaluate_graph_shadow_lambda import _enrich_stats_for_match_v2
        from backend.models.database import Match
        match = db.query(Match).filter(Match.id == match_id).first()
        if not match:
            return {"available": False, "source": "no_match_in_db", "home": {}, "away": {}}
        enriched = _enrich_stats_for_match_v2(db, match)
        hs = enriched.get("home_stats") or {}
        as_ = enriched.get("away_stats") or {}
        return {
            "available": bool(hs or as_),
            "source": "TeamStats_db",
            "home": {
                "var_overall": hs.get("var_goals_overall"),
                "var_home":    hs.get("var_goals_home"),
                "matches_played": hs.get("matches_played"),
            },
            "away": {
                "var_overall": as_.get("var_goals_overall"),
                "var_away":    as_.get("var_goals_away"),
                "matches_played": as_.get("matches_played"),
            },
        }
    except Exception as e:
        return {"available": False, "source": f"db_error: {e}", "home": {}, "away": {}}


# ── Sensitivity: 4 scenarios ──────────────────────────────────────────────────

def _simple_poisson_1x2(lam_h: float, lam_a: float) -> dict:
    """Compute 1x2/O2.5/BTTS via simple_poisson_v1 engine."""
    from backend.core.prediction.shadow_market_probs import compute_full_shadow_markets
    mkts = compute_full_shadow_markets(lam_h, lam_a)
    x12 = mkts.get("1x2", {})
    return {
        "engine": "simple_poisson_v1",
        "home_win": round(x12.get("home_win", 0), 4),
        "draw":     round(x12.get("draw", 0), 4),
        "away_win": round(x12.get("away_win", 0), 4),
        "over_2_5": round((mkts.get("totals") or {}).get("over_2_5", 0), 4),
        "btts_yes": round((mkts.get("btts") or {}).get("yes", 0), 4),
    }


def _shadow_v2_1x2(lam_h: float, lam_a: float, match_context: dict,
                    variance_context: dict) -> dict:
    """Compute 1x2/O2.5/BTTS via shadow_probability_engine_v2."""
    from backend.core.prediction.shadow_probability_engine_v2 import build_shadow_probabilities_v2
    hs = variance_context.get("home", {})
    as_ = variance_context.get("away", {})
    var_h = hs.get("var_overall") or hs.get("var_home")
    var_a = as_.get("var_overall") or as_.get("var_away")
    mp_h  = hs.get("matches_played")
    mp_a  = as_.get("matches_played")
    n_min = min(mp_h, mp_a) if (mp_h and mp_a) else (mp_h or mp_a)
    res = build_shadow_probabilities_v2(
        lambda_home=lam_h,
        lambda_away=lam_a,
        match_context=match_context,
        variance_context={"var_home": var_h, "var_away": var_a, "n_matches": n_min},
    )
    m = res["markets"]
    return {
        "engine": "shadow_probability_engine_v2",
        "home_win": m["1x2"]["home"],
        "draw":     m["1x2"]["draw"],
        "away_win": m["1x2"]["away"],
        "over_2_5": (m.get("totals") or {}).get("over_2_5", 0),
        "btts_yes": m["btts"]["yes"],
        "distribution": res["metadata"]["distribution"],
        "warnings": res["warnings"],
        "btts_diagnostics": res.get("btts_diagnostics", {}),
        "variance_context": res.get("variance_context", {}),
        "dc_context": res.get("dc_context", {}),
        "nb_params": res.get("nb_params"),
    }


def _build_sensitivity(leg_lam_h: float | None, leg_lam_a: float | None,
                        sha_lam_h: float | None, sha_lam_a: float | None,
                        match_context: dict, variance_context: dict) -> dict:
    """4-scenario sensitivity: legacy/shadow × v1/v2."""
    out: dict[str, Any] = {}

    if leg_lam_h and leg_lam_a:
        out["legacy_lambda_simple_poisson"] = _simple_poisson_1x2(leg_lam_h, leg_lam_a)
        out["legacy_lambda_engine_v2"]      = _shadow_v2_1x2(leg_lam_h, leg_lam_a, match_context, variance_context)
    else:
        out["legacy_lambda_simple_poisson"] = {"available": False}
        out["legacy_lambda_engine_v2"]      = {"available": False}

    if sha_lam_h and sha_lam_a:
        out["shadow_lambda_simple_poisson"] = _simple_poisson_1x2(sha_lam_h, sha_lam_a)
        out["shadow_lambda_engine_v2"]      = _shadow_v2_1x2(sha_lam_h, sha_lam_a, match_context, variance_context)
    else:
        out["shadow_lambda_simple_poisson"] = {"available": False}
        out["shadow_lambda_engine_v2"]      = {"available": False}

    # Main driver: which axis has bigger home_win shift?
    a_hw = (out.get("legacy_lambda_simple_poisson") or {}).get("home_win", 0)
    b_hw = (out.get("legacy_lambda_engine_v2") or {}).get("home_win", 0) or a_hw
    c_hw = (out.get("shadow_lambda_simple_poisson") or {}).get("home_win", 0) or a_hw
    lambda_shift_abs  = abs(c_hw - a_hw)  # λ effect (same engine)
    engine_shift_abs  = abs(b_hw - a_hw)  # engine effect (same λ)

    if lambda_shift_abs > engine_shift_abs:
        main_driver = "LAMBDA_SHADOW"
    elif engine_shift_abs > 0.002:
        main_driver = "ENGINE_VARIANCE_CONTEXT"
    else:
        main_driver = "LAMBDA_UNCHANGED_ENGINE_UNCHANGED"

    out["main_driver"] = main_driver
    out["lambda_shift_home_pp"] = round(lambda_shift_abs * 100, 2)
    out["engine_shift_home_pp"] = round(engine_shift_abs * 100, 2)
    return out


# ── Per-match audit ───────────────────────────────────────────────────────────

def audit_match(db, match_id: int) -> dict:
    from backend.models.database import Match
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        return {"match_id": match_id, "error": "MATCH_NOT_FOUND"}

    # Lambda from snapshot
    leg_lam_h, leg_lam_a, leg_src = _get_legacy_lambda(match_id)
    sha_lam_h, sha_lam_a, sha_src = _get_shadow_lambda(match_id)

    # Match context
    from backend.scraper.espn import NT_COMPETITIONS as _NT
    is_nt  = (match.league in _NT) if match.league else False
    is_cup = False  # WC/NT are treated as is_nt; cup is domestic knockout
    match_context = {"is_nt": is_nt, "is_cup": is_cup, "league": match.league}

    # Odds audit (read-only)
    odds_ctx = _audit_odds_context(match_id, db)

    # Variance context (read-only)
    var_ctx = _get_variance_context(db, match_id)

    # Sensitivity (4 scenarios)
    sensitivity = _build_sensitivity(
        leg_lam_h, leg_lam_a, sha_lam_h, sha_lam_a,
        match_context, var_ctx,
    )

    # Engine v2 full diagnostic on legacy lambda (if available)
    engine_v2_diagnostic: dict | None = None
    if leg_lam_h and leg_lam_a:
        leg_v2 = sensitivity.get("legacy_lambda_engine_v2") or {}
        engine_v2_diagnostic = {
            "distribution":     leg_v2.get("distribution"),
            "dc_context":       leg_v2.get("dc_context"),
            "variance_context": leg_v2.get("variance_context"),
            "nb_params":        leg_v2.get("nb_params"),
            "btts_diagnostics": leg_v2.get("btts_diagnostics"),
            "warnings":         leg_v2.get("warnings", []),
        }

    return {
        "match_id":  match_id,
        "fixture":   f"{match.home_team} vs {match.away_team}",
        "league":    match.league,
        "is_nt":     is_nt,
        "bookmaker": _BOOKMAKER,
        "lambda_source": {
            "legacy": {"home": leg_lam_h, "away": leg_lam_a, "source": leg_src},
            "shadow": {"home": sha_lam_h, "away": sha_lam_a, "source": sha_src},
        },
        "odds_context":          odds_ctx,
        "variance_from_db":      var_ctx,
        "engine_v2_diagnostic":  engine_v2_diagnostic,
        "sensitivity":           sensitivity,
        "used_for_final_prediction": False,
        "production_write":          False,
    }


# ── run / CLI ─────────────────────────────────────────────────────────────────

def run(match_ids: list[int], snapshot_json: str | None = None) -> dict:
    from backend.models.database import SessionLocal
    results = []
    errors = 0
    db = SessionLocal()
    try:
        for mid in match_ids:
            try:
                r = audit_match(db, mid)
            except Exception as e:
                logger.exception(f"[audit] match {mid} failed")
                r = {"match_id": mid, "error": str(e)}
                errors += 1
            results.append(r)
    finally:
        db.close()

    return {
        "tool": "audit_shadow_probability_context",
        "bookmaker": _BOOKMAKER,
        "used_for_final_prediction": False,
        "production_write": False,
        "match_count": len(match_ids),
        "error_count": errors,
        "results": results,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Audit shadow probability engine v2 context per match")
    ap.add_argument("--match-ids", required=True,
                    help="Comma-separated match IDs, e.g. 15796,15789")
    ap.add_argument("--snapshot-json", default=None,
                    help="Path to shadow_prediction_snapshots.json (for lambda values)")
    ap.add_argument("--output-json", default=None,
                    help="Write audit report to this path")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    match_ids = [int(x.strip()) for x in args.match_ids.split(",") if x.strip()]

    if args.snapshot_json:
        load_snapshot_cache(args.snapshot_json)

    report = run(match_ids)

    output = json.dumps(report, indent=2, default=str)
    if args.output_json:
        with open(args.output_json, "w") as f:
            f.write(output)
        print(f"[audit] Report written to {args.output_json}")
    else:
        print(output)

    for r in report["results"]:
        if "error" in r:
            print(f"  ERROR {r['match_id']}: {r['error']}")
            continue
        odds_ok = (r.get("odds_context") or {}).get("available", False)
        var_ok  = (r.get("variance_from_db") or {}).get("available", False)
        issues  = (r.get("odds_context") or {}).get("issues", [])
        sens    = r.get("sensitivity") or {}
        driver  = sens.get("main_driver", "?")
        warns   = (r.get("engine_v2_diagnostic") or {}).get("warnings", [])
        print(f"  {r['match_id']} {r['fixture']}: odds={'ok' if odds_ok else 'MISSING'}"
              f" var={'ok' if var_ok else 'MISSING'}"
              f" driver={driver}"
              + (f" issues={issues}" if issues else "")
              + (f" warns={warns}" if warns else ""))


if __name__ == "__main__":
    main()
