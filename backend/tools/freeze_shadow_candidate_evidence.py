"""
Freeze Shadow Candidate Evidence — Phase 27.

Manual CLI tool: scans upcoming matches and freezes pre-kickoff shadow
evidence for shadow_v2_pit_candidate_v1. Writes to shadow_candidate_evidence
table only. NEVER touches Prediction or Match.best_bet.

Usage (dry-run first, then actual):
  PYTHONPATH=. venv/bin/python -m backend.tools.freeze_shadow_candidate_evidence \\
    --candidate-contract shadow_v2_pit_candidate_v1 \\
    --from-now --hours-ahead 72 \\
    --freeze-window-min-hours 1 --freeze-window-max-hours 24 \\
    --dry-run --output-json /tmp/shadow_candidate_evidence_freeze_dry_run.json

  PYTHONPATH=. venv/bin/python -m backend.tools.freeze_shadow_candidate_evidence \\
    --candidate-contract shadow_v2_pit_candidate_v1 \\
    --from-now --hours-ahead 72 \\
    --freeze-window-min-hours 1 --freeze-window-max-hours 24 \\
    --output-json /tmp/shadow_candidate_evidence_freeze.json

Guardrails (hard):
  - No Prediction writes.
  - No Match.best_bet update.
  - No LLM call.
  - No calibration fitting.
  - No production activation.
  - uses_llm = False always.
  - quote_bound = True always.
  - snapshot_mode = FORWARD always.
  - Bookmaker must be 1xBet.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

# Imported inside run() to avoid circular imports, but exposed at module level
# so tests can patch backend.tools.freeze_shadow_candidate_evidence.get_odds_summary.
try:
    from backend.services.odds_service import get_odds_summary
except ImportError:
    get_odds_summary = None  # type: ignore

try:
    from backend.tools.replay_pit_safe_model_core import (
        _production_pit_lambda, _aware as _aware_v)
except ImportError:
    _production_pit_lambda = None  # type: ignore
    _aware_v = None  # type: ignore

try:
    from backend.core.prediction.shadow_candidate_contract import (
        get_candidate_contract, validate_shadow_candidate_contract)
except ImportError:
    get_candidate_contract = None  # type: ignore
    validate_shadow_candidate_contract = None  # type: ignore

_CANDIDATE_ID = "shadow_v2_pit_candidate_v1"
_BOOKMAKER = "1xBet"
_STALE_HOURS = 24.0
_ODDS_STALE_MINUTES = 90  # odds older than 90 min before freeze = stale signal

_NT_LEAGUES: set[str] = set()  # populated lazily

# Eligibility reason codes
_ELIGIBLE              = "ELIGIBLE"
_NO_1XBET_ODDS         = "NO_1XBET_ODDS"
_ODDS_STALE            = "ODDS_STALE"
_POST_KICKOFF_BLOCKED  = "POST_KICKOFF_BLOCKED"
_FREEZE_TOO_CLOSE      = "FREEZE_WINDOW_TOO_CLOSE"
_FREEZE_TOO_EARLY      = "FREEZE_WINDOW_TOO_EARLY"
_PIT_LAMBDA_BLOCKED    = "PIT_LAMBDA_BLOCKED"
_NO_EDGE               = "NO_EDGE_UNDER_CANDIDATE"
_NO_PRIMARY_THESIS     = "NO_PRIMARY_THESIS_CANDIDATE"
_DUPLICATE             = "DUPLICATE_EVIDENCE"
_CONTRACT_INVALID      = "CONTRACT_INVALID"
_UPSTREAM_BLOCKED      = "UPSTREAM_BLOCKED"
_INTERNAL_ERROR        = "INTERNAL_ERROR"


# ── Poisson helpers ───────────────────────────────────────────────────────────

def _poisson_pmf(k: int, lam: float) -> float:
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _probs_1x2(lh: float, la: float, dim: int = 7) -> dict:
    ph = sum(_poisson_pmf(h, lh) * _poisson_pmf(a, la)
             for h in range(dim) for a in range(dim) if h > a)
    pd = sum(_poisson_pmf(i, lh) * _poisson_pmf(i, la) for i in range(dim))
    pa = sum(_poisson_pmf(h, lh) * _poisson_pmf(a, la)
             for h in range(dim) for a in range(dim) if a > h)
    return {"home": round(ph, 4), "draw": round(pd, 4), "away": round(pa, 4)}


def _u25(lh: float, la: float) -> float:
    t = lh + la
    return math.exp(-t) * (1 + t + t * t / 2)


def _btts_yes(lh: float, la: float) -> float:
    return (1.0 - math.exp(-lh)) * (1.0 - math.exp(-la))


# ── Shadow V2 market selector (simplified) ───────────────────────────────────

def _shadow_v2_primary_thesis(
    probs: dict,
    u25_p: float,
    btts_p: float,
    odds_summary: dict,
    required_edge: float,
) -> dict | None:
    """Select primary thesis (highest edge above threshold). Shadow-only."""
    candidates: list[dict] = []

    # 1x2
    h2h = odds_summary.get("h2h", {})
    if h2h:
        for pick, key in [("Home", "home"), ("Draw", "draw"), ("Away", "away")]:
            implied = h2h.get(f"implied_{key}")
            raw = h2h.get(key)
            model_p = probs.get(key, 0.0)
            if implied and raw and model_p:
                edge = model_p - implied
                candidates.append({
                    "market": "1x2", "selection": pick,
                    "model_prob": model_p,
                    "devig_implied_prob": implied,
                    "raw_odds": raw,
                    "edge": round(edge, 4),
                    "passes_threshold": edge >= required_edge,
                    "line": None,
                })

    # Over/Under 2.5
    totals = odds_summary.get("totals", {})
    if totals:
        o25_implied = totals.get("implied_over")
        u25_implied = totals.get("implied_under")
        raw_over = totals.get("over")
        raw_under = totals.get("under")
        o25_p = 1.0 - u25_p
        if u25_implied and raw_under:
            edge = u25_p - u25_implied
            candidates.append({
                "market": "over_under", "selection": "Under 2.5",
                "model_prob": round(u25_p, 4),
                "devig_implied_prob": u25_implied,
                "raw_odds": raw_under,
                "edge": round(edge, 4),
                "passes_threshold": edge >= required_edge,
                "line": 2.5,
            })
        if o25_implied and raw_over:
            edge = o25_p - o25_implied
            candidates.append({
                "market": "over_under", "selection": "Over 2.5",
                "model_prob": round(o25_p, 4),
                "devig_implied_prob": o25_implied,
                "raw_odds": raw_over,
                "edge": round(edge, 4),
                "passes_threshold": edge >= required_edge,
                "line": 2.5,
            })

    # BTTS
    btts = odds_summary.get("btts", {})
    if btts:
        btts_yes_implied = btts.get("implied_yes")
        btts_no_implied = btts.get("implied_no")
        raw_yes = btts.get("home_odds")
        raw_no = btts.get("away_odds")
        btts_no_p = 1.0 - btts_p
        if btts_yes_implied and raw_yes:
            edge = btts_p - btts_yes_implied
            candidates.append({
                "market": "btts", "selection": "Yes",
                "model_prob": round(btts_p, 4),
                "devig_implied_prob": btts_yes_implied,
                "raw_odds": raw_yes,
                "edge": round(edge, 4),
                "passes_threshold": edge >= required_edge,
                "line": None,
            })
        if btts_no_implied and raw_no:
            edge = btts_no_p - btts_no_implied
            candidates.append({
                "market": "btts", "selection": "No",
                "model_prob": round(btts_no_p, 4),
                "devig_implied_prob": btts_no_implied,
                "raw_odds": raw_no,
                "edge": round(edge, 4),
                "passes_threshold": edge >= required_edge,
                "line": None,
            })

    eligible = [c for c in candidates if c["passes_threshold"]]
    if not eligible:
        return None
    return max(eligible, key=lambda c: c["edge"])


# ── NT league set ─────────────────────────────────────────────────────────────

def _get_nt_leagues() -> set[str]:
    global _NT_LEAGUES
    if not _NT_LEAGUES:
        try:
            from backend.scraper.espn import _NT_COMPETITIONS
            _NT_LEAGUES = set(_NT_COMPETITIONS)
        except Exception:
            pass
    return _NT_LEAGUES


def _is_nt(league: str) -> bool:
    return league in _get_nt_leagues()


# ── Time helpers ─────────────────────────────────────────────────────────────

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _hours_to_kickoff(kickoff: datetime) -> float:
    now = _utc_now()
    return (kickoff - now).total_seconds() / 3600


# ── Duplicate check ───────────────────────────────────────────────────────────

def _is_duplicate(db, candidate_id: str, match_id: int,
                   market: str, selection: str, line) -> bool:
    from backend.models.database import GraphShadowCandidateEvidence
    from sqlalchemy import null
    line_filter = (GraphShadowCandidateEvidence.line.is_(None)
                   if line is None
                   else GraphShadowCandidateEvidence.line == line)
    return db.query(GraphShadowCandidateEvidence).filter(
        GraphShadowCandidateEvidence.candidate_id == candidate_id,
        GraphShadowCandidateEvidence.match_id == match_id,
        GraphShadowCandidateEvidence.market == market,
        GraphShadowCandidateEvidence.selection == selection,
        line_filter,
    ).first() is not None


# ── Main run ──────────────────────────────────────────────────────────────────

def run(
    candidate_contract: str = _CANDIDATE_ID,
    competition_scope: str = "national_team",
    hours_ahead: float = 72.0,
    freeze_window_min_hours: float = 1.0,
    freeze_window_max_hours: float = 24.0,
    required_edge: float = 0.05,
    dry_run: bool = True,
    output_json: str | None = None,
) -> dict:
    """Scan upcoming matches and freeze shadow evidence. Dry-run by default."""
    import backend.tools.freeze_shadow_candidate_evidence as _self
    from backend.models.database import SessionLocal, Match, GraphShadowCandidateEvidence

    # 1. Load + validate contract
    contract = _self.get_candidate_contract(candidate_contract)
    validation = _self.validate_shadow_candidate_contract(contract)
    if not validation["valid"]:
        return {
            "tool": "freeze_shadow_candidate_evidence",
            "dry_run": dry_run,
            "contract_valid": False,
            "errors": validation["errors"],
            "matches_scanned": 0,
            "would_freeze": 0,
            "frozen": 0,
            "skipped_total": 0,
            "duplicates": 0,
            "skipped_reasons": {_CONTRACT_INVALID: 0},
            "accounting_balanced": True,
        }
    if contract.get("bookmaker") != _BOOKMAKER:
        raise ValueError(f"Bookmaker must be {_BOOKMAKER!r}")

    now = _utc_now()
    cutoff = now + timedelta(hours=hours_ahead)

    db = SessionLocal()
    results: list[dict] = []
    reason_counts: dict[str, int] = {}

    def _inc(reason: str) -> None:
        reason_counts[reason] = reason_counts.get(reason, 0) + 1

    try:
        # 2. Find upcoming matches in scope
        matches_q = db.query(Match).filter(
            Match.status == "scheduled",
            Match.match_date.isnot(None),
            Match.match_date > now,
            Match.match_date <= cutoff,
        ).order_by(Match.match_date)

        if competition_scope == "national_team":
            all_matches = [m for m in matches_q.all() if _is_nt(m.league)]
        else:
            all_matches = matches_q.all()

        for m in all_matches:
            kickoff = _self._aware_v(m.match_date)
            if kickoff is None:
                _inc(_UPSTREAM_BLOCKED)
                results.append({"match_id": m.id, "fixture": f"{m.home_team} vs {m.away_team}",
                                 "reason": _UPSTREAM_BLOCKED})
                continue

            hours_left = _hours_to_kickoff(kickoff)

            # 3. Post-kickoff guard
            if hours_left <= 0:
                _inc(_POST_KICKOFF_BLOCKED)
                results.append({"match_id": m.id, "fixture": f"{m.home_team} vs {m.away_team}",
                                 "reason": _POST_KICKOFF_BLOCKED})
                continue

            # 4. Freeze window check
            if hours_left < freeze_window_min_hours:
                _inc(_FREEZE_TOO_CLOSE)
                results.append({"match_id": m.id, "fixture": f"{m.home_team} vs {m.away_team}",
                                 "reason": _FREEZE_TOO_CLOSE, "hours_to_kickoff": round(hours_left, 2)})
                continue
            if hours_left > freeze_window_max_hours:
                _inc(_FREEZE_TOO_EARLY)
                results.append({"match_id": m.id, "fixture": f"{m.home_team} vs {m.away_team}",
                                 "reason": _FREEZE_TOO_EARLY, "hours_to_kickoff": round(hours_left, 2)})
                continue

            # 5. Odds check
            odds_summary = _self.get_odds_summary(m.id, db)
            if not odds_summary:
                _inc(_NO_1XBET_ODDS)
                results.append({"match_id": m.id, "fixture": f"{m.home_team} vs {m.away_team}",
                                 "reason": _NO_1XBET_ODDS})
                continue

            fetched_at_str = odds_summary.get("fetched_at")
            if fetched_at_str:
                try:
                    fa = datetime.fromisoformat(str(fetched_at_str))
                    fa = _aware(fa)
                    age_h = (now - fa).total_seconds() / 3600
                    if age_h > _STALE_HOURS:
                        _inc(_ODDS_STALE)
                        results.append({"match_id": m.id, "fixture": f"{m.home_team} vs {m.away_team}",
                                         "reason": _ODDS_STALE, "odds_age_hours": round(age_h, 1)})
                        continue
                except Exception:
                    pass

            # 6. PIT lambda
            try:
                pit = _self._production_pit_lambda(db, m.id, kickoff, use_pit_synthetic_xg=True, match=m)
            except Exception as e:
                _inc(_PIT_LAMBDA_BLOCKED)
                results.append({"match_id": m.id, "fixture": f"{m.home_team} vs {m.away_team}",
                                 "reason": _PIT_LAMBDA_BLOCKED, "error": str(e)})
                continue
            if not pit.get("available"):
                _inc(_PIT_LAMBDA_BLOCKED)
                results.append({"match_id": m.id, "fixture": f"{m.home_team} vs {m.away_team}",
                                 "reason": _PIT_LAMBDA_BLOCKED})
                continue

            lh = float(pit["lambda_home"])
            la = float(pit["lambda_away"])

            # 7. Shadow probabilities
            probs = _probs_1x2(lh, la)
            u25_p = _u25(lh, la)
            btts_p = _btts_yes(lh, la)

            # 8. Shadow V2 market selection
            thesis = _shadow_v2_primary_thesis(probs, u25_p, btts_p, odds_summary, required_edge)
            if thesis is None:
                _inc(_NO_EDGE)
                results.append({
                    "match_id": m.id, "fixture": f"{m.home_team} vs {m.away_team}",
                    "reason": _NO_EDGE,
                    "best_edge": max([
                        probs["home"] - (odds_summary.get("h2h", {}).get("implied_home") or 0),
                        probs["draw"] - (odds_summary.get("h2h", {}).get("implied_draw") or 0),
                        probs["away"] - (odds_summary.get("h2h", {}).get("implied_away") or 0),
                        0.0,
                    ]),
                })
                continue

            # 9. Duplicate check
            is_dup = _is_duplicate(
                db, candidate_contract, m.id,
                thesis["market"], thesis["selection"], thesis.get("line"))
            if is_dup:
                _inc(_DUPLICATE)
                results.append({"match_id": m.id, "fixture": f"{m.home_team} vs {m.away_team}",
                                 "reason": _DUPLICATE, "market": thesis["market"],
                                 "selection": thesis["selection"]})
                continue

            # 10. Eligible
            snap_at = now
            thesis_id = str(uuid.uuid4())[:8]
            fixture = f"{m.home_team} vs {m.away_team}"
            row_data = {
                "candidate_id": candidate_contract,
                "match_id": m.id,
                "fixture": fixture,
                "competition_scope": competition_scope,
                "kickoff_at": kickoff.replace(tzinfo=None),
                "snapshot_at": snap_at.replace(tzinfo=None),
                "snapshot_mode": "FORWARD",
                "bookmaker": _BOOKMAKER,
                "market": thesis["market"],
                "selection": thesis["selection"],
                "line": thesis.get("line"),
                "raw_odds": thesis.get("raw_odds"),
                "devig_implied_prob": thesis.get("devig_implied_prob"),
                "model_prob": thesis.get("model_prob"),
                "edge": thesis.get("edge"),
                "required_edge": required_edge,
                "passes_threshold": True,
                "lambda_home": lh,
                "lambda_away": la,
                "lambda_total": round(lh + la, 4),
                "lambda_source": pit.get("lambda_source", "compute_production_compatible_lambda_pit"),
                "dc_applied": pit.get("dc_applied", True),
                "opponent_adjustment_applied": pit.get("opponent_adjustment_applied", True),
                "probability_engine": contract.get("probability_engine", "poisson_independent"),
                "market_selector": contract.get("market_selector", "shadow_v2"),
                "decision_contract": contract.get("decision_contract", "llm_free_shadow_v1"),
                "uses_llm": False,
                "use_pit_lambda": True,
                "calibration": contract.get("calibration", "none"),
                "thesis_id": thesis_id,
                "is_primary_thesis": True,
                "quote_bound": True,
                "settlement_status": "pending",
                "excluded_from_metrics": False,
            }

            _inc(_ELIGIBLE)
            results.append({
                "match_id": m.id, "fixture": fixture, "reason": _ELIGIBLE,
                "market": thesis["market"], "selection": thesis["selection"],
                "edge": thesis["edge"], "raw_odds": thesis.get("raw_odds"),
                "hours_to_kickoff": round(hours_left, 2),
            })

            if not dry_run:
                ev = GraphShadowCandidateEvidence(**row_data)
                db.add(ev)

        if not dry_run:
            db.commit()

    except Exception as e:
        logger.error(f"[freeze-evidence] unexpected error: {e}", exc_info=True)
        db.rollback()
        raise
    finally:
        db.close()

    n_eligible = reason_counts.get(_ELIGIBLE, 0)
    n_skip = sum(v for k, v in reason_counts.items() if k != _ELIGIBLE and k != _DUPLICATE)
    n_dup = reason_counts.get(_DUPLICATE, 0)
    n_scan = len(results)

    out = {
        "tool": "freeze_shadow_candidate_evidence",
        "candidate_id": candidate_contract,
        "bookmaker": _BOOKMAKER,
        "dry_run": dry_run,
        "contract_valid": True,
        "now": now.isoformat(),
        "hours_ahead": hours_ahead,
        "freeze_window_min_hours": freeze_window_min_hours,
        "freeze_window_max_hours": freeze_window_max_hours,
        "required_edge": required_edge,
        "matches_scanned": n_scan,
        "would_freeze" if dry_run else "frozen": n_eligible,
        "skipped_total": n_skip,
        "duplicates": n_dup,
        "skipped_reasons": {k: v for k, v in reason_counts.items()},
        "accounting_balanced": (n_scan == n_eligible + n_skip + n_dup),
        "results": results,
        "used_for_final_prediction": False,
        "production_write": False,
        "llm_guardrail": {"uses_llm": False, "llm_call_count": 0, "status": "OK_NO_LLM"},
    }
    if dry_run:
        out["note"] = "DRY_RUN: no rows written. Re-run without --dry-run to freeze."

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[freeze-evidence] Report written to {output_json}")
    return out


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Freeze Shadow Candidate Evidence (Phase 27)")
    ap.add_argument("--candidate-contract", default=_CANDIDATE_ID)
    ap.add_argument("--competition-scope", default="national_team")
    ap.add_argument("--from-now", action="store_true")
    ap.add_argument("--hours-ahead", type=float, default=72.0)
    ap.add_argument("--freeze-window-min-hours", type=float, default=1.0)
    ap.add_argument("--freeze-window-max-hours", type=float, default=24.0)
    ap.add_argument("--required-edge", type=float, default=0.05)
    ap.add_argument("--dry-run", action="store_true", default=True)
    ap.add_argument("--no-dry-run", dest="dry_run", action="store_false")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(
        candidate_contract=args.candidate_contract,
        competition_scope=args.competition_scope,
        hours_ahead=args.hours_ahead,
        freeze_window_min_hours=args.freeze_window_min_hours,
        freeze_window_max_hours=args.freeze_window_max_hours,
        required_edge=args.required_edge,
        dry_run=args.dry_run,
        output_json=args.output_json,
    )
    if not args.quiet:
        print(json.dumps({k: v for k, v in out.items() if k != "results"}, indent=2, default=str))
        print(f"[matches_scanned={out['matches_scanned']}  "
              f"eligible={out.get('would_freeze', out.get('frozen', 0))}  "
              f"skipped={out['skipped_total']}  dup={out['duplicates']}  "
              f"balanced={out['accounting_balanced']}]")


if __name__ == "__main__":
    main()
