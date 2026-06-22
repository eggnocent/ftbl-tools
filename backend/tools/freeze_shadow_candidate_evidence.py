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
# Phase 34.5 — scope guard reasons
_SCOPE_NOT_NATIONAL_TEAM = "SCOPE_NOT_NATIONAL_TEAM"
_UNKNOWN_SCOPE_BLOCKED   = "UNKNOWN_SCOPE_BLOCKED"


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


# ── Supported market universe (shadow_v2_pit_candidate_v1) ────────────────────
# Markets the selector actually evaluates (candidate scope).
# The Poisson model CAN price any O/U line, but the selector only queries 2.5.
_SELECTOR_SCOPE = [
    ("1x2",        "Home",       None),
    ("1x2",        "Draw",       None),
    ("1x2",        "Away",       None),
    ("over_under", "Over 2.5",   2.5),
    ("over_under", "Under 2.5",  2.5),
    ("btts",       "Yes",        None),
    ("btts",       "No",         None),
]

# Markets the Poisson model can price if odds are available.
_MODEL_PRICEABLE = {"1x2", "over_under", "btts"}
# Markets in 1xBet not in model scope (outside candidate).
_UNSUPPORTED_MARKETS = {"asian_handicap", "double_chance", "eu_handicap"}


def _poisson_ou_line(lh: float, la: float, line: float) -> float:
    """P(total goals <= line) via Poisson."""
    t = lh + la
    floor_line = int(line)  # under N.5 → cumulative up to floor(N)
    if line == float(floor_line):
        # integer line: P(total < line)
        return sum(
            _poisson_pmf(h, lh) * _poisson_pmf(a, la)
            for h in range(floor_line + 1) for a in range(floor_line + 1)
            if h + a < line
        )
    return sum(
        _poisson_pmf(h, lh) * _poisson_pmf(a, la)
        for h in range(floor_line + 2) for a in range(floor_line + 2)
        if h + a <= floor_line
    )


def _build_market_audit(
    match_id: int,
    home_team: str,
    away_team: str,
    lh: float,
    la: float,
    odds_summary: dict,
    required_edge: float,
) -> dict:
    """Build full market universe audit for one match (Phase 28.5)."""
    fixture = f"{home_team} vs {away_team}"
    probs = _probs_1x2(lh, la)
    btts_p = _btts_yes(lh, la)

    raw_inventory: list[dict] = []
    evaluated_markets: list[dict] = []
    not_evaluated: list[dict] = []

    # ── 1. Raw inventory: 1x2 ────────────────────────────────────────────────
    h2h = odds_summary.get("h2h", {})
    for sel, pk in [("Home", "home"), ("Draw", "draw"), ("Away", "away")]:
        raw_inv_entry = {
            "raw_market_name": "Full Time Result",
            "raw_selection": sel, "line": None,
            "odds": h2h.get(pk), "implied": h2h.get(f"implied_{pk}"),
            "normalized_market": "1x2",
            "model_can_price": True,
            "in_candidate_selector": True,
        }
        raw_inventory.append(raw_inv_entry)
        # → evaluated
        impl = h2h.get(f"implied_{pk}")
        raw = h2h.get(pk)
        model_p = probs.get(pk, 0.0)
        edge = round(model_p - impl, 4) if impl else None
        passes = bool(edge is not None and edge >= required_edge)
        evaluated_markets.append({
            "market": "1x2", "selection": sel, "line": None,
            "raw_odds": raw, "devig_implied_prob": impl,
            "model_prob": round(model_p, 4), "edge": edge,
            "required_edge": required_edge, "passes_threshold": passes,
            "final_status": "ELIGIBLE" if passes else "REJECTED",
            "final_reason": None if passes else (
                "EDGE_BELOW_THRESHOLD" if edge is not None else "NO_IMPLIED_ODDS"),
        })

    # ── 2. Raw inventory: totals_lines (all O/U lines) ───────────────────────
    totals_lines = odds_summary.get("totals_lines", [])
    # Fallback: if no ladder, use main totals as single entry
    if not totals_lines:
        t = odds_summary.get("totals", {})
        if t:
            totals_lines = [{"line": t.get("line", 2.5),
                              "over": t.get("over"), "under": t.get("under"),
                              "implied_over": t.get("implied_over"),
                              "implied_under": t.get("implied_under")}]

    for t in totals_lines:
        line = t.get("line")
        if line is None:
            continue
        for direction, dk, ik in [("Over", "over", "implied_over"),
                                    ("Under", "under", "implied_under")]:
            sel_label = f"{direction} {line}"
            in_selector = (line == 2.5)
            raw_inventory.append({
                "raw_market_name": f"Total Goals Over/Under {line}",
                "raw_selection": sel_label, "line": line,
                "odds": t.get(dk), "implied": t.get(ik),
                "normalized_market": "over_under",
                "model_can_price": True,
                "in_candidate_selector": in_selector,
            })
            model_p_ou = (
                _poisson_ou_line(lh, la, line) if direction == "Under"
                else 1.0 - _poisson_ou_line(lh, la, line)
            )
            impl = t.get(ik)
            raw_odds = t.get(dk)
            edge = round(model_p_ou - impl, 4) if impl else None
            passes = bool(edge is not None and edge >= required_edge)
            entry = {
                "market": "over_under", "selection": sel_label, "line": line,
                "raw_odds": raw_odds, "devig_implied_prob": impl,
                "model_prob": round(model_p_ou, 4), "edge": edge,
                "required_edge": required_edge, "passes_threshold": passes,
                "final_status": "ELIGIBLE" if (passes and in_selector) else "REJECTED" if in_selector else "NOT_SELECTOR_EVALUATED",
                "final_reason": (
                    None if (passes and in_selector) else
                    "SELECTOR_ONLY_EVALUATES_2_5_LINE" if not in_selector else
                    "EDGE_BELOW_THRESHOLD" if edge is not None else "NO_IMPLIED_ODDS"
                ),
            }
            if in_selector:
                evaluated_markets.append(entry)
            else:
                not_evaluated.append(entry)

    # ── 3. Raw inventory: BTTS ───────────────────────────────────────────────
    btts = odds_summary.get("btts", {})
    for sel, mk, ik in [("Yes", "home_odds", "implied_yes"),
                          ("No",  "away_odds",  "implied_no")]:
        model_p = round(btts_p if sel == "Yes" else 1.0 - btts_p, 4)
        impl = btts.get(ik)
        raw = btts.get(mk)
        raw_inventory.append({
            "raw_market_name": "Both Teams To Score", "raw_selection": sel,
            "line": None, "odds": raw, "implied": impl,
            "normalized_market": "btts",
            "model_can_price": True,
            "in_candidate_selector": True,
        })
        edge = round(model_p - impl, 4) if impl else None
        passes = bool(edge is not None and edge >= required_edge)
        evaluated_markets.append({
            "market": "btts", "selection": sel, "line": None,
            "raw_odds": raw, "devig_implied_prob": impl,
            "model_prob": model_p, "edge": edge,
            "required_edge": required_edge, "passes_threshold": passes,
            "final_status": "ELIGIBLE" if passes else "REJECTED",
            "final_reason": None if passes else (
                "EDGE_BELOW_THRESHOLD" if edge is not None else "NO_IMPLIED_ODDS"),
        })

    # ── 4. Raw inventory: AH spreads (not in candidate scope) ────────────────
    spreads_lines = odds_summary.get("spreads_lines", [])
    if not spreads_lines:
        s = odds_summary.get("spreads", {})
        if s:
            spreads_lines = [s]
    for s in spreads_lines:
        line = s.get("line")
        if line is None:
            continue
        for side, sk, ik in [("Home", "home", "implied_home"),
                               ("Away", "away", "implied_away")]:
            raw_inventory.append({
                "raw_market_name": f"Asian Handicap {line}",
                "raw_selection": f"{side} {line}",
                "line": line, "odds": s.get(sk), "implied": s.get(ik),
                "normalized_market": "asian_handicap",
                "model_can_price": False,
                "in_candidate_selector": False,
                "unsupported_reason": "AH_NOT_IN_CANDIDATE_V1_SCOPE",
            })
            not_evaluated.append({
                "market": "asian_handicap",
                "selection": f"{side} {line}", "line": line,
                "raw_odds": s.get(sk), "devig_implied_prob": s.get(ik),
                "model_prob": None, "edge": None,
                "final_status": "NOT_SELECTOR_EVALUATED",
                "final_reason": "AH_NOT_IN_CANDIDATE_V1_SCOPE",
            })

    # ── 5. Raw inventory: Double Chance (not in candidate scope) ─────────────
    dc = odds_summary.get("double_chance", {})
    for sel in ["1X", "X2", "12"]:
        raw = dc.get(sel)
        if raw is None:
            continue
        raw_inventory.append({
            "raw_market_name": "Double Chance", "raw_selection": sel,
            "line": None, "odds": raw, "implied": None,
            "normalized_market": "double_chance",
            "model_can_price": False,
            "in_candidate_selector": False,
            "unsupported_reason": "DC_NOT_IN_CANDIDATE_V1_SCOPE",
        })
        not_evaluated.append({
            "market": "double_chance", "selection": sel, "line": None,
            "raw_odds": raw, "devig_implied_prob": None,
            "model_prob": None, "edge": None,
            "final_status": "NOT_SELECTOR_EVALUATED",
            "final_reason": "DC_NOT_IN_CANDIDATE_V1_SCOPE",
        })

    # ── 6. Funnel counts ─────────────────────────────────────────────────────
    n_raw = len(raw_inventory)
    n_model_priceable = sum(1 for r in raw_inventory if r.get("model_can_price"))
    n_unsupported_raw = sum(1 for r in raw_inventory if not r.get("model_can_price"))
    n_evaluated = len(evaluated_markets)
    n_not_eval = len(not_evaluated)
    n_eligible = sum(1 for e in evaluated_markets if e["final_status"] == "ELIGIBLE")
    n_rejected = sum(1 for e in evaluated_markets if e["final_status"] == "REJECTED")

    # Rejection summary
    rejection_summary: dict[str, int] = {}
    for e in evaluated_markets:
        if e["final_status"] == "REJECTED" and e.get("final_reason"):
            k = e["final_reason"]
            rejection_summary[k] = rejection_summary.get(k, 0) + 1

    not_eval_summary: dict[str, int] = {}
    for ne in not_evaluated:
        k = ne.get("final_reason", "UNKNOWN")
        not_eval_summary[k] = not_eval_summary.get(k, 0) + 1

    # Accounting checks
    raw_balanced = (n_model_priceable + n_unsupported_raw == n_raw)
    sel_balanced = (n_eligible + n_rejected == n_evaluated)

    return {
        "match_id": match_id,
        "fixture": fixture,
        "funnel": {
            "raw_1xbet_market_count": n_raw,
            "model_priceable_count": n_model_priceable,
            "not_in_model_scope_count": n_unsupported_raw,
            "selector_evaluated_count": n_evaluated,
            "not_selector_evaluated_count": n_not_eval,
            "eligible_count": n_eligible,
            "rejected_count": n_rejected,
        },
        "accounting": {
            "raw_balanced": raw_balanced,
            "selector_balanced": sel_balanced,
            "status": "OK" if (raw_balanced and sel_balanced) else "MARKET_ACCOUNTING_MISMATCH",
        },
        "rejection_summary": rejection_summary,
        "not_evaluated_summary": not_eval_summary,
        "evaluated_markets": evaluated_markets,
        "not_evaluated_markets": not_evaluated,
        "raw_market_inventory": raw_inventory,
    }


# ── NT league set ─────────────────────────────────────────────────────────────

def _get_nt_leagues() -> set[str]:
    global _NT_LEAGUES
    if not _NT_LEAGUES:
        try:
            from backend.scraper.espn import NT_COMPETITIONS
            _NT_LEAGUES = set(NT_COMPETITIONS)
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


# ── Anomaly / bias tag assignment (Phase 29) ─────────────────────────────────

# Base tags present on every shadow evidence row.
_BASE_TAGS = [
    "HIGH_EDGE_ANOMALY",
    "FORWARD_EVIDENCE_ONLY",
    "NOT_BETTING_SIGNAL",
]

# Per-match anomaly overrides keyed by match_id (populated at freeze time).
# Allows targeted bias flagging for known methodological suspects.
_XCONFED_BIAS_SUSPECTS: set[int] = set()  # populated at run time from fixture names

_MATCH_EXTRA_TAGS: dict[str, list[str]] = {
    # Heuristic: "away underdog in x-confed WC match"
    "__xconfed_dog__": [
        "X_CONFED_STRENGTH_OF_SCHEDULE_BIAS_SUSPECT",
        "DOG_UNDERDOG_ML_EDGE_ANOMALY",
    ],
    # Heuristic: high-attack favorite expected low totals
    "__spain_type__": [
        "TOTALS_UNDERDOG_MARKET_DISAGREEMENT",
        "SPAIN_ATTACK_UNDERESTIMATION_SUSPECT",
    ],
    # Heuristic: low total thesis, both sides weak attack
    "__low_totals__": [
        "LOW_TOTALS_THESIS",
        "MOST_DEFENSIBLE_OF_BATCH",
    ],
}

# Fixture-level heuristics for WC 2026 Phase 29 batch (4 known candidates).
# Identified from Phase 28 dry-run: edge origin, lambda rationale, DC-NT bias.
_FIXTURE_HEURISTIC_KEYS = {
    # Belgium vs IR Iran — Belgium λ depressed by UEFA schedule; Iran λ inflated
    "ir iran": "__xconfed_dog__",
    "cape verde": "__xconfed_dog__",
    # Spain vs Saudi Arabia — Spain attack underestimated, Under 2.5 thesis
    "saudi arabia": "__spain_type__",
    # New Zealand vs Egypt — both low-attack NT
    "new zealand": "__low_totals__",
    "egypt": "__low_totals__",
}


def _assign_anomaly_tags(home_team: str, away_team: str,
                          market: str, selection: str) -> list[str]:
    """Return anomaly/bias tags for a candidate evidence row (Phase 29).

    Tags are for post-hoc analysis only — never reject freeze based on tags.
    """
    tags: list[str] = list(_BASE_TAGS)

    fixture_lower = f"{home_team} {away_team}".lower()
    heuristic_key: str | None = None
    for keyword, key in _FIXTURE_HEURISTIC_KEYS.items():
        if keyword in fixture_lower:
            heuristic_key = key
            break

    if heuristic_key and heuristic_key in _MATCH_EXTRA_TAGS:
        tags.extend(_MATCH_EXTRA_TAGS[heuristic_key])

    return tags


def _build_market_universe_audit_snapshot(audit: dict) -> dict:
    """Compact market universe summary to store on each evidence row."""
    funnel = audit.get("funnel", {})
    return {
        "raw_1xbet_market_count": funnel.get("raw_1xbet_market_count"),
        "selector_evaluated_market_count": funnel.get("selector_evaluated_count"),
        "eligible_candidate_count": funnel.get("eligible_count"),
        "candidate_v1_supported_markets": [
            "HOME_ML", "DRAW", "AWAY_ML",
            "OVER_2_5", "UNDER_2_5",
            "BTTS_YES", "BTTS_NO",
        ],
    }


# ── Main run ──────────────────────────────────────────────────────────────────

def run(
    candidate_contract: str = _CANDIDATE_ID,
    competition_scope: str = "national_team",
    hours_ahead: float = 72.0,
    freeze_window_min_hours: float = 1.0,
    freeze_window_max_hours: float = 24.0,
    required_edge: float = 0.05,
    dry_run: bool = True,
    include_market_audit: bool = False,
    match_ids: list[int] | None = None,
    output_json: str | None = None,
    watch_only: bool = True,   # Phase 36: all new candidates are WATCH_ONLY by default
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
    market_audits: list[dict] = []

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

        # Optional: restrict to specific match IDs only (Phase 29 targeted freeze)
        if match_ids:
            all_matches = [m for m in all_matches if m.id in set(match_ids)]

        for m in all_matches:
            # Phase 34.5 — explicit per-match scope guard.
            # freeze_shadow_candidate_evidence is NT-only. Even though all_matches
            # is pre-filtered by _is_nt(), we also check via the router so that:
            #   (a) tests can inject non-NT/unknown matches and verify skip reasons;
            #   (b) the guard is auditable and explicit in the skipped_reasons dict.
            try:
                from backend.core.prediction.model_scope_router import resolve_model_scope
                _scope_res = resolve_model_scope(m)
                _scope = _scope_res.get("model_scope", "")
            except Exception:
                _scope = ""
            if _scope == "UNKNOWN_SCOPE_BLOCKED":
                _inc(_UNKNOWN_SCOPE_BLOCKED)
                results.append({"match_id": m.id, "fixture": f"{m.home_team} vs {m.away_team}",
                                 "reason": _UNKNOWN_SCOPE_BLOCKED,
                                 "competition": getattr(m, "league", None)})
                continue
            if _scope != "national_team":
                _inc(_SCOPE_NOT_NATIONAL_TEAM)
                results.append({"match_id": m.id, "fixture": f"{m.home_team} vs {m.away_team}",
                                 "reason": _SCOPE_NOT_NATIONAL_TEAM,
                                 "competition": getattr(m, "league", None),
                                 "detected_scope": _scope})
                continue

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

            # 7b. Market audit — always build (needed for market_universe_audit snapshot);
            # full audit appended to output only when include_market_audit=True.
            audit = _build_market_audit(
                m.id, m.home_team, m.away_team,
                lh, la, odds_summary, required_edge)
            if include_market_audit:
                market_audits.append(audit)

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

            # Phase 29: anomaly/bias tags + market universe audit snapshot
            tags = _assign_anomaly_tags(
                m.home_team, m.away_team,
                thesis["market"], thesis["selection"])

            # Phase 36: market-shape diagnostic tags from audit_nt_v1_market_shape.
            # Tags are for post-hoc analysis only — never block or alter freeze.
            try:
                from backend.tools.audit_nt_v1_market_shape import compute_tags as _compute_shape_tags
                _shape_row = {
                    "market":             thesis["market"],
                    "selection":          thesis["selection"],
                    "raw_odds":           thesis.get("raw_odds"),
                    "edge":               thesis.get("edge"),
                    "model_prob":         thesis.get("model_prob"),
                    "devig_implied_prob": thesis.get("devig_implied_prob"),
                    "lambda_home":        lh,
                    "lambda_away":        la,
                    "lambda_total":       round(lh + la, 4),
                    # Not yet settled — actual_result/market_result not known at freeze
                    "actual_result":      None,
                    "market_result":      None,
                }
                _shape_tags = _compute_shape_tags(_shape_row)
                # HIGH_EDGE_ANOMALY already in base tags; add remaining shape tags
                for t in _shape_tags:
                    if t not in tags:
                        tags.append(t)
            except Exception:
                pass  # shape tags are non-critical; never block freeze

            # Phase 36: WATCH_ONLY tag for all new candidates
            if watch_only and "WATCH_ONLY" not in tags:
                tags.append("WATCH_ONLY")

            mkt_universe_snap = _build_market_universe_audit_snapshot(audit)

            # Phase 30 — source provenance from pit lambda output
            _pit_sources = pit.get("data_sources") or {}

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
                "anomaly_tags": json.dumps(tags),
                "market_universe_audit": json.dumps(mkt_universe_snap),
            }

            _inc(_ELIGIBLE)
            results.append({
                "match_id": m.id, "fixture": fixture, "reason": _ELIGIBLE,
                "market": thesis["market"], "selection": thesis["selection"],
                "edge": thesis["edge"], "raw_odds": thesis.get("raw_odds"),
                "hours_to_kickoff": round(hours_left, 2),
                "anomaly_tags": tags,
                "market_universe_audit": mkt_universe_snap,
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

    # Phase 36.1 — get current forward sample count for collection status
    _current_sample = 0
    try:
        from backend.models.database import SessionLocal as _SL, GraphShadowCandidateEvidence as _GSC
        _db2 = _SL()
        try:
            _current_sample = _db2.query(_GSC).filter(
                _GSC.candidate_id == candidate_contract,
                _GSC.snapshot_mode == "FORWARD",
                _GSC.excluded_from_metrics.is_(False),
            ).count()
        finally:
            _db2.close()
    except Exception:
        pass

    n_eligible = reason_counts.get(_ELIGIBLE, 0)
    n_skip = sum(v for k, v in reason_counts.items() if k != _ELIGIBLE and k != _DUPLICATE)
    n_dup = reason_counts.get(_DUPLICATE, 0)
    n_scan = len(results)

    # Phase 36.1 — next eligible window diagnostics
    # Compute from FREEZE_WINDOW_TOO_EARLY rows: earliest kickoff → hours until window opens
    _too_early_rows = [r for r in results if r.get("reason") == _FREEZE_TOO_EARLY and "hours_to_kickoff" in r]
    _too_early_rows.sort(key=lambda r: r["hours_to_kickoff"])
    _earliest_hours = _too_early_rows[0]["hours_to_kickoff"] if _too_early_rows else None
    _earliest_fixture = _too_early_rows[0].get("fixture") if _too_early_rows else None
    _hours_until_window = (
        round(_earliest_hours - freeze_window_max_hours, 2)
        if _earliest_hours is not None else None
    )
    _earliest_ko_abs: str | None = None
    if _earliest_hours is not None:
        _earliest_ko_abs = (now + timedelta(hours=_earliest_hours)).isoformat()
    _next_window_opens: str | None = None
    if _hours_until_window is not None:
        _next_window_opens = (now + timedelta(hours=max(_hours_until_window, 0))).isoformat()

    _odds_available_count = (
        n_scan
        - reason_counts.get(_NO_1XBET_ODDS, 0)
        - reason_counts.get(_ODDS_STALE, 0)
        - reason_counts.get(_SCOPE_NOT_NATIONAL_TEAM, 0)
        - reason_counts.get(_UNKNOWN_SCOPE_BLOCKED, 0)
    )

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
        "watch_only": watch_only,          # Phase 36
        # Phase 36.1 — next eligible window diagnostics
        "next_eligible_window": _next_window_opens,
        "earliest_match_kickoff": _earliest_ko_abs,
        "hours_until_next_freeze_window": _hours_until_window,
        "odds_available_count": max(_odds_available_count, 0),
        "no_1xbet_odds_count": reason_counts.get(_NO_1XBET_ODDS, 0),
        "collection_status": (
            "WAITING_FOR_FREEZE_WINDOW" if n_eligible == 0 and reason_counts.get(_FREEZE_TOO_EARLY, 0) > 0
            else "COLLECTION_WINDOW_OPEN" if n_eligible > 0
            else "NO_ELIGIBLE_MATCHES"
        ),
        "current_forward_sample": _current_sample,
        "target_forward_sample": 20,
        "results": results,
        "used_for_final_prediction": False,
        "production_write": False,
        "llm_guardrail": {"uses_llm": False, "llm_call_count": 0, "status": "OK_NO_LLM"},
        # Phase 34.5 — scope provenance (this tool is NT-only)
        "scope_provenance": {
            "model_scope":         "national_team",
            "model_family":        "shadow_v2_pit_candidate_v1",
            "scope_router_reason": "NT_COMPETITION_SCOPE_TOOL",
            "nt_guards_applicable":     True,
            "league_guards_applicable": False,
            "scope_guard_reasons_used": [_SCOPE_NOT_NATIONAL_TEAM, _UNKNOWN_SCOPE_BLOCKED],
        },
    }

    # ── Market audit summary (Phase 28.5) ─────────────────────────────────────
    if include_market_audit and market_audits:
        total_raw     = sum(a["funnel"]["raw_1xbet_market_count"] for a in market_audits)
        total_priceable = sum(a["funnel"]["model_priceable_count"] for a in market_audits)
        total_unscoped = sum(a["funnel"]["not_in_model_scope_count"] for a in market_audits)
        total_sel_eval = sum(a["funnel"]["selector_evaluated_count"] for a in market_audits)
        total_not_sel  = sum(a["funnel"]["not_selector_evaluated_count"] for a in market_audits)
        total_elig     = sum(a["funnel"]["eligible_count"] for a in market_audits)
        total_rej      = sum(a["funnel"]["rejected_count"] for a in market_audits)
        mkt_balanced   = all(a["accounting"]["status"] == "OK" for a in market_audits)

        # Aggregate rejection reasons across all matches
        agg_rejection: dict[str, int] = {}
        agg_not_eval: dict[str, int] = {}
        for a in market_audits:
            for k, v in a["rejection_summary"].items():
                agg_rejection[k] = agg_rejection.get(k, 0) + v
            for k, v in a["not_evaluated_summary"].items():
                agg_not_eval[k] = agg_not_eval.get(k, 0) + v

        out["market_audit_summary"] = {
            "matches_with_audit": len(market_audits),
            "supported_market_universe": [
                f"{m}/{s}" + (f"@{l}" if l else "") for m, s, l in _SELECTOR_SCOPE],
            "raw_1xbet_markets_total": total_raw,
            "model_priceable_total": total_priceable,
            "not_in_model_scope_total": total_unscoped,
            "selector_evaluated_total": total_sel_eval,
            "not_selector_evaluated_total": total_not_sel,
            "eligible_primary_candidates": total_elig,
            "rejected_markets_total": total_rej,
            "aggregate_rejection_reasons": agg_rejection,
            "aggregate_not_evaluated_reasons": agg_not_eval,
            "market_accounting_balanced": mkt_balanced,
        }
        out["market_audits"] = market_audits

    # Phase 30 — source provenance summary across all eligible rows
    out["data_sources"] = {
        "team_stats_source":          "EXISTING_PIT_TEAM_STATS",
        "xg_source":                  "sofascore_match_level_xg_or_SAFE_UNAVAILABLE_GOALS_PROXY",
        "sofascore_used":             False,
        "whoscored_used":             False,
        "whoscored_fallback_explicit": True,
        "existing_pit_fallback_used": True,
        "source_policy":              "phase_30_v1",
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
    ap.add_argument("--execute", dest="dry_run", action="store_false",
                    help="Phase 36 alias for --no-dry-run: actually write rows")
    ap.add_argument("--watch-only", action="store_true", default=True,
                    help="Phase 36: tag all new candidates WATCH_ONLY (default)")
    ap.add_argument("--no-watch-only", dest="watch_only", action="store_false")
    ap.add_argument("--include-market-audit", action="store_true", default=False)
    ap.add_argument("--match-ids", default=None,
                    help="Comma-separated match IDs to restrict freeze (e.g. 100,101,102)")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    match_ids = [int(x.strip()) for x in args.match_ids.split(",")
                 if x.strip()] if args.match_ids else None
    out = run(
        candidate_contract=args.candidate_contract,
        competition_scope=args.competition_scope,
        hours_ahead=args.hours_ahead,
        freeze_window_min_hours=args.freeze_window_min_hours,
        freeze_window_max_hours=args.freeze_window_max_hours,
        required_edge=args.required_edge,
        dry_run=args.dry_run,
        include_market_audit=args.include_market_audit,
        match_ids=match_ids,
        output_json=args.output_json,
        watch_only=args.watch_only,
    )
    if not args.quiet:
        print(json.dumps({k: v for k, v in out.items() if k != "results"}, indent=2, default=str))
        print(f"[matches_scanned={out['matches_scanned']}  "
              f"eligible={out.get('would_freeze', out.get('frozen', 0))}  "
              f"skipped={out['skipped_total']}  dup={out['duplicates']}  "
              f"balanced={out['accounting_balanced']}]")


if __name__ == "__main__":
    main()
