"""Prediction readiness gates derived from graph audit and 1xBet odds state."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any

from backend.core.eu_quote import resolve_eu_quote
from backend.core.domestic_competitions import competition_spec
from backend.core.totals_quote import resolve_totals_quote
from backend.core.timeframes import (
    availability_cutoff_utc,
    event_cutoff_wib,
    wib_naive_to_utc_naive,
)


logger = logging.getLogger(__name__)


_MARKET_REASON_CODES = {
    "1x2": "MARKET_1X2_MISSING",
    "h2h": "MARKET_1X2_MISSING",
    "over_under": "MARKET_OU_MISSING",
    "totals": "MARKET_OU_MISSING",
    "asian_handicap": "MARKET_AH_MISSING",
    "spreads": "MARKET_AH_MISSING",
    "btts": "MARKET_BTTS_MISSING",
    "double_chance": "MARKET_DC_MISSING",
    # European handicap resolves to an executable equivalent contract: Double
    # Chance (+1), 1X2 (legacy 0), or Asian Handicap (-1/-2).
    "eu_handicap": "MARKET_EU_HANDICAP_MISSING",
}

_ACTION_META = {
    "REFRESH_1XBET_ODDS": {
        "code": "REFRESH_1XBET_ODDS",
        "label": "Refresh 1xBet Odds",
        "blocking_level": "market_selection",
        "endpoint": "POST /api/scrape/match/{match_id}/odds",
        "after_success": "rerun_prediction_readiness",
    },
    "FIX_GRAPH_DATA": {
        "code": "FIX_GRAPH_DATA",
        "label": "Fix Graph Data",
        "blocking_level": "probability_model",
        "endpoint": None,
        "after_success": "rerun_prediction_readiness",
    },
}

_REASON_ACTIONS = {
    "ODDS_1XBET_MISSING": "REFRESH_1XBET_ODDS",
    "ODDS_1XBET_STALE": "REFRESH_1XBET_ODDS",
    "ODDS_1XBET_INVALID": "REFRESH_1XBET_ODDS",
    "MARKET_1X2_MISSING": "REFRESH_1XBET_ODDS",
    "MARKET_AH_MISSING": "REFRESH_1XBET_ODDS",
    "MARKET_OU_MISSING": "REFRESH_1XBET_ODDS",
    "MARKET_OU_LINE_MISSING": "REFRESH_1XBET_ODDS",
    "MARKET_BTTS_MISSING": "REFRESH_1XBET_ODDS",
    "MARKET_DC_MISSING": "REFRESH_1XBET_ODDS",
    "MARKET_EU_HANDICAP_MISSING": "REFRESH_1XBET_ODDS",
    "IDENTITY_CANONICAL_MISSING": "FIX_GRAPH_DATA",
    "MODEL_PROBABILITY_MISSING": "FIX_GRAPH_DATA",
    "XG_HOME_SAMPLE_TOO_SMALL": "FIX_GRAPH_DATA",
    "XG_AWAY_SAMPLE_TOO_SMALL": "FIX_GRAPH_DATA",
    "XG_HOME_STALE": "FIX_GRAPH_DATA",
    "XG_AWAY_STALE": "FIX_GRAPH_DATA",
    "PLAYER_POST_KICKOFF_BLOCKED": "NO_ACTION_INFO",
    "PLAYER_FEATURE_SHADOW_ONLY": "NO_ACTION_INFO",
    "DRY_RUN": "NO_ACTION_INFO",
}

# Audit graf juga memeriksa kelengkapan konteks UI (FIFA, WhoScored, H2H,
# lineup, manager, player join). Kegagalan itu penting untuk ingestion tetapi
# bukan otomatis alasan untuk membuang taruhan yang sudah dihitung dari data
# statistik + odds yang valid. Hanya identitas canonical inti yang menjadi
# hard-block di sini; sisanya dicatat sebagai advisory melalui AUDIT_FAIL.
_CORE_IDENTITY_FAILURE_PREFIXES = (
    "HOME_CANONICAL_TEAM_MISSING",
    "AWAY_CANONICAL_TEAM_MISSING",
    "STRICT_HOME_CANONICAL_ID_NULL",
    "STRICT_AWAY_CANONICAL_ID_NULL",
)


def finalize_best_bet_readiness(readiness: dict, result: dict) -> dict:
    """Snapshot the final selector outcome after all economic/entry gates."""
    active = result.get("best_bet")
    status = "ACTIVE" if isinstance(active, dict) and active.get("market") else (
        "SUPPRESSED" if result.get("best_bet_suppressed") else "NO_CANDIDATE"
    )
    return {**readiness, "selection_status": status,
            "candidate_market": active.get("market") if status == "ACTIVE" else None}


def build_prediction_readiness(
    *,
    audit_snapshot: dict[str, Any] | None,
    market_odds: dict[str, Any] | None,
    model_result: dict[str, Any] | None = None,
    persist_requested: bool = False,
    backtest: bool = False,
    required_markets: tuple[str, ...] | None = None,
    match_league: str | None = None,
    competition_context: dict[str, Any] | None = None,
    domestic_cup_match_state: dict[str, Any] | None = None,
    competition_match_state: dict[str, Any] | None = None,
    uefa_phase_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build market readiness from core inputs, not graph completeness alone."""
    audit = audit_snapshot or {}
    odds = market_odds or {}
    warnings = set(audit.get("warnings") or [])
    blocking_reason_codes: list[str] = []
    advisory_reason_codes: list[str] = []
    xg_gate = ((model_result or {}).get("data_quality") or {}).get("xg_gate") or {}
    blocking_reason_codes.extend(xg_gate.get("blocking_reason_codes") or [])
    advisory_reason_codes.extend(xg_gate.get("advisory_reason_codes") or [])

    # Prefer the prediction-relevance status when supplied by the snapshot
    # builder.  Older snapshots retain the strict graph-audit behavior.
    audit_result = audit.get("prediction_audit_result") or audit.get("graph_audit_result")
    audit_failures = audit.get("blocking_failures") or _audit_failure_codes(audit)
    if any(failure.startswith(_CORE_IDENTITY_FAILURE_PREFIXES) for failure in audit_failures):
        blocking_reason_codes.append("IDENTITY_CANONICAL_MISSING")
    if audit_result == "FAIL":
        advisory_reason_codes.append("AUDIT_FAIL")
    elif audit_result not in {"PASS", "WARN", None}:
        advisory_reason_codes.append("AUDIT_UNAVAILABLE")

    if "PLAYER_POST_KICKOFF_BLOCKED" in warnings:
        advisory_reason_codes.append("PLAYER_POST_KICKOFF_BLOCKED")
    if "PLAYER_FEATURE_SHADOW_ONLY" in warnings:
        advisory_reason_codes.append("PLAYER_FEATURE_SHADOW_ONLY")

    match_competition = competition_spec(match_league)
    is_domestic_cup = bool(
        match_competition and match_competition.kind == "DOMESTIC_CUP"
    )
    if competition_context:
        advisory_reason_codes.extend(
            str(code) for code in (competition_context.get("reason_codes") or [])
            if str(code).startswith("CUP_")
        )
        home_parent = competition_context.get("home_parent_competition_key")
        away_parent = competition_context.get("away_parent_competition_key")
        if not home_parent or not away_parent:
            advisory_reason_codes.append("CUP_LEGACY_STATS_FALLBACK")
    elif is_domestic_cup:
        # Resolver/migration availability is observable, but remains advisory
        # under the Phase-1 rollout policy. Prediction keeps its legacy inputs.
        advisory_reason_codes.extend([
            "CUP_CONTEXT_UNAVAILABLE",
            "CUP_LEGACY_STATS_FALLBACK",
        ])

    if domestic_cup_match_state:
        advisory_reason_codes.extend(
            str(code)
            for code in (domestic_cup_match_state.get("reason_codes") or [])
            if str(code).startswith("CUP_MATCH_STATE_")
        )
        if domestic_cup_match_state.get("resolution_status") != "READY":
            advisory_reason_codes.append("CUP_MATCH_STATE_NOT_READY")
    elif is_domestic_cup:
        advisory_reason_codes.append("CUP_MATCH_STATE_UNAVAILABLE")

    if competition_match_state:
        advisory_reason_codes.extend(
            str(code)
            for code in (competition_match_state.get("reason_codes") or [])
            if str(code).startswith("COMP_STATE_")
        )
        if competition_match_state.get("resolution_status") != "READY":
            advisory_reason_codes.append("UEFA_COMPETITION_STATE_NOT_READY")
    if uefa_phase_policy and uefa_phase_policy.get("status") != "ACTIVE":
        # Generic UEFA is the explicit safe fallback.  Surface its cause, but
        # do not suppress an otherwise executable market.
        advisory_reason_codes.append("UEFA_PHASE_GENERIC_FALLBACK")
        advisory_reason_codes.extend(
            str(code) for code in (uefa_phase_policy.get("reason_codes") or [])
            if str(code).startswith("UEFA_PHASE_")
        )

    model_probability_available = _model_probability_available(model_result)
    if model_result is not None and not model_probability_available:
        blocking_reason_codes.append("MODEL_PROBABILITY_MISSING")

    ready_for_probability_model = (
        model_probability_available
        and "IDENTITY_CANONICAL_MISSING" not in blocking_reason_codes
    )

    odds_status = _odds_status(audit)
    # BACKTEST: audit hanya mengenali odds 1xBet, sedangkan korpus historis mayoritas
    # menyimpan odds Sofascore/bet365 (1.072 match) atau The Odds API — itu tetap
    # HARGA PASAR RIIL dan justru kontemporer dgn match-nya. Terima bila market yang
    # dibutuhkan memang ADA di market_odds; bukan mengabaikan absennya odds (kalau
    # kosong, kode ODDS_1XBET_MISSING tetap muncul). Produksi tak berubah.
    _avail_now = _available_markets(odds)
    _backtest_odds_ok = backtest and bool(_avail_now)
    if (odds_status == "NOT_AVAILABLE" or "ODDS_1XBET_MISSING" in warnings) and not _backtest_odds_ok:
        blocking_reason_codes.append("ODDS_1XBET_MISSING")
    elif odds_status == "STALE" or "ODDS_1XBET_STALE" in warnings:
        # FIX (2026-07-11, backtest PL 25/26): staleness diukur relatif ke SEKARANG —
        # utk match historis (backtest) odds pre-match yang tersimpan justru odds
        # kontemporer yang benar → STALE bukan bloker di mode backtest (tanpa ini
        # SEMUA best_bet backtest ter-null → BB accuracy tak pernah bisa dievaluasi).
        # ODDS_1XBET_MISSING tetap bloker (tak ada odds = beneran tak ada).
        if not backtest:
            blocking_reason_codes.append("ODDS_1XBET_STALE")
    elif odds_status == "INVALID":
        blocking_reason_codes.append("ODDS_1XBET_INVALID")

    required = required_markets if required_markets is not None else _required_markets_from_candidate(model_result)
    available_markets = _avail_now   # sudah dihitung di blok odds_status di atas
    missing_markets = [
        market for market in required
        if market not in available_markets
    ]
    if not any(code.startswith("ODDS_1XBET_") for code in blocking_reason_codes):
        for market in missing_markets:
            blocking_reason_codes.append(_MARKET_REASON_CODES.get(market, f"MARKET_{market.upper()}_MISSING"))

    candidate = _candidate_best_bet(model_result)
    if (
        candidate
        and candidate.get("market") == "over_under"
        and not _candidate_ou_quote_is_executable(candidate, odds)
    ):
        blocking_reason_codes.append("MARKET_OU_LINE_MISSING")
    if (
        candidate
        and candidate.get("market") == "eu_handicap"
        and not _candidate_eu_quote_is_executable(candidate, odds)
    ):
        # A quoted AH ladder is not enough: EU -1/-2 needs its exact AH
        # half-line equivalent.  This keeps readiness aligned with the shared
        # resolver used by market selection, MinOdds, and value-bet detection.
        blocking_reason_codes.append("MARKET_EU_HANDICAP_MISSING")

    ready_for_market_selection = (
        ready_for_probability_model
        and not blocking_reason_codes
    )

    ready_for_value_bet = ready_for_market_selection and model_probability_available

    if not persist_requested or backtest:
        advisory_reason_codes.append("DRY_RUN")
        ready_for_persist = False
    else:
        ready_for_persist = ready_for_value_bet
        if not ready_for_persist:
            if any(
                code.startswith("ODDS_1XBET_") or code.startswith("MARKET_")
                for code in blocking_reason_codes
            ):
                advisory_reason_codes.append("VALUE_BET_DISABLED_MISSING_EXACT_ODDS")
            else:
                advisory_reason_codes.append("VALUE_BET_DISABLED_READINESS")

    blocking_reason_codes = _dedupe(blocking_reason_codes)
    advisory_reason_codes = _dedupe(advisory_reason_codes)
    reason_codes = _dedupe([*blocking_reason_codes, *advisory_reason_codes])
    required_action_codes = _required_action_codes(blocking_reason_codes)
    required_actions = [dict(_ACTION_META[code]) for code in required_action_codes]
    selection_status = (
        "SUPPRESSED" if candidate and not ready_for_market_selection
        else "ACTIVE" if candidate else "NO_CANDIDATE"
    )
    note = _readiness_note(blocking_reason_codes, advisory_reason_codes)

    return {
        "ready_for_probability_model": ready_for_probability_model,
        "ready_for_market_selection": ready_for_market_selection,
        "ready_for_value_bet": ready_for_value_bet,
        "ready_for_persist": ready_for_persist,
        "reason_codes": reason_codes,
        "blocking_reason_codes": blocking_reason_codes,
        "advisory_reason_codes": advisory_reason_codes,
        "selection_status": selection_status,
        "candidate_market": candidate.get("market") if candidate else None,
        "required_action_codes": required_action_codes,
        "required_actions": required_actions,
        "note": note,
        "exemptions": ["backtest_odds_any_source"] if _backtest_odds_ok else [],
    }


def apply_prediction_readiness_gate(model_result: dict[str, Any], readiness: dict[str, Any]) -> dict[str, Any]:
    """Apply market/value readiness to model output without changing probabilities."""
    if not readiness.get("ready_for_market_selection"):
        candidate = model_result.get("best_bet")
        if isinstance(candidate, dict):
            model_result["best_bet_suppressed"] = {
                "candidate": candidate,
                "blocking_reason_codes": list(readiness.get("blocking_reason_codes") or []),
            }
        model_result["best_bet"] = None
        model_result["market_selection_note"] = readiness.get("note")
        # FIX (2026-07-04, sanity-check regresi fix moderate #10): gate ini null-kan
        # best_bet TANPA sync summary.key_insight → invariant "best_bet None <=>
        # key_insight pesan default" (baru dibenerin di _python_select_markets)
        # bocor lagi di sini (readiness gate jalan SETELAH market_service return).
        # Ketemu via re-predict sanity-check match 21089 (EL): best_bet=null tapi
        # key_insight masih "Best edge: eu_handicap Home +1 (+5.9%)" — stale.
        _summary = model_result.get("summary")
        if isinstance(_summary, dict):
            _summary["key_insight"] = "Best Bet ditahan — data inti market belum siap"
    return model_result


def build_current_prediction_readiness(
    db: Any,
    match: Any,
    *,
    prediction_rows: list[Any] | None = None,
) -> dict[str, Any]:
    """Evaluate the shared readiness contract against the current DB state.

    Prediction generation persists a snapshot for observability, but odds can age
    after that run. Consumers that can initiate/display a recommendation must use
    this live evaluation so an old snapshot cannot keep a stale pick actionable.
    """
    from backend.core.prediction.snapshot_builder import build_audit_snapshot
    from backend.models.database import Prediction
    from backend.services.odds_service import get_odds_summary

    rows = prediction_rows
    if rows is None:
        rows = db.query(Prediction).filter(Prediction.match_id == match.id).all()

    model_result = {
        row.prediction_type: {"prediction": row.prediction_value}
        for row in rows
        if getattr(row, "prediction_type", None)
    } or None
    if model_result:
        # Refreshing odds cannot repair the xG inputs behind a frozen pick.
        # Preserve that run's quality gate until a new prediction is generated.
        latest_row = max(rows, key=lambda row: (
            getattr(row, "created_at", None) or datetime.min,
            getattr(row, "id", None) or 0,
        ))
        features = _json_dict(getattr(latest_row, "feature_snapshot", None)) or {}
        model_result["data_quality"] = features.get("data_quality") or {}
        candidate = _json_dict(getattr(match, "best_bet", None))
        if not candidate:
            suppressed = _json_dict(getattr(match, "best_bet_suppressed", None))
            candidate = suppressed.get("candidate") if isinstance(suppressed, dict) else None
        if isinstance(candidate, dict):
            model_result["best_bet"] = candidate

    competition_context = _current_competition_context(db, match)
    competition_match_state, uefa_phase_policy = _current_uefa_phase_context(
        db, match,
    )
    return build_prediction_readiness(
        audit_snapshot=build_audit_snapshot(db, int(match.id)),
        market_odds=get_odds_summary(match.id, db),
        model_result=model_result,
        persist_requested=False,
        backtest=False,
        match_league=getattr(match, "league", None),
        competition_context=competition_context,
        domestic_cup_match_state=_current_domestic_cup_match_state(
            db, match, competition_context,
        ),
        competition_match_state=competition_match_state,
        uefa_phase_policy=uefa_phase_policy,
    )


def _current_competition_context(db, match) -> dict[str, Any] | None:
    try:
        from backend.services.match_competition_context import resolve_match_competition_context
        context = resolve_match_competition_context(
            db,
            match,
            as_of=availability_cutoff_utc(getattr(match, "match_date", None)),
        )
        return context.to_dict() if context else None
    except Exception as exc:
        logger.warning(
            "Cup context unavailable for readiness match_id=%s: %s",
            getattr(match, "id", None),
            exc,
        )
        return None


def _current_domestic_cup_match_state(
    db,
    match,
    competition_context: dict[str, Any] | None,
) -> dict[str, Any] | None:
    try:
        from backend.services.domestic_cup_match_state import (
            resolve_domestic_cup_match_state,
        )
        state = resolve_domestic_cup_match_state(
            db,
            match,
            competition_context,
            as_of=availability_cutoff_utc(getattr(match, "match_date", None)),
            event_as_of=event_cutoff_wib(getattr(match, "match_date", None)),
        )
        return state.to_dict() if state else None
    except Exception as exc:
        logger.warning(
            "Cup match state unavailable for readiness match_id=%s: %s",
            getattr(match, "id", None),
            exc,
        )
        return None


def _current_uefa_phase_context(
    db,
    match,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        from backend.core.competition_formats import resolve_competition_code
        from backend.core.prediction.uefa_phase_policy import (
            load_uefa_phase_artifact,
            resolve_uefa_phase_policy,
        )
        from backend.services.competition_state import resolve_competition_match_state

        if not resolve_competition_code(getattr(match, "league", None)):
            return None, None
        cutoff = availability_cutoff_utc(getattr(match, "match_date", None))
        state = resolve_competition_match_state(db, match, as_of_utc=cutoff)
        kickoff = getattr(match, "match_date", None)
        policy = resolve_uefa_phase_policy(
            state,
            load_uefa_phase_artifact(),
            kickoff_at=wib_naive_to_utc_naive(kickoff) if kickoff else None,
            captured_at=cutoff,
        )
        return state.to_dict(), policy.to_dict()
    except Exception as exc:
        logger.warning(
            "UEFA phase context unavailable for readiness match_id=%s: %s",
            getattr(match, "id", None),
            exc,
        )
        return None, None


def _odds_status(audit_snapshot: dict[str, Any]) -> str | None:
    details = audit_snapshot.get("details") or {}
    odds = details.get("odds") or {}
    status = odds.get("status")
    if status:
        return str(status)
    warnings = set(audit_snapshot.get("warnings") or [])
    if "ODDS_1XBET_MISSING" in warnings:
        return "NOT_AVAILABLE"
    if "ODDS_1XBET_STALE" in warnings:
        return "STALE"
    return None


def _candidate_best_bet(model_result: dict[str, Any] | None) -> dict[str, Any] | None:
    candidate = (model_result or {}).get("best_bet")
    return candidate if isinstance(candidate, dict) and candidate.get("market") else None


def _candidate_ou_quote_is_executable(
    candidate: dict[str, Any],
    odds: dict[str, Any],
) -> bool:
    if not odds:
        # The broader ODDS_1XBET_MISSING blocker already explains this state;
        # do not add a misleading line-specific reason without any quote data.
        return True
    selection = str(candidate.get("selection") or "")
    match = re.search(r"(\d+\.?\d*)", selection)
    if not match:
        return True
    direction = "Over" if selection.lower().startswith("over") else "Under"
    quote = resolve_totals_quote(
        float(match.group(1)),
        direction,
        odds.get("totals"),
        odds.get("totals_lines"),
    )
    return bool(quote["executable"])


def _candidate_eu_quote_is_executable(
    candidate: dict[str, Any],
    odds: dict[str, Any],
) -> bool:
    """Verify the exact executable contract behind an EU Best Bet.

    Displayed EU lines use the inverse of ``resolve_eu_quote``'s selector
    level: ``+1`` → ``-1``, ``0`` → ``0``, and ``-1/-2`` → ``1/2``.
    """
    if not odds:
        # The broader missing-odds / required-market blocker remains the
        # authoritative explanation for a wholly absent odds payload.
        return True
    match = re.fullmatch(
        r"\s*(Home|Away)\s+([+-]?\d+(?:\.0+)?)\s*",
        str(candidate.get("selection") or ""),
        flags=re.IGNORECASE,
    )
    if not match:
        return False
    side = match.group(1).title()
    try:
        displayed_line = float(match.group(2))
    except ValueError:
        return False
    if not displayed_line.is_integer():
        return False
    quote = resolve_eu_quote(side, -int(displayed_line), odds)
    return bool(quote["executable"])


def _json_dict(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _required_markets_from_candidate(model_result: dict[str, Any] | None) -> tuple[str, ...]:
    candidate = _candidate_best_bet(model_result)
    if not candidate:
        return ()
    market = str(candidate.get("market"))
    if market != "eu_handicap":
        return (market,) if market in _MARKET_REASON_CODES else ()
    selection = str(candidate.get("selection") or "")
    match = re.fullmatch(
        r"\s*(Home|Away)\s+([+-]?\d+(?:\.0+)?)\s*",
        selection,
        flags=re.IGNORECASE,
    )
    if not match:
        return ("eu_handicap",)
    try:
        displayed_line = float(match.group(2))
    except ValueError:
        return ("eu_handicap",)
    if not displayed_line.is_integer():
        return ("eu_handicap",)
    if displayed_line == 1:
        return ("double_chance",)
    if displayed_line == 0:
        return ("1x2",)
    if displayed_line in {-1, -2}:
        return ("asian_handicap",)
    # Unsupported EU lines have no executable equivalent contract.
    return ("eu_handicap",)


def _audit_failure_codes(audit: dict[str, Any]) -> list[str]:
    failures = audit.get("hard_failures") or audit.get("failures") or []
    return [str(code) for code in failures]


def _readiness_note(blocking: list[str], advisory: list[str]) -> str | None:
    if blocking:
        return "Best Bet ditahan karena data inti taruhan belum siap: " + ", ".join(blocking)
    if advisory:
        return "Prediksi memakai data inti yang siap; kelengkapan konteks masih memiliki warning."
    return None


def _available_markets(market_odds: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    key_aliases = {
        "h2h": "1x2",
        "1x2": "1x2",
        "totals": "over_under",
        "over_under": "over_under",
        "totals_lines": "over_under",
        "spreads": "asian_handicap",
        "asian_handicap": "asian_handicap",
        "spreads_lines": "asian_handicap",
        "btts": "btts",
        "double_chance": "double_chance",
    }
    for key, alias in key_aliases.items():
        value = market_odds.get(key)
        if isinstance(value, (dict, list)) and value:
            out.add(alias)
    return out


def _model_probability_available(model_result: dict[str, Any] | None) -> bool:
    if model_result is None:
        return True
    if model_result.get("poisson_probs"):
        return True
    predictions = model_result.get("predictions")
    if isinstance(predictions, dict) and predictions:
        one_x_two = predictions.get("1x2") or {}
        if any(key in one_x_two for key in ("home_prob", "draw_prob", "away_prob", "prediction_value")):
            return True
    return any(key in model_result for key in ("1x2", "over_under", "btts", "asian_handicap"))


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _required_action_codes(reason_codes: list[str]) -> list[str]:
    actions: list[str] = []
    for reason in reason_codes:
        action = _REASON_ACTIONS.get(reason)
        if not action or action == "NO_ACTION_INFO":
            continue
        actions.append(action)
    return _dedupe(actions)
